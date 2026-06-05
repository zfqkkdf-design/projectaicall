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

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.binotel_baresip_audio_worker import process_audio_dump
from scripts.binotel_baresip_live_call import (
    FAST_VOICE_SETTLE_SECONDS,
    FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS,
    FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS,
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
        "case_id": "openai_slot_proof",
        "source_session_dir": ".runtime/binotel-media-bridge/sip-gc-live-openai-slot-proof-1779979613",
        "targets": {
            "delivery_prompt": {"dump_name": "rtp-0003-decode.wav", "expected_action": "ask_delivery"},
            "review_delivery": {"dump_name": "rtp-0004-decode.wav", "expected_action": "review_delivery_details"},
            "upsell": {"dump_name": "rtp-0005-decode.wav", "expected_action": "confirm_delivery:nova_poshta"},
        },
    },
    {
        "case_id": "post_hygiene_full_call",
        "source_session_dir": ".runtime/binotel-media-bridge/sip-gc-live-0675670014-1779983893",
        "targets": {
            "delivery_prompt": {"dump_name": "rtp-0004-decode.wav", "expected_action": "ask_delivery"},
            "review_delivery": {"dump_name": "rtp-0006-decode.wav", "expected_action": "review_delivery_details"},
            "upsell": {"dump_name": "rtp-0011-decode.wav", "expected_action": "confirm_delivery:nova_poshta"},
        },
    },
    {
        "case_id": "delivery_r31",
        "source_session_dir": ".runtime/binotel-media-bridge-live-1010-proof/sip-gc-live-delivery-r31-1779945555",
        "targets": {
            "delivery_prompt": {"dump_name": "rtp-0007-decode.wav", "expected_action": "ask_delivery"},
            "review_delivery": {"dump_name": "rtp-0008-decode.wav", "expected_action": "review_delivery_details"},
            "upsell": {"dump_name": "rtp-0009-decode.wav", "expected_action": "confirm_delivery:nova_poshta"},
        },
    },
    {
        "case_id": "delivery_r33",
        "source_session_dir": ".runtime/binotel-media-bridge-live-1010-proof/sip-gc-live-delivery-r33-1779946235",
        "targets": {
            "delivery_prompt": {"dump_name": "rtp-0006-decode.wav", "expected_action": "ask_delivery"},
            "review_delivery": {"dump_name": "rtp-0007-decode.wav", "expected_action": "review_delivery_details"},
            "upsell": {"dump_name": "rtp-0008-decode.wav", "expected_action": "confirm_delivery:nova_poshta"},
        },
    },
)


def post_json(base_url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    import httpx

    with httpx.Client(base_url=base_url, timeout=90.0) as client:
        response = client.post(path, json=payload)
        response.raise_for_status()
        body = response.json()
    return body if isinstance(body, dict) else {"raw": body}


def fetch_json(base_url: str, path: str) -> dict[str, Any]:
    import httpx

    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        response = client.get(path)
        response.raise_for_status()
        body = response.json()
    return body if isinstance(body, dict) else {"raw": body}


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    return rows


def _read_worker_state(session_dir: Path) -> dict[str, Any]:
    state_path = session_dir / "worker-state.json"
    if not state_path.exists():
        return {}
    return _read_json(state_path)


def _seed_control_context(base_url: str, order_id: str) -> dict[str, Any]:
    payload = build_control_conversation_payload(order_id)
    post_json(base_url, "/api/conversation/start", payload)
    return payload


def _load_env_value(name: str) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        key, raw_value = raw.split("=", 1)
        if key.strip() != name:
            continue
        normalized = raw_value.strip().strip('"').strip("'")
        return normalized or None
    return None


def _prepare_replay_session(*, base_url: str, replay_session_root: Path, case_id: str) -> Path:
    order_id = f"latency-late-{case_id}-{uuid4().hex[:8]}"
    conversation_payload = _seed_control_context(base_url, order_id)
    general_call_id = f"latency-late-{case_id}-{uuid4().hex[:8]}"
    artifacts = prepare_media_bridge_session(
        base_url=base_url,
        session_root=replay_session_root,
        order_id=order_id,
        general_call_id=general_call_id,
        external_number=conversation_payload["customer"]["phone"],
        session_id=None,
        customer_name=conversation_payload["customer"]["name"],
        campaign_id="latency-late-turn-report",
        audio_player="aubridge,binotel-loop",
        ctrl_tcp_listen="127.0.0.1:4545",
        sip_password=_load_env_value("BINOTEL_SIP_PASSWORD"),
        enable_sndfile=False,
    )
    metadata = _read_json(artifacts.metadata_path)
    metadata["await_call_established_for_audio"] = False
    metadata["call_established_ts"] = time.time() - 1.0
    metadata["accept_audio_after_ts"] = time.time() - 1.0
    _write_json(artifacts.metadata_path, metadata)
    return artifacts.session_dir


def _load_turn_log_by_dump(session_dir: Path, dump_name: str) -> dict[str, Any] | None:
    for payload in _read_jsonl(session_dir / "worker-turns.jsonl"):
        if str(payload.get("audio_dump") or "") == dump_name and not payload.get("skipped"):
            return payload
    return None


def _load_source_baseline(source_session_dir: Path, dump_name: str) -> dict[str, Any]:
    worker_turn = _load_turn_log_by_dump(source_session_dir, dump_name)
    if not worker_turn:
        return {}
    turn_index = int(worker_turn.get("turn_index") or 0)
    summary = _read_json(source_session_dir / "runtime-audio-delivery.json")
    turns = summary.get("turns") if isinstance(summary.get("turns"), dict) else {}
    turn_payload = turns.get(str(turn_index)) if isinstance(turns, dict) else {}
    if not isinstance(turn_payload, dict):
        return {}
    audio_seen_at = turn_payload.get("audio_seen_at")
    audible_start_at = turn_payload.get("assistant_audible_start_est_at")
    return {
        "source_turn_index": turn_index,
        "source_transcript": worker_turn.get("transcript"),
        "source_action": worker_turn.get("suggested_action"),
        "source_end_to_end_seconds": (
            max(float(audible_start_at) - float(audio_seen_at), 0.0)
            if audio_seen_at is not None and audible_start_at is not None
            else None
        ),
    }


def _build_turn_result(
    *,
    bucket: str,
    case_id: str,
    session_dir: Path,
    source_session_dir: Path,
    dump_name: str,
    expected_action: str,
) -> dict[str, Any]:
    worker_turn = _load_turn_log_by_dump(session_dir, dump_name)
    journal_rows = [row for row in _read_jsonl(session_dir / "segment-journal.jsonl") if row.get("audio_dump") == dump_name]
    summary = _read_json(session_dir / "runtime-audio-delivery.json")
    if not worker_turn:
        return {
            "bucket": bucket,
            "case_id": case_id,
            "session_dir": str(session_dir),
            "source_session_dir": str(source_session_dir),
            "dump_name": dump_name,
            "expected_action": expected_action,
            "actual_action": "",
            "action_ok": False,
            "error": "target dump did not produce assistant artifact",
            **_load_source_baseline(source_session_dir, dump_name),
        }

    turn_index = int(worker_turn.get("turn_index") or 0)
    turns = summary.get("turns") if isinstance(summary.get("turns"), dict) else {}
    turn_payload = turns.get(str(turn_index)) if isinstance(turns, dict) else {}
    turn_payload = turn_payload if isinstance(turn_payload, dict) else {}

    seen_row = next((row for row in journal_rows if row.get("status") == "seen"), {})
    transcribed_row = next((row for row in journal_rows if row.get("status") == "transcribed"), {})
    accepted_row = next((row for row in journal_rows if row.get("status") == "accepted"), {})

    audio_mtime = accepted_row.get("audio_mtime", transcribed_row.get("audio_mtime", seen_row.get("audio_mtime")))
    seen_ts = seen_row.get("ts")
    transcript_at = transcribed_row.get("ts")
    session_reply_done_at = accepted_row.get("session_reply_done_at", turn_payload.get("session_reply_done_at"))
    audible_start_at = turn_payload.get("assistant_audible_start_est_at")

    def _delta(start: Any, end: Any) -> float | None:
        if start is None or end is None:
            return None
        try:
            return max(float(end) - float(start), 0.0)
        except (TypeError, ValueError):
            return None

    return {
        "bucket": bucket,
        "case_id": case_id,
        "session_dir": str(session_dir),
        "source_session_dir": str(source_session_dir),
        "dump_name": dump_name,
        "turn_index": turn_index,
        "expected_action": expected_action,
        "actual_action": str(worker_turn.get("suggested_action") or ""),
        "action_ok": str(worker_turn.get("suggested_action") or "") == expected_action,
        "transcript": str(worker_turn.get("transcript") or ""),
        "assistant_reply": str(worker_turn.get("assistant_reply") or ""),
        "audio_mtime_to_transcript_seconds": _delta(audio_mtime, transcript_at),
        "transcript_to_session_reply_done_seconds": _delta(transcript_at, session_reply_done_at),
        "session_reply_done_to_audible_start_seconds": _delta(session_reply_done_at, audible_start_at),
        "audio_mtime_to_audible_start_seconds": _delta(audio_mtime, audible_start_at),
        "seen_to_audible_start_seconds": _delta(seen_ts, audible_start_at),
        "stt_provider": transcribed_row.get("stt_provider"),
        "stt_provider_requested": transcribed_row.get("stt_provider_requested"),
        "turn_payload": turn_payload,
        **_load_source_baseline(source_session_dir, dump_name),
    }


def _process_until_targets(
    *,
    base_url: str,
    replay_session_root: Path,
    case_id: str,
    source_session_dir: Path,
    targets: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    session_dir = _prepare_replay_session(base_url=base_url, replay_session_root=replay_session_root, case_id=case_id)
    dumps_dir = session_dir / "baresip-dumps"
    transport_dir = session_dir / "transport-supervisor"
    transport_dir.mkdir(parents=True, exist_ok=True)
    playback_log_path = transport_dir / "playback-updates.jsonl"
    last_seen_mtime = None
    results: list[dict[str, Any]] = []
    target_by_dump = {payload["dump_name"]: (bucket, payload["expected_action"]) for bucket, payload in targets.items()}
    remaining_dumps = set(target_by_dump)

    source_dumps = sorted((source_session_dir / "baresip-dumps").glob("rtp-*-decode.wav"))
    previous_source_mtime: float | None = None
    for source_dump in source_dumps:
        source_mtime = source_dump.stat().st_mtime
        if previous_source_mtime is not None:
            sleep_seconds = min(max(source_mtime - previous_source_mtime, 0.0), 3.0)
            if sleep_seconds > 0.0:
                time.sleep(sleep_seconds)
        worker_state = _read_worker_state(session_dir)
        assistant_playback_until_ts = worker_state.get("assistant_playback_until_ts")
        try:
            assistant_playback_until_ts = float(assistant_playback_until_ts) if assistant_playback_until_ts else None
        except (TypeError, ValueError):
            assistant_playback_until_ts = None
        if assistant_playback_until_ts is not None and time.time() < assistant_playback_until_ts:
            # Late-turn report intentionally measures non-overlap turns. If replay copies
            # the next customer dump before the previous assistant prompt has audibly ended,
            # the worker classifies it as assistant_playback_window instead of the target
            # late-turn bucket.
            time.sleep((assistant_playback_until_ts - time.time()) + 0.05)
        # Copy after the inter-dump pause so the replayed file mtime reflects when
        # the customer audio would actually become visible to the worker.
        target_dump = dumps_dir / source_dump.name
        shutil.copyfile(source_dump, target_dump)
        previous_source_mtime = source_mtime
        time.sleep(max(FAST_VOICE_SETTLE_SECONDS, 0.0) + 0.02)
        artifact = process_audio_dump(
            base_url=base_url,
            session_dir=session_dir,
            settle_seconds=FAST_VOICE_SETTLE_SECONDS,
            preferred_direction="decode",
        )
        if artifact is None:
            time.sleep(max(FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS, 0.0))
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
            time.sleep(max(FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS, 0.0))

        if source_dump.name not in remaining_dumps:
            continue
        bucket, expected_action = target_by_dump[source_dump.name]
        results.append(
            _build_turn_result(
                bucket=bucket,
                case_id=case_id,
                session_dir=session_dir,
                source_session_dir=source_session_dir,
                dump_name=source_dump.name,
                expected_action=expected_action,
            )
        )
        remaining_dumps.discard(source_dump.name)
        if not remaining_dumps:
            break

    for dump_name in sorted(remaining_dumps):
        bucket, expected_action = target_by_dump[dump_name]
        results.append(
            {
                "bucket": bucket,
                "case_id": case_id,
                "session_dir": str(session_dir),
                "source_session_dir": str(source_session_dir),
                "dump_name": dump_name,
                "expected_action": expected_action,
                "actual_action": "",
                "action_ok": False,
                "error": "target dump was not reached during replay",
                **_load_source_baseline(source_session_dir, dump_name),
            }
        )
    return results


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


def _metric_summary(cases: list[dict[str, Any]], field: str) -> dict[str, Any]:
    values = [float(case[field]) for case in cases if isinstance(case.get(field), (int, float))]
    return {
        "p50": _percentile(values, 0.50),
        "p90": _percentile(values, 0.90),
        "worst_case": max(values) if values else None,
        "values": values,
    }


def _bucket_summary(cases: list[dict[str, Any]]) -> dict[str, Any]:
    successful = [case for case in cases if isinstance(case.get("audio_mtime_to_audible_start_seconds"), (int, float))]
    return {
        "case_count": len(cases),
        "successful_case_count": len(successful),
        "metrics": {
            "audio_mtime_to_transcript_seconds": _metric_summary(successful, "audio_mtime_to_transcript_seconds"),
            "transcript_to_session_reply_done_seconds": _metric_summary(successful, "transcript_to_session_reply_done_seconds"),
            "session_reply_done_to_audible_start_seconds": _metric_summary(
                successful, "session_reply_done_to_audible_start_seconds"
            ),
            "audio_mtime_to_audible_start_seconds": _metric_summary(successful, "audio_mtime_to_audible_start_seconds"),
        },
        "best_case": min(successful, key=lambda item: float(item["audio_mtime_to_audible_start_seconds"]))
        if successful
        else None,
        "worst_case": max(successful, key=lambda item: float(item["audio_mtime_to_audible_start_seconds"]))
        if successful
        else None,
        "cases": cases,
        "acceptance": {
            "all_leq_5s": bool(successful)
            and all(float(case["audio_mtime_to_audible_start_seconds"]) <= 5.0 for case in successful),
            "best_case_leq_3s": bool(successful)
            and min(float(case["audio_mtime_to_audible_start_seconds"]) for case in successful) <= 3.0,
            "no_false_actions": all(bool(case.get("action_ok")) for case in cases),
        },
    }


def build_report(*, base_url: str, output_path: Path) -> dict[str, Any]:
    health = fetch_json(base_url, "/health")
    replay_session_root = PROJECT_ROOT / ".runtime" / "binotel-media-bridge-late-turn-replay"
    replay_session_root.mkdir(parents=True, exist_ok=True)
    all_results: list[dict[str, Any]] = []
    for case in REPLAY_CASES:
        source_session_dir = (PROJECT_ROOT / case["source_session_dir"]).resolve()
        all_results.extend(
            _process_until_targets(
                base_url=base_url,
                replay_session_root=replay_session_root,
                case_id=str(case["case_id"]),
                source_session_dir=source_session_dir,
                targets=dict(case["targets"]),
            )
        )
    buckets = {
        bucket: _bucket_summary([case for case in all_results if case.get("bucket") == bucket])
        for bucket in ("delivery_prompt", "review_delivery", "upsell")
    }
    report = {
        "generated_at": time.time(),
        "base_url": base_url,
        "health": health,
        "metric_definition": {
            "primary_latency_sla_seconds": "audio_mtime_to_audible_start_seconds",
            "note": "Uses customer audio mtime to assistant audible start, not session_reply_done tail alone.",
        },
        "buckets": buckets,
        "source_cases": list(REPLAY_CASES),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build late-turn latency report from archived replay cases.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    parser.add_argument(
        "--output",
        default=str(PROJECT_ROOT / "quality" / "late_turn_latency_report_replay.json"),
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    report = build_report(base_url=args.base_url, output_path=Path(args.output).resolve())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
