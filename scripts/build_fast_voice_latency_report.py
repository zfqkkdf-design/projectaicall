from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.binotel_baresip_audio_worker import process_audio_dump
from scripts.binotel_baresip_live_call import (
    FAST_VOICE_SETTLE_SECONDS,
    FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS,
    FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS,
    run_live_call,
)
from scripts.binotel_baresip_media_bridge import prepare_media_bridge_session
from scripts.binotel_baresip_supervisor import (
    monitor_playback_spool,
    record_followup_command_confirmed,
    record_followup_command_requested,
)
from scripts.runtime_hygiene_guard import build_control_conversation_payload

REPLAY_CASES = (
    {
        "case_id": "deepgram_yes",
        "source_session_dir": ".runtime/binotel-media-bridge-ab-deepgram/sip-ab-deepgram-001",
        "dump_names": ("rtp-0001-decode.wav", "rtp-0002-decode.wav", "rtp-0003-decode.wav"),
        "expected_action": "confirm_order",
    },
    {
        "case_id": "fast_policy_yes",
        "source_session_dir": ".runtime/binotel-media-bridge-fast-voice-policy/sip-gc-live-1779873069967",
        "dump_names": ("rtp-0001-decode.wav", "rtp-0002-decode.wav", "rtp-0003-decode.wav"),
        "expected_action": "confirm_order",
    },
    {
        "case_id": "audible_owner_yes",
        "source_session_dir": ".runtime/binotel-media-bridge-audible-live-owner/sip-gc-live-1779867515493",
        "dump_names": ("rtp-0001-decode.wav", "rtp-0002-decode.wav"),
        "expected_action": "confirm_order",
    },
)
CONTROLLED_LIVE_DIAL_TARGET = "0662315413"
CONTROLLED_LIVE_EXPECTED_ACTION = "confirm_order"
CONTROLLED_LIVE_INVALID_MEDIA_RETRIES = 3
CONTROLLED_LIVE_INVALID_MEDIA_RETRY_SLEEP_SECONDS = 3.0


def post_json(base_url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(base_url=base_url, timeout=90.0) as client:
        response = client.post(path, json=payload)
        response.raise_for_status()
        body = response.json()
    return body if isinstance(body, dict) else {"raw": body}


def fetch_json(base_url: str, path: str) -> dict[str, Any]:
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        response = client.get(path)
        response.raise_for_status()
        body = response.json()
    return body if isinstance(body, dict) else {"raw": body}


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    return rows


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_turn_logs(session_dir: Path) -> list[dict[str, Any]]:
    log_path = session_dir / "worker-turns.jsonl"
    if not log_path.exists():
        return []
    result: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if isinstance(payload, dict):
            result.append(payload)
    return result


def _summarize_controlled_live_transport(session_dir: Path) -> dict[str, Any]:
    ctrl_events = _read_jsonl(session_dir / "transport-supervisor" / "ctrl-events.jsonl")
    ua_counts: list[int] = []
    saw_command_response = False
    saw_call_established = False
    saw_rtp_established = False
    for event in ctrl_events:
        kind = str(event.get("kind") or "")
        if kind == "command_response":
            saw_command_response = True
        if bool(event.get("event")):
            event_type = str(event.get("type") or "")
            if event_type == "CALL_ESTABLISHED":
                saw_call_established = True
            if event_type == "CALL_RTPESTAB":
                saw_rtp_established = True
        payload_text = str(event.get("data") or "")
        if "User Agents (" not in payload_text:
            continue
        marker_start = payload_text.find("User Agents (")
        marker_end = payload_text.find(")", marker_start)
        if marker_start == -1 or marker_end == -1:
            continue
        try:
            ua_counts.append(int(payload_text[marker_start + len("User Agents (") : marker_end]))
        except ValueError:
            continue
    return {
        "saw_command_response": saw_command_response,
        "saw_call_established": saw_call_established,
        "saw_rtp_established": saw_rtp_established,
        "ua_counts": ua_counts,
        "ua_ready_seen": any(count > 0 for count in ua_counts),
        "ua_zero_only": bool(ua_counts) and all(count == 0 for count in ua_counts),
    }


def _is_invalid_controlled_live_media_sample(artifacts: Any) -> tuple[bool, str | None]:
    if artifacts.rtp_sniffer_files or artifacts.worker_results:
        return False, None
    transport_summary = _summarize_controlled_live_transport(artifacts.media_bridge.session_dir)
    if transport_summary["ua_zero_only"] and not transport_summary["saw_command_response"]:
        return True, "transport_not_registered"
    if (
        transport_summary["ua_ready_seen"]
        and transport_summary["saw_command_response"]
        and not transport_summary["saw_call_established"]
        and not transport_summary["saw_rtp_established"]
    ):
        return True, "dial_without_media_establishment"
    return False, None


def _resolve_turn_payload(summary: dict[str, Any], turn_index: int) -> dict[str, Any]:
    turns = summary.get("turns") if isinstance(summary, dict) else None
    if not isinstance(turns, dict):
        return {}
    return turns.get(str(turn_index)) if isinstance(turns.get(str(turn_index)), dict) else {}


def _build_case_order_id(case_id: str) -> str:
    return f"latency-fast-{case_id}-{uuid4().hex[:8]}"


def _seed_control_context(base_url: str, order_id: str) -> dict[str, Any]:
    payload = build_control_conversation_payload(order_id)
    post_json(base_url, "/api/conversation/start", payload)
    return payload


def _prepare_replay_session(*, base_url: str, replay_session_root: Path, case_id: str) -> Path:
    order_id = _build_case_order_id(case_id)
    conversation_payload = _seed_control_context(base_url, order_id)
    general_call_id = f"latency-fast-{case_id}-{uuid4().hex[:8]}"
    artifacts = prepare_media_bridge_session(
        base_url=base_url,
        session_root=replay_session_root,
        order_id=order_id,
        general_call_id=general_call_id,
        external_number=conversation_payload["customer"]["phone"],
        session_id=None,
        customer_name=conversation_payload["customer"]["name"],
        campaign_id="latency-fast-report",
        audio_player="aubridge,binotel-loop",
        ctrl_tcp_listen="127.0.0.1:4545",
        enable_sndfile=False,
    )
    metadata = _read_json(artifacts.metadata_path)
    metadata["await_call_established_for_audio"] = False
    metadata["call_established_ts"] = time.time() - 1.0
    metadata["accept_audio_after_ts"] = time.time() - 1.0
    _write_json(artifacts.metadata_path, metadata)
    return artifacts.session_dir


def _build_case_result(
    *,
    case_id: str,
    case_kind: str,
    session_dir: Path,
    expected_action: str,
    source_session_dir: Path | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary_path = session_dir / "runtime-audio-delivery.json"
    summary = _read_json(summary_path) if summary_path.exists() else {}
    turn_logs = _read_turn_logs(session_dir)
    first_turn_log = next(
        (payload for payload in turn_logs if isinstance(payload.get("turn_index"), int) and not payload.get("skipped")),
        {},
    )
    turn_index = int(first_turn_log.get("turn_index") or 0)
    turn_payload = _resolve_turn_payload(summary, turn_index)
    audio_seen_at = float(turn_payload.get("audio_seen_at") or 0.0)
    final_transcript_at = float(turn_payload.get("final_transcript_at") or 0.0)
    session_reply_done_at = float(turn_payload.get("session_reply_done_at") or 0.0)
    audible_start_at = float(turn_payload.get("assistant_audible_start_est_at") or 0.0)
    actual_action = str(first_turn_log.get("suggested_action") or "")
    result = {
        "case_id": case_id,
        "case_kind": case_kind,
        "session_dir": str(session_dir),
        "source_session_dir": str(source_session_dir) if source_session_dir else None,
        "expected_action": expected_action,
        "actual_action": actual_action,
        "action_ok": actual_action == expected_action,
        "turn_index": turn_index,
        "transcript": str(first_turn_log.get("transcript") or ""),
        "assistant_reply": str(first_turn_log.get("assistant_reply") or ""),
        "audio_seen_to_transcript_seconds": max(final_transcript_at - audio_seen_at, 0.0) if audio_seen_at and final_transcript_at else None,
        "transcript_to_session_reply_done_seconds": (
            max(session_reply_done_at - final_transcript_at, 0.0) if final_transcript_at and session_reply_done_at else None
        ),
        "session_reply_done_to_audible_start_seconds": (
            max(audible_start_at - session_reply_done_at, 0.0) if session_reply_done_at and audible_start_at else None
        ),
        "end_to_end_seconds": max(audible_start_at - audio_seen_at, 0.0) if audio_seen_at and audible_start_at else None,
        "turn_payload": turn_payload,
    }
    if extra:
        result.update(extra)
    return result


def _replay_case(
    *,
    base_url: str,
    replay_session_root: Path,
    case_id: str,
    source_session_dir: Path,
    dump_names: tuple[str, ...],
    expected_action: str,
    settle_seconds: float,
    worker_poll_interval: float,
    supervisor_poll_interval: float,
) -> dict[str, Any]:
    session_dir = _prepare_replay_session(base_url=base_url, replay_session_root=replay_session_root, case_id=case_id)
    dumps_dir = session_dir / "baresip-dumps"
    transport_dir = session_dir / "transport-supervisor"
    transport_dir.mkdir(parents=True, exist_ok=True)
    playback_log_path = transport_dir / "playback-updates.jsonl"

    artifact = None
    last_seen_mtime = None
    for dump_name in dump_names:
        source_dump = source_session_dir / "baresip-dumps" / dump_name
        target_dump = dumps_dir / dump_name
        shutil.copyfile(source_dump, target_dump)
        time.sleep(max(settle_seconds, 0.0) + 0.02)
        artifact = process_audio_dump(
            base_url=base_url,
            session_dir=session_dir,
            settle_seconds=settle_seconds,
            preferred_direction="decode",
        )
        if artifact is None:
            time.sleep(max(worker_poll_interval, 0.0))
            continue
        deadline = time.time() + 5.0
        while time.time() < deadline:
            last_seen_mtime, updated = monitor_playback_spool(session_dir, playback_log_path, last_seen_mtime)
            if updated:
                requested_at = time.time()
                record_followup_command_requested(
                    session_dir,
                    followup_command="ausrc",
                    followup_params=f"aufile,/tmp/{session_dir.name}-tx.wav",
                    ts=requested_at,
                )
                time.sleep(0.01)
                record_followup_command_confirmed(
                    session_dir,
                    followup_command="ausrc",
                    followup_params=f"aufile,/tmp/{session_dir.name}-tx.wav",
                    response_raw={"ok": True},
                    ts=time.time(),
                )
                break
            time.sleep(max(supervisor_poll_interval, 0.0))
        break

    if artifact is None:
        return {
            "case_id": case_id,
            "case_kind": "replay",
            "session_dir": str(session_dir),
            "source_session_dir": str(source_session_dir),
            "expected_action": expected_action,
            "actual_action": "",
            "action_ok": False,
            "dump_names": list(dump_names),
            "error": "replay did not produce assistant artifact",
        }
    return _build_case_result(
        case_id=case_id,
        case_kind="replay",
        session_dir=session_dir,
        expected_action=expected_action,
        source_session_dir=source_session_dir,
        extra={"dump_names": list(dump_names)},
    )


def _run_controlled_live_case(
    *,
    base_url: str,
    controlled_live_session_root: Path,
    case_id: str,
    dial_target: str,
    expected_action: str,
    run_seconds: float,
) -> dict[str, Any]:
    invalid_media_attempts: list[dict[str, Any]] = []
    artifacts = None
    order_id = ""
    general_call_id = ""
    for attempt in range(1, CONTROLLED_LIVE_INVALID_MEDIA_RETRIES + 1):
        order_id = f"order-control-{dial_target}-{uuid4().hex[:6]}"
        general_call_id = f"gc-live-controlled-rollout-{uuid4().hex[:6]}"
        session_id = f"sip-obs-live-controlled-rollout-{case_id}-{uuid4().hex[:6]}"
        conversation_payload = build_control_conversation_payload(order_id)
        conversation_payload["customer"]["phone"] = dial_target
        conversation_payload["customer"]["name"] = "Control Live Validation"
        post_json(base_url, "/api/conversation/start", conversation_payload)
        artifacts = run_live_call(
            base_url=base_url,
            session_root=controlled_live_session_root,
            dial_target=dial_target,
            order_id=order_id,
            general_call_id=general_call_id,
            external_number=dial_target,
            session_id=session_id,
            customer_name="Control Live Validation",
            campaign_id="latency-controlled-live",
            audio_player="aubridge,binotel-loop",
            ctrl_tcp_listen=None,
            ctrl_host="127.0.0.1",
            ctrl_port=None,
            startup_timeout=5.0,
            run_seconds=run_seconds,
            poll_interval=FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS,
            settle_seconds=FAST_VOICE_SETTLE_SECONDS,
            preferred_direction="decode",
            worker_poll_interval=FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS,
            worker_max_iterations=20,
            password=os.environ.get("BINOTEL_SIP_PASSWORD"),
            enable_sndfile=True,
        )
        invalid_sample, invalid_reason = _is_invalid_controlled_live_media_sample(artifacts)
        if not invalid_sample:
            break
        invalid_media_attempts.append(
            {
                "attempt": attempt,
                "reason": invalid_reason,
                "session_dir": str(artifacts.media_bridge.session_dir),
            }
        )
        if attempt < CONTROLLED_LIVE_INVALID_MEDIA_RETRIES:
            time.sleep(CONTROLLED_LIVE_INVALID_MEDIA_RETRY_SLEEP_SECONDS)
    assert artifacts is not None
    return _build_case_result(
        case_id=case_id,
        case_kind="controlled_live",
        session_dir=artifacts.media_bridge.session_dir,
        expected_action=expected_action,
        extra={
            "dial_target": dial_target,
            "order_id": order_id,
            "general_call_id": general_call_id,
            "worker_error": artifacts.worker_error,
            "rtp_sniffer_files": artifacts.rtp_sniffer_files,
            "invalid_media_attempts": invalid_media_attempts,
            "attempt_count": len(invalid_media_attempts) + 1,
        },
    )


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    rank = (len(ordered) - 1) * percentile
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    weight = rank - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _build_metric_summary(case_results: list[dict[str, Any]], field_name: str) -> dict[str, Any]:
    values = [float(item[field_name]) for item in case_results if isinstance(item.get(field_name), (int, float))]
    return {
        "p50": _percentile(values, 0.50),
        "p90": _percentile(values, 0.90),
        "values": values,
    }


def _summarize_case_set(case_results: list[dict[str, Any]]) -> dict[str, Any]:
    successful_cases = [item for item in case_results if isinstance(item.get("end_to_end_seconds"), (int, float))]
    best_case = min(successful_cases, key=lambda item: float(item["end_to_end_seconds"])) if successful_cases else None
    worst_case = max(successful_cases, key=lambda item: float(item["end_to_end_seconds"])) if successful_cases else None
    return {
        "case_count": len(case_results),
        "successful_case_count": len(successful_cases),
        "metrics": {
            "audio_seen_to_transcript_seconds": _build_metric_summary(successful_cases, "audio_seen_to_transcript_seconds"),
            "transcript_to_session_reply_done_seconds": _build_metric_summary(successful_cases, "transcript_to_session_reply_done_seconds"),
            "session_reply_done_to_audible_start_seconds": _build_metric_summary(successful_cases, "session_reply_done_to_audible_start_seconds"),
            "end_to_end_seconds": _build_metric_summary(successful_cases, "end_to_end_seconds"),
        },
        "best_case": best_case,
        "worst_case": worst_case,
        "cases": case_results,
        "acceptance": {
            "normal_short_turn_path_leq_5s": bool(successful_cases)
            and all(float(item["end_to_end_seconds"]) <= 5.0 for item in successful_cases),
            "best_case_close_to_2s": bool(best_case and float(best_case["end_to_end_seconds"]) <= 2.5),
            "no_false_actions": all(bool(item.get("action_ok")) for item in case_results),
        },
    }


def build_report(
    *,
    base_url: str,
    output_path: Path,
    replay_session_root: Path,
    controlled_live_session_root: Path,
    settle_seconds: float,
    worker_poll_interval: float,
    supervisor_poll_interval: float,
    controlled_live_runs: int,
    controlled_live_run_seconds: float,
    controlled_live_dial_target: str,
) -> dict[str, Any]:
    health = fetch_json(base_url, "/health")
    replay_session_root.mkdir(parents=True, exist_ok=True)
    controlled_live_session_root.mkdir(parents=True, exist_ok=True)
    replay_cases = [
        _replay_case(
            base_url=base_url,
            replay_session_root=replay_session_root,
            case_id=str(case["case_id"]),
            source_session_dir=(PROJECT_ROOT / str(case["source_session_dir"])).resolve(),
            dump_names=tuple(case["dump_names"]),
            expected_action=str(case["expected_action"]),
            settle_seconds=settle_seconds,
            worker_poll_interval=worker_poll_interval,
            supervisor_poll_interval=supervisor_poll_interval,
        )
        for case in REPLAY_CASES
    ]
    controlled_live_cases = [
        _run_controlled_live_case(
            base_url=base_url,
            controlled_live_session_root=controlled_live_session_root,
            case_id=f"controlled-live-{index + 1}",
            dial_target=controlled_live_dial_target,
            expected_action=CONTROLLED_LIVE_EXPECTED_ACTION,
            run_seconds=controlled_live_run_seconds,
        )
        for index in range(max(controlled_live_runs, 0))
    ]
    combined_cases = [*replay_cases, *controlled_live_cases]
    report = {
        "generated_at": time.time(),
        "base_url": base_url,
        "health": health,
        "fast_voice_rollout": {
            "scope": "baresip-media-bridge sip_live path only",
            "excluded_cases": ["historical elevenlabs AB path"],
            "settle_seconds": settle_seconds,
            "worker_poll_interval": worker_poll_interval,
            "supervisor_poll_interval": supervisor_poll_interval,
            "controlled_live_dial_target": controlled_live_dial_target,
            "controlled_live_runs": controlled_live_runs,
            "controlled_live_run_seconds": controlled_live_run_seconds,
        },
        "replay": _summarize_case_set(replay_cases),
        "controlled_live_fresh": _summarize_case_set(controlled_live_cases),
        "combined": _summarize_case_set(combined_cases),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a fresh fast-voice latency report from replay and controlled live short-turn cases.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    parser.add_argument("--output", default="quality/fast_voice_latency_report_rollout.json")
    parser.add_argument("--replay-session-root", default=".runtime/binotel-media-bridge-fast-voice-rollout")
    parser.add_argument("--controlled-live-session-root", default=".runtime/binotel-media-bridge-controlled-live-rollout")
    parser.add_argument("--settle-seconds", type=float, default=FAST_VOICE_SETTLE_SECONDS)
    parser.add_argument("--worker-poll-interval", type=float, default=FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS)
    parser.add_argument("--supervisor-poll-interval", type=float, default=FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS)
    parser.add_argument("--controlled-live-runs", type=int, default=3)
    parser.add_argument("--controlled-live-run-seconds", type=float, default=20.0)
    parser.add_argument("--controlled-live-dial-target", default=CONTROLLED_LIVE_DIAL_TARGET)
    args = parser.parse_args()

    os.environ.setdefault("RUNTIME_LATENCY_INSTRUMENTATION", "true")
    report = build_report(
        base_url=args.base_url,
        output_path=(PROJECT_ROOT / args.output).resolve(),
        replay_session_root=(PROJECT_ROOT / args.replay_session_root).resolve(),
        controlled_live_session_root=(PROJECT_ROOT / args.controlled_live_session_root).resolve(),
        settle_seconds=args.settle_seconds,
        worker_poll_interval=args.worker_poll_interval,
        supervisor_poll_interval=args.supervisor_poll_interval,
        controlled_live_runs=args.controlled_live_runs,
        controlled_live_run_seconds=args.controlled_live_run_seconds,
        controlled_live_dial_target=args.controlled_live_dial_target,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
