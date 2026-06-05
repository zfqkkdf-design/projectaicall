from __future__ import annotations

import argparse
import contextlib
import json
import re
import sys
import time
import wave
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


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


def _safe_path_component(value: str, *, fallback: str = "unknown") -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    sanitized = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw)
    sanitized = re.sub(r"_{2,}", "_", sanitized).strip("._-")
    return sanitized[:128] if sanitized else fallback


def _load_sip_bridge_session_payload(session_id: str) -> dict[str, Any] | None:
    raw_path = PROJECT_ROOT / "data" / "binotel_sip_bridge_sessions" / f"{session_id}.json"
    sanitized_path = PROJECT_ROOT / "data" / "binotel_sip_bridge_sessions" / f"{_safe_path_component(session_id)}.json"
    path = raw_path if raw_path.exists() else sanitized_path
    if not path.exists():
        return None
    payload = _read_json(path)
    return payload if payload else None


def _load_conversation_log(order_id: str) -> list[dict[str, Any]]:
    raw_path = PROJECT_ROOT / "data" / "conversation_logs" / f"{order_id}.jsonl"
    sanitized_path = PROJECT_ROOT / "data" / "conversation_logs" / f"{_safe_path_component(order_id)}.jsonl"
    path = raw_path if raw_path.exists() else sanitized_path
    return _read_jsonl(path)


def _load_spoken_script(script_id: str) -> dict[str, Any] | None:
    raw_path = PROJECT_ROOT / "quality" / "spoken_scripts" / f"{script_id}.json"
    sanitized_path = PROJECT_ROOT / "quality" / "spoken_scripts" / f"{_safe_path_component(script_id)}.json"
    path = raw_path if raw_path.exists() else sanitized_path
    if not path.exists():
        return None
    payload = _read_json(path)
    return payload if isinstance(payload, dict) else None


def _extract_script_user_turn_steps(script_payload: dict[str, Any]) -> list[dict[str, Any]]:
    turns = script_payload.get("turns")
    if not isinstance(turns, list):
        return []
    resolved: list[dict[str, Any]] = []
    for row in turns:
        if not isinstance(row, dict):
            continue
        user_message = row.get("user_message")
        if not isinstance(user_message, str) or not user_message.strip():
            continue
        resolved.append(row)
    return resolved


def _extract_call_closed_at(runtime_payload: dict[str, Any]) -> float | None:
    top_level = runtime_payload.get("call_closed_at")
    if isinstance(top_level, (int, float)) and top_level > 0:
        return float(top_level)
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict):
        return None
    values: list[float] = []
    for payload in turns.values():
        if not isinstance(payload, dict):
            continue
        value = payload.get("call_closed_at")
        if isinstance(value, (int, float)) and value > 0:
            values.append(float(value))
    return max(values) if values else None


def _script_requires_no_early_closing(script_payload: dict[str, Any] | None) -> bool:
    if not isinstance(script_payload, dict):
        return False
    requirements = script_payload.get("requirements")
    if not isinstance(requirements, dict):
        return False
    return bool(requirements.get("no_early_closing_before_closing_stage"))


def compute_call_closed_before_closing_stage_detail(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    call_closed_at = _extract_call_closed_at(runtime_payload)
    if call_closed_at is None:
        return None

    sip_session = _load_sip_bridge_session_payload(session_dir.name) or {}
    metadata = sip_session.get("metadata") if isinstance(sip_session, dict) else None
    if not isinstance(metadata, dict):
        metadata = {}
    spoken_script_id = str(metadata.get("spoken_script_id") or "").strip() or None
    spoken_script = _load_spoken_script(spoken_script_id) if spoken_script_id else None
    if not _script_requires_no_early_closing(spoken_script):
        return None

    state = sip_session.get("conversation_state") if isinstance(sip_session, dict) else None
    if not isinstance(state, dict):
        state = {}
    final_stage = _normalize_stage(state.get("stage"))
    if final_stage == "closing":
        return None

    order_id = str(sip_session.get("order_id") or "").strip()
    records = _load_conversation_log(order_id) if order_id else []
    reply_records = [record for record in records if record.get("event") == "conversation_reply"]
    script_steps = _extract_script_user_turn_steps(spoken_script or {})

    processed_count = min(len(reply_records), len(script_steps))
    last_completed_step: int | None = None
    next_expected_step: int | None = None
    last_user_message: str | None = None
    last_suggested_action: str | None = None
    last_response_stage: str | None = None

    if processed_count > 0:
        last_step_raw = script_steps[processed_count - 1].get("step")
        last_completed_step = last_step_raw if isinstance(last_step_raw, int) else None
        last_reply = reply_records[processed_count - 1]
        if isinstance(last_reply, dict):
            req = last_reply.get("request") if isinstance(last_reply.get("request"), dict) else {}
            resp = last_reply.get("response") if isinstance(last_reply.get("response"), dict) else {}
            last_user_message = str(req.get("user_message") or "").strip() or None
            last_suggested_action = str(resp.get("suggested_action") or "").strip() or None
            resp_state = resp.get("state") if isinstance(resp.get("state"), dict) else {}
            last_response_stage = _normalize_stage(resp_state.get("stage"))

    if processed_count < len(script_steps):
        next_step_raw = script_steps[processed_count].get("step")
        next_expected_step = next_step_raw if isinstance(next_step_raw, int) else None

    return {
        "spoken_script_id": spoken_script_id,
        "call_closed_at": float(call_closed_at),
        "final_stage": final_stage,
        "processed_user_turns": processed_count,
        "script_user_turns_total": len(script_steps),
        "last_completed_step": last_completed_step,
        "next_expected_step": next_expected_step,
        "last_user_message": _trim_text(last_user_message or "", limit=240) if last_user_message else None,
        "last_suggested_action": last_suggested_action,
        "last_response_stage": last_response_stage,
    }


def _iter_accepted_turns(worker_turns: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for row in worker_turns:
        if isinstance(row.get("turn_index"), int) and isinstance(row.get("suggested_action"), str):
            yield row


def _parse_rtp_sequence(audio_dump: str) -> int | None:
    match = re.search(r"rtp-(\d+)-", str(audio_dump or "").lower())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def compute_feel_fail_reason(session_dir: Path) -> str | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    if not runtime_path.exists():
        return "fail_silence"
    runtime_payload = _read_json(runtime_path)
    call_closed_at = _extract_call_closed_at(runtime_payload)
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return "fail_silence"
    if call_closed_at is not None:
        call_closed_ts = float(call_closed_at)
        late_accept = False
        late_audible = False
        for turn in turns.values():
            if not isinstance(turn, dict):
                continue
            accepted_at = _safe_float(turn.get("segment_policy_accepted_at"))
            if accepted_at is not None and accepted_at > call_closed_ts:
                late_accept = True
            audible_at = _safe_float(turn.get("assistant_audible_start_est_at"))
            if audible_at is not None and audible_at > call_closed_ts:
                late_audible = True
            if late_accept or late_audible:
                break
        if late_accept or late_audible:
            return "fail_reply_after_close"
    accepted = [
        turn
        for turn in turns.values()
        if isinstance(turn, dict)
        and isinstance(turn.get("segment_policy_accepted_at"), (int, float))
        and isinstance(turn.get("assistant_audible_start_est_at"), (int, float))
    ]
    if not accepted:
        return "fail_silence"
    return None


def compute_replay_order_fail_reason(session_dir: Path) -> str | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    max_seq_seen: int | None = None
    saw_delivery_turn = False
    for row in _iter_accepted_turns(worker_turns):
        suggested = str(row.get("suggested_action") or "")
        if suggested in {"review_delivery_details", "ask_delivery"} or suggested.startswith("confirm_delivery:"):
            reply = str(row.get("assistant_reply") or "").lower()
            if any(marker in reply for marker in ("зафіксувала", "звірю доставку", "правильно зрозуміла", "доставку зафіксувала")):
                saw_delivery_turn = True
        seq = _parse_rtp_sequence(str(row.get("audio_dump") or ""))
        if seq is None:
            continue
        if max_seq_seen is None:
            max_seq_seen = seq
            continue
        if saw_delivery_turn and seq < max_seq_seen:
            return "fail_stale_replay_order"
        if seq > max_seq_seen:
            max_seq_seen = seq
    return None


def _wav_duration_seconds(path: Path) -> float | None:
    if not path.exists():
        return None
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as wav_file:
            frame_rate = wav_file.getframerate()
            if not frame_rate:
                return None
            return float(wav_file.getnframes()) / float(frame_rate)
    except Exception:
        return None


def _detect_truncated_assistant_reply(session_dir: Path) -> dict[str, Any] | None:
    events = _read_jsonl(session_dir / "runtime-audio-delivery.jsonl")
    if not events:
        return None
    ordered_events = sorted(
        events,
        key=lambda row: (
            float(row.get("ts") or 0.0),
            str(row.get("event_type") or ""),
        ),
    )
    current_assistant_wav: Path | None = None
    start_events: list[dict[str, Any]] = []
    for event in ordered_events:
        event_type = str(event.get("event_type") or "").strip()
        if event_type in {"wav_ready", "spool_updated"}:
            wav_path = event.get("assistant_wav_path")
            if isinstance(wav_path, str) and wav_path.strip():
                current_assistant_wav = Path(wav_path)
        if event_type == "assistant_audible_start_est":
            try:
                ts = float(event.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            if ts <= 0:
                continue
            wav_path = current_assistant_wav
            duration = _wav_duration_seconds(wav_path) if wav_path is not None else None
            if duration is None or duration <= 0:
                continue
            start_events.append(
                {
                    "ts": ts,
                    "turn_index": event.get("turn_index"),
                    "assistant_wav_path": str(wav_path),
                    "duration_seconds": duration,
                }
            )
    if len(start_events) < 2:
        return None
    start_events.sort(key=lambda row: float(row.get("ts") or 0.0))
    for previous, current in zip(start_events, start_events[1:], strict=False):
        previous_ts = float(previous["ts"])
        current_ts = float(current["ts"])
        previous_end = previous_ts + float(previous["duration_seconds"])
        if current_ts < previous_end:
            return {
                "previous": previous,
                "current": current,
                "overlap_seconds": previous_end - current_ts,
            }
    return None


def compute_truncated_assistant_reply_fail_reason(session_dir: Path) -> str | None:
    payload = _detect_truncated_assistant_reply(session_dir)
    return "fail_truncated_assistant_reply" if payload is not None else None


def compute_session_reply_exception_500_detail(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    candidates: list[dict[str, Any]] = []
    for row in worker_turns:
        if not isinstance(row, dict):
            continue
        if str(row.get("stage") or "") != "session_reply_exception":
            continue
        status_code = row.get("status_code")
        try:
            status_code_int = int(status_code) if status_code is not None else None
        except (TypeError, ValueError):
            status_code_int = None
        if status_code_int != 500:
            continue
        candidates.append(row)
    if not candidates:
        return None
    row = candidates[-1]
    return {
        "audio_dump": str(row.get("audio_dump") or ""),
        "turn_index": row.get("turn_index"),
        "status_code": 500,
        "error": _trim_text(str(row.get("error") or ""), limit=240),
        "error_class": str(row.get("error_class") or ""),
        "transcript": _trim_text(str(row.get("transcript") or ""), limit=240),
    }


def compute_session_reply_exception_500_fail_reason(session_dir: Path) -> str | None:
    return "fail_session_reply_exception_500" if compute_session_reply_exception_500_detail(session_dir) else None


def compute_pending_playback_starvation_detail(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return None
    candidates: list[dict[str, Any]] = []
    for payload in turns.values():
        if not isinstance(payload, dict):
            continue
        starving_at = _safe_float(payload.get("pending_playback_starvation_at"))
        if starving_at is None or starving_at <= 0:
            continue
        candidates.append(payload)
    if not candidates:
        return None
    candidates.sort(key=lambda row: _safe_float(row.get("pending_playback_starvation_at")) or 0.0)
    payload = candidates[-1]
    return {
        "turn_index": payload.get("turn_index"),
        "pending_playback_starvation_at": payload.get("pending_playback_starvation_at"),
        "spool_updated_at": payload.get("spool_updated_at"),
        "pending_age_seconds": payload.get("pending_age_seconds"),
        "pending_runtime_turn_index": payload.get("pending_runtime_turn_index"),
    }


def compute_pending_playback_starvation_fail_reason(session_dir: Path) -> str | None:
    return "fail_pending_playback_starvation" if compute_pending_playback_starvation_detail(session_dir) else None


def compute_playback_turn_order_mismatch_detail(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return None
    candidates: list[dict[str, Any]] = []
    for payload in turns.values():
        if not isinstance(payload, dict):
            continue
        mismatch_at = _safe_float(payload.get("playback_turn_order_mismatch_at"))
        if mismatch_at is None or mismatch_at <= 0:
            continue
        candidates.append(payload)
    if not candidates:
        return None
    candidates.sort(key=lambda row: _safe_float(row.get("playback_turn_order_mismatch_at")) or 0.0)
    payload = candidates[-1]
    return {
        "turn_index": payload.get("turn_index"),
        "playback_turn_order_mismatch_at": payload.get("playback_turn_order_mismatch_at"),
        "planned_turn_index": payload.get("planned_turn_index"),
        "resolved_turn_index": payload.get("resolved_turn_index"),
        "pending_runtime_turn_index": payload.get("pending_runtime_turn_index"),
        "playback_spool_mtime": payload.get("playback_spool_mtime"),
    }


def compute_playback_turn_order_mismatch_fail_reason(session_dir: Path) -> str | None:
    return "fail_playback_turn_order_mismatch" if compute_playback_turn_order_mismatch_detail(session_dir) else None


def compute_pending_turn_superseded_detail(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return None
    candidates: list[dict[str, Any]] = []
    for payload in turns.values():
        if not isinstance(payload, dict):
            continue
        superseded_at = _safe_float(payload.get("pending_turn_superseded_at"))
        if superseded_at is None or superseded_at <= 0:
            continue
        candidates.append(payload)
    if not candidates:
        return None
    candidates.sort(key=lambda row: _safe_float(row.get("pending_turn_superseded_at")) or 0.0)
    payload = candidates[-1]
    return {
        "turn_index": payload.get("turn_index"),
        "pending_turn_superseded_at": payload.get("pending_turn_superseded_at"),
        "superseded_by_turn_index": payload.get("superseded_by_turn_index"),
        "planned_turn_index": payload.get("planned_turn_index"),
        "resolved_turn_index": payload.get("resolved_turn_index"),
        "pending_runtime_turn_index": payload.get("pending_runtime_turn_index"),
        "playback_spool_mtime": payload.get("playback_spool_mtime"),
    }


def compute_pending_turn_superseded_fail_reason(session_dir: Path) -> str | None:
    return "fail_pending_turn_superseded" if compute_pending_turn_superseded_detail(session_dir) else None


def compute_audible_attribution_mismatch_detail(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return None
    candidates: list[dict[str, Any]] = []
    for key, payload in turns.items():
        if not isinstance(payload, dict):
            continue
        try:
            turn_index = int(payload.get("turn_index") or 0)
        except (TypeError, ValueError):
            try:
                turn_index = int(str(key))
            except (TypeError, ValueError):
                continue
        if turn_index <= 0:
            continue
        audible_at = _safe_float(payload.get("assistant_audible_start_est_at"))
        if audible_at is None or audible_at <= 0:
            continue
        wav_ready_at = _safe_float(payload.get("wav_ready_at"))
        spool_updated_at = _safe_float(payload.get("spool_updated_at"))
        if wav_ready_at is None and spool_updated_at is None:
            session_reply_done_at = _safe_float(payload.get("session_reply_done_at"))
            if session_reply_done_at is not None and audible_at + 0.001 >= session_reply_done_at:
                continue
            latency_split = payload.get("latency_split")
            if isinstance(latency_split, dict):
                session_reply_done_at = session_reply_done_at or _safe_float(latency_split.get("session_reply_done_at"))
                if session_reply_done_at is not None and audible_at + 0.001 >= session_reply_done_at:
                    continue
            ausrc_switch_confirmed_at = _safe_float(payload.get("ausrc_switch_confirmed_at"))
            if ausrc_switch_confirmed_at is not None and abs(audible_at - ausrc_switch_confirmed_at) <= 0.05:
                continue
            candidates.append(
                {
                    "turn_index": turn_index,
                    "assistant_audible_start_est_at": audible_at,
                    "wav_ready_at": payload.get("wav_ready_at"),
                    "spool_updated_at": payload.get("spool_updated_at"),
                    "reason": "audible_without_generation_timing",
                }
            )
            continue
        effective_generation_at = (spool_updated_at if spool_updated_at is not None else wav_ready_at) or 0.0
        if effective_generation_at > 0 and audible_at + 0.001 < effective_generation_at:
            candidates.append(
                {
                    "turn_index": turn_index,
                    "assistant_audible_start_est_at": audible_at,
                    "wav_ready_at": payload.get("wav_ready_at"),
                    "spool_updated_at": payload.get("spool_updated_at"),
                    "reason": "audible_before_spool_or_wav_ready",
                }
            )
    if not candidates:
        return None
    candidates.sort(key=lambda row: float(row.get("assistant_audible_start_est_at") or 0.0))
    return {
        "reason": "audible_attribution_mismatch",
        "candidates": candidates[:5],
    }


def compute_audible_attribution_mismatch_fail_reason(session_dir: Path) -> str | None:
    return "fail_audible_attribution_mismatch" if compute_audible_attribution_mismatch_detail(session_dir) else None


def compute_reply_generated_not_audible_detail(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return None
    call_closed_at = _extract_call_closed_at(runtime_payload)
    call_closed_ts = float(call_closed_at) if call_closed_at is not None else None

    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted_worker_turns = list(_iter_accepted_turns(worker_turns))
    worker_by_turn: dict[int, dict[str, Any]] = {}
    for row in accepted_worker_turns:
        try:
            turn_index = int(row.get("turn_index") or 0)
        except (TypeError, ValueError):
            continue
        if turn_index > 0:
            worker_by_turn[turn_index] = row

    audible_values: list[float] = []
    not_audible_turns: list[dict[str, Any]] = []
    for key, payload in turns.items():
        if not isinstance(payload, dict):
            continue
        try:
            turn_index = int(payload.get("turn_index") or 0)
        except (TypeError, ValueError):
            turn_index = 0
        if turn_index <= 0:
            try:
                turn_index = int(str(key))
            except (TypeError, ValueError):
                turn_index = 0
        if turn_index <= 0:
            continue
        audible_at = _safe_float(payload.get("assistant_audible_start_est_at"))
        if audible_at is not None and audible_at > 0:
            audible_values.append(float(audible_at))
        generated_not_audible_at = _safe_float(payload.get("generated_reply_not_audible_at"))
        spool_updated_at = _safe_float(payload.get("spool_updated_at"))
        wav_ready_at = _safe_float(payload.get("wav_ready_at"))
        if generated_not_audible_at is None:
            if call_closed_ts is None:
                continue
            if audible_at is not None and audible_at > 0:
                continue
            if (spool_updated_at is None or spool_updated_at <= 0) and (wav_ready_at is None or wav_ready_at <= 0):
                continue
        worker_row = worker_by_turn.get(turn_index) or {}
        assistant_reply = str(worker_row.get("assistant_reply") or "").strip()
        not_audible_turns.append(
            {
                "turn_index": turn_index,
                "not_audible_reason": payload.get("not_audible_reason"),
                "generated_reply_not_audible_at": payload.get("generated_reply_not_audible_at"),
                "session_reply_done_at": payload.get("session_reply_done_at"),
                "tts_ready_at": payload.get("tts_ready_at"),
                "wav_ready_at": payload.get("wav_ready_at"),
                "spool_updated_at": payload.get("spool_updated_at"),
                "ausrc_switch_requested_at": payload.get("ausrc_switch_requested_at"),
                "ausrc_switch_confirmed_at": payload.get("ausrc_switch_confirmed_at"),
                "assistant_audible_start_est_at": payload.get("assistant_audible_start_est_at"),
                "assistant_reply": _trim_text(assistant_reply, limit=240) if assistant_reply else None,
                "suggested_action": str(worker_row.get("suggested_action") or "") or None,
                "transcript": _trim_text(str(worker_row.get("transcript") or ""), limit=220) if worker_row else None,
                "audio_dump": str(worker_row.get("audio_dump") or "") or None,
            }
        )

    if not_audible_turns:
        not_audible_turns.sort(key=lambda row: int(row.get("turn_index") or 0))
        return {
            "reason": "reply_generated_but_not_audible",
            "call_closed_at": call_closed_ts,
            "runtime_turns_count": len(turns),
            "not_audible_turns": not_audible_turns,
        }

    if audible_values:
        return None

    if not accepted_worker_turns:
        return None
    accepted_values: list[float] = []
    for key, payload in turns.items():
        if not isinstance(payload, dict):
            continue
        value = _safe_float(payload.get("segment_policy_accepted_at"))
        if value is not None and value > 0:
            accepted_values.append(float(value))
    if not accepted_values:
        return None

    accepted_worker_turns.sort(key=lambda row: int(row.get("turn_index") or 0))
    first_turn = accepted_worker_turns[0]
    assistant_reply = str(first_turn.get("assistant_reply") or "").strip()
    if not assistant_reply:
        return None
    return {
        "reason": "reply_generated_but_no_audible_start_detected",
        "first_accepted_turn": {
            "turn_index": first_turn.get("turn_index"),
            "audio_dump": first_turn.get("audio_dump"),
            "suggested_action": str(first_turn.get("suggested_action") or ""),
            "transcript": _trim_text(str(first_turn.get("transcript") or ""), limit=220),
            "assistant_reply": _trim_text(assistant_reply, limit=280),
        },
        "runtime_turns_count": len(turns),
        "accepted_at_head": sorted(accepted_values)[:3],
    }


def _extract_postomat_entities(text: str) -> set[str]:
    lowered = str(text or "").lower()
    entities: set[str] = set()
    for match in re.finditer(r"(поштомат|постомат)\s*([0-9][0-9\s]{2,})", lowered):
        digits = re.sub(r"\s+", "", match.group(2))
        if len(digits) >= 3:
            entities.add(digits)
    return entities


def _is_delivery_fact_turn(row: dict[str, Any]) -> bool:
    suggested = str(row.get("suggested_action") or "")
    if suggested not in {"review_delivery_details", "ask_delivery"} and not suggested.startswith("confirm_delivery:"):
        return False
    reply = str(row.get("assistant_reply") or "").lower()
    markers = (
        "зафіксувала",
        "звірю доставку",
        "правильно зрозуміла",
        "доставку зафіксувала",
    )
    if not any(marker in reply for marker in markers):
        return False
    if "(" in reply and ")" in reply:
        return True
    if re.search(r"(поштомат|постомат)\s*\d{3,}", reply):
        return True
    if re.search(r"(місто|город)\s+[а-яіїєґ]{3,}", reply):
        return True
    return False


def _extract_delivery_method(text: str) -> set[str]:
    lowered = str(text or "").lower()
    entities: set[str] = set()
    if "нова пошта" in lowered or "новою поштою" in lowered:
        entities.add("delivery_method:nova_poshta")
    if "укрпошта" in lowered or "укрпоштою" in lowered or "укрпочта" in lowered:
        entities.add("delivery_method:ukrposhta")
    return entities


def _extract_city_from_reply(reply: str) -> set[str]:
    lowered = str(reply or "").lower()
    match = re.search(r"\(([^)]+)\)", lowered)
    if not match:
        return set()
    bracket = match.group(1)
    head = bracket.split(",")[0].strip()
    head = re.sub(r"\s{2,}", " ", re.sub(r"[^\w\s'’іїєґ-]+", " ", head)).strip()
    if not head or any(char.isdigit() for char in head):
        return set()
    return {f"city:{head}"}


def _is_plausible_city_token(token: str) -> bool:
    token = str(token or "").strip().lower()
    if len(token) < 3:
        return False
    if any(char.isdigit() for char in token):
        return False
    if re.search(r"(.)\1\1", token):
        return False
    return True


def _extract_city_from_transcript(transcript: str) -> set[str]:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return set()
    tokens = [token for token in cleaned.split() if _is_plausible_city_token(token)]
    if not tokens:
        return set()
    if len(tokens) == 1:
        return set()
    if len(tokens) <= 3:
        return {f"city:{' '.join(tokens)}"}
    return set()


def _extract_postomat_semantic_entities(text: str) -> set[str]:
    return {f"postomat:{value}" for value in _extract_postomat_entities(text)}


def _extract_entities_from_transcript(transcript: str) -> set[str]:
    return _extract_delivery_method(transcript) | _extract_city_from_transcript(transcript) | _extract_postomat_semantic_entities(
        transcript
    )


def _extract_entities_from_reply(reply: str) -> set[str]:
    return _extract_delivery_method(reply) | _extract_city_from_reply(reply) | _extract_postomat_semantic_entities(reply)


def compute_semantic_degradation_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    confirmed_memory: set[str] = set()
    for row in _iter_accepted_turns(worker_turns):
        if not _is_delivery_fact_turn(row):
            continue
        transcript = str(row.get("transcript") or "")
        reply = str(row.get("assistant_reply") or "")
        transcript_entities = _extract_entities_from_transcript(transcript)
        reply_entities = _extract_entities_from_reply(reply)
        introduced = reply_entities - transcript_entities - confirmed_memory
        introduced = {entity for entity in introduced if entity.split(":", 1)[0] in {"city", "postomat", "delivery_method"}}
        if introduced:
            return {
                "turn_index": row.get("turn_index"),
                "introduced": sorted(introduced),
                "transcript": _trim_text(transcript, limit=180),
                "assistant_reply": _trim_text(reply, limit=220),
            }
        if transcript_entities and reply_entities <= (transcript_entities | confirmed_memory):
            confirmed_memory |= transcript_entities
    return None


def _reply_contains_explicit_city_fact(reply: str) -> bool:
    if _extract_city_from_reply(reply):
        return True
    lowered = str(reply or "").lower()
    match = re.search(r"(місто|город)\s+([а-яіїєґ'’\-]{3,})", lowered)
    if not match:
        return False
    candidate = match.group(2).strip()
    if candidate in {"й", "та", "і", "или", "або"}:
        return False
    return True


def compute_missed_unique_postomat_recovery_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    confirmed_city_memory: set[str] = set()
    for row in _iter_accepted_turns(worker_turns):
        transcript = str(row.get("transcript") or "")
        reply = str(row.get("assistant_reply") or "")
        transcript_entities = _extract_entities_from_transcript(transcript)
        if any(entity.startswith("city:") for entity in transcript_entities):
            confirmed_city_memory |= {entity for entity in transcript_entities if entity.startswith("city:")}
        postomat_digits = _extract_postomat_entities(transcript)
        if not postomat_digits:
            continue
        if not any(len(value) == 5 for value in postomat_digits):
            continue
        if any(entity.startswith("city:") for entity in transcript_entities) or confirmed_city_memory:
            continue
        if not (_extract_postomat_entities(reply) & postomat_digits):
            continue
        lowered_reply = reply.lower()
        if "місто" not in lowered_reply and "город" not in lowered_reply:
            continue
        if _reply_contains_explicit_city_fact(reply):
            continue
        return {
            "turn_index": row.get("turn_index"),
            "postomat_digits": sorted(postomat_digits),
            "transcript": _trim_text(transcript, limit=180),
            "assistant_reply": _trim_text(reply, limit=220),
        }
    return None


def _is_affirmative_utterance(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    tokens = cleaned.split()
    if not tokens:
        return False
    if any(token in {"так", "да", "ага", "угу", "ок", "окей", "добре"} for token in tokens[:3]):
        return True
    if cleaned in {"так", "да", "ага", "угу", "ок", "окей", "добре"}:
        return True
    return False


def compute_upsell_accept_after_show_prompt_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    if len(accepted) < 2:
        return None
    for previous, current in zip(accepted, accepted[1:], strict=False):
        if str(current.get("suggested_action") or "") != "accept_upsell":
            continue
        previous_reply = str(previous.get("assistant_reply") or "").lower()
        prompt_markers = (
            "показати коротко",
            "показать коротко",
            "показати?",
            "показать?",
        )
        if not any(marker in previous_reply for marker in prompt_markers):
            continue
        transcript = str(current.get("transcript") or "")
        if not _is_affirmative_utterance(transcript):
            continue
        return {
            "prompt_turn_index": previous.get("turn_index"),
            "accept_turn_index": current.get("turn_index"),
            "prompt_reply": _trim_text(str(previous.get("assistant_reply") or ""), limit=220),
            "accept_transcript": _trim_text(transcript, limit=140),
            "accept_reply": _trim_text(str(current.get("assistant_reply") or ""), limit=220),
        }
    return None


def compute_duplicate_upsell_close_after_decline_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    close_turns: list[dict[str, Any]] = [
        row for row in accepted if str(row.get("suggested_action") or "") == "close_without_upsell"
    ]
    if len(close_turns) < 3:
        return None
    first = close_turns[0]
    duplicates = close_turns[1:5]
    return {
        "first_close_turn_index": first.get("turn_index"),
        "first_close_transcript": _trim_text(str(first.get("transcript") or ""), limit=160),
        "duplicate_close_turns": [
            {
                "turn_index": row.get("turn_index"),
                "audio_dump": row.get("audio_dump"),
                "transcript": _trim_text(str(row.get("transcript") or ""), limit=160),
            }
            for row in duplicates
        ],
    }


def compute_duplicate_upsell_close_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    close_turns: list[dict[str, Any]] = [
        row for row in accepted if str(row.get("suggested_action") or "") == "close_without_upsell"
    ]
    if len(close_turns) <= 1:
        return None
    first = close_turns[0]
    duplicates = close_turns[1:5]
    return {
        "first_close_turn_index": first.get("turn_index"),
        "first_close_transcript": _trim_text(str(first.get("transcript") or ""), limit=160),
        "duplicate_close_turns": [
            {
                "turn_index": row.get("turn_index"),
                "audio_dump": row.get("audio_dump"),
                "transcript": _trim_text(str(row.get("transcript") or ""), limit=160),
            }
            for row in duplicates
        ],
        "duplicate_count": max(len(close_turns) - 1, 0),
    }


def compute_duplicate_delivery_confirmation_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    if len(accepted) < 2:
        return None

    def normalize(text: str) -> str:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned

    duplicates: list[dict[str, Any]] = []
    for previous, current in zip(accepted, accepted[1:], strict=False):
        previous_action = str(previous.get("suggested_action") or "")
        current_action = str(current.get("suggested_action") or "")
        delivery_confirm_action = previous_action in {"review_delivery_details"} or previous_action.startswith("confirm_delivery:")
        if not delivery_confirm_action or previous_action != current_action:
            continue
        previous_reply = normalize(str(previous.get("assistant_reply") or ""))
        current_reply = normalize(str(current.get("assistant_reply") or ""))
        if not previous_reply or previous_reply != current_reply:
            continue
        previous_transcript = normalize(str(previous.get("transcript") or ""))
        current_transcript = normalize(str(current.get("transcript") or ""))
        if previous_transcript == current_transcript:
            continue
        duplicates.append(
            {
                "previous_turn_index": previous.get("turn_index"),
                "current_turn_index": current.get("turn_index"),
                "suggested_action": current_action,
                "assistant_reply": _trim_text(str(current.get("assistant_reply") or ""), limit=220),
                "previous_transcript": _trim_text(str(previous.get("transcript") or ""), limit=140),
                "current_transcript": _trim_text(str(current.get("transcript") or ""), limit=140),
            }
        )
        if len(duplicates) >= 3:
            break
    if not duplicates:
        return None
    return {"count": len(duplicates), "duplicates": duplicates}


def compute_duplicate_step_reply_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    if len(accepted) < 2:
        return None

    def normalize(text: str) -> str:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned

    duplicates: list[dict[str, Any]] = []
    for previous, current in zip(accepted, accepted[1:], strict=False):
        if str(previous.get("suggested_action") or "") != str(current.get("suggested_action") or ""):
            continue
        previous_reply = normalize(str(previous.get("assistant_reply") or ""))
        current_reply = normalize(str(current.get("assistant_reply") or ""))
        if not previous_reply or previous_reply != current_reply:
            continue
        previous_transcript = normalize(str(previous.get("transcript") or ""))
        current_transcript = normalize(str(current.get("transcript") or ""))
        if previous_transcript == current_transcript:
            continue
        duplicates.append(
            {
                "previous_turn_index": previous.get("turn_index"),
                "current_turn_index": current.get("turn_index"),
                "suggested_action": str(current.get("suggested_action") or ""),
                "assistant_reply": _trim_text(str(current.get("assistant_reply") or ""), limit=220),
                "previous_transcript": _trim_text(str(previous.get("transcript") or ""), limit=140),
                "current_transcript": _trim_text(str(current.get("transcript") or ""), limit=140),
            }
        )
        if len(duplicates) >= 3:
            break
    if not duplicates:
        return None
    return {"count": len(duplicates), "duplicates": duplicates}


def compute_duplicate_suppression_blocked_correction_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    duplicate_step = compute_duplicate_step_reply_reason(session_dir)
    if duplicate_step is None:
        return None
    duplicates = duplicate_step.get("duplicates")
    if not isinstance(duplicates, list) or not duplicates:
        return None

    def looks_like_correction(text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        if "не так" in cleaned or "неправ" in cleaned:
            return True
        if "краще" in cleaned or "иначе" in cleaned or "інакше" in cleaned:
            return True
        if "поштомат" in cleaned or "постомат" in cleaned or "postomat" in cleaned:
            return True
        if re.search(r"(?<!\w)ні(?!\w)", cleaned) or re.search(r"(?<!\w)нет(?!\w)", cleaned):
            return True
        return False

    blocked: list[dict[str, Any]] = []
    for row in duplicates:
        if not isinstance(row, dict):
            continue
        prev_text = str(row.get("previous_transcript") or "")
        cur_text = str(row.get("current_transcript") or "")
        if looks_like_correction(cur_text) and not looks_like_correction(prev_text):
            blocked.append(row)
        if len(blocked) >= 3:
            break

    if not blocked:
        return None
    return {"count": len(blocked), "examples": blocked}


def compute_postomat_capture_fail_reason(session_dir: Path) -> str | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    mentioned: list[tuple[int, set[str]]] = []
    for row in accepted:
        digits = _extract_postomat_entities(str(row.get("transcript") or ""))
        if digits:
            mentioned.append((int(row.get("turn_index") or 0), digits))
    if not mentioned:
        return None
    mentioned.sort(key=lambda item: item[0])
    first_turn_index, digits = mentioned[0]
    for row in accepted:
        if int(row.get("turn_index") or 0) < first_turn_index:
            continue
        reply = str(row.get("assistant_reply") or "")
        reply_digits = _extract_postomat_entities(reply)
        if reply_digits & digits:
            return None
    return "fail_postomat_capture"


def compute_dead_end_without_reprompt_fail_reason(session_dir: Path) -> str | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    if not runtime_path.exists():
        return None
    runtime_payload = _read_json(runtime_path)
    call_closed_at = _extract_call_closed_at(runtime_payload)
    journal = _read_jsonl(session_dir / "segment-journal.jsonl")
    failure_ts: list[float] = []
    for row in journal:
        status = str(row.get("status") or "")
        if status not in {"validation_failed", "transcribe_failed"}:
            continue
        try:
            ts = float(row.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts > 0:
            failure_ts.append(ts)
    if not failure_ts:
        return None
    last_failure_ts = max(failure_ts)
    if call_closed_at is not None and (call_closed_at - last_failure_ts) <= 0.4:
        return None
    turns = runtime_payload.get("turns")
    assistant_starts: list[float] = []
    if isinstance(turns, dict):
        for payload in turns.values():
            if not isinstance(payload, dict):
                continue
            value = payload.get("assistant_audible_start_est_at")
            if isinstance(value, (int, float)) and float(value) > 0:
                assistant_starts.append(float(value))
    if any(ts > last_failure_ts for ts in assistant_starts):
        return None
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    if any(isinstance(row.get("fallback"), bool) and row.get("fallback") for row in worker_turns):
        return None
    return "fail_dead_end_without_reprompt"


def _looks_like_listening_ack_only_first_turn(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return True
    if any(marker in cleaned for marker in ("актуал", "актуальн", "замовл", "заказ", "підтвердж", "подтверж")):
        return False
    listening_markers = (
        "слухаю",
        "слушаю",
        "вас слухаю",
        "вас слушаю",
        "говоріть",
        "говорите",
        "на зв'язку",
        "на связи",
    )
    if any(marker in cleaned for marker in listening_markers):
        return True
    tokens = cleaned.split()
    if len(tokens) <= 2 and any(token in {"алло", "ало", "слухаю", "слушаю"} for token in tokens):
        return True
    return False


def compute_first_turn_noise_false_positive_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    if not accepted:
        return None
    accepted.sort(key=lambda row: int(row.get("turn_index") or 0))
    first = accepted[0]
    suggested_action = str(first.get("suggested_action") or "")
    if suggested_action != "confirm_order":
        return None
    transcript = str(first.get("transcript") or "")
    if not _looks_like_listening_ack_only_first_turn(transcript):
        return None
    sip_session = _load_sip_bridge_session_payload(session_dir.name) or {}
    order_id = str(sip_session.get("order_id") or "").strip()
    return {
        "reason": "listening_ack_or_noise_confirmed_order",
        "order_id": order_id or None,
        "turn_index": first.get("turn_index"),
        "audio_dump": first.get("audio_dump"),
        "transcript": _trim_text(transcript, limit=220),
        "assistant_reply": _trim_text(str(first.get("assistant_reply") or ""), limit=240),
    }


def compute_opening_playback_echo_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    if not accepted:
        return None
    accepted.sort(key=lambda row: int(row.get("turn_index") or 0))
    first = accepted[0]
    transcript = str(first.get("transcript") or "").strip()
    if not transcript:
        return None

    bootstrap_payload = _read_json(session_dir / "session-bootstrap.json")
    bootstrap = bootstrap_payload.get("bootstrap") if isinstance(bootstrap_payload, dict) else None
    conversation_start = bootstrap.get("conversation_start") if isinstance(bootstrap, dict) else None
    opening = str(conversation_start.get("reply") or "").strip() if isinstance(conversation_start, dict) else ""
    if not opening:
        return None

    def _tokens(value: str) -> set[str]:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(value or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return {token for token in cleaned.split() if len(token) >= 3}

    opening_tokens = _tokens(opening)
    transcript_tokens = _tokens(transcript)
    if len(opening_tokens) < 10 or len(transcript_tokens) < 6:
        return None
    overlap = opening_tokens & transcript_tokens
    overlap_ratio = len(overlap) / max(1, len(transcript_tokens))
    if overlap_ratio < 0.75 or len(overlap) < 6:
        return None
    if int(first.get("turn_index") or 0) > 2:
        return None
    return {
        "reason": "opening_playback_echo_suspected",
        "turn_index": first.get("turn_index"),
        "audio_dump": first.get("audio_dump"),
        "suggested_action": str(first.get("suggested_action") or ""),
        "overlap_ratio": round(float(overlap_ratio), 3),
        "transcript": _trim_text(transcript, limit=240),
        "opening_reply": _trim_text(opening, limit=260),
    }


def compute_order_confirm_carry_over_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    sip_session = _load_sip_bridge_session_payload(session_dir.name) or {}
    order_id = str(sip_session.get("order_id") or "").strip()
    if not order_id:
        return None
    records = _load_conversation_log(order_id)
    if not records:
        return None
    first_reply_idx: int | None = None
    first_reply: dict[str, Any] | None = None
    for idx, record in enumerate(records):
        if record.get("event") == "conversation_reply":
            first_reply_idx = idx
            first_reply = record if isinstance(record, dict) else None
            break
    if first_reply is None or first_reply_idx is None:
        return None
    request = first_reply.get("request")
    if not isinstance(request, dict):
        return None
    req_state = request.get("state")
    if not isinstance(req_state, dict):
        return None
    stage = _normalize_stage(req_state.get("stage"))
    order_confirmed = req_state.get("order_confirmed") is True
    transcript = req_state.get("transcript")
    if not isinstance(transcript, list):
        transcript = []
    has_user_lines = any(isinstance(line, str) and line.strip().startswith("user:") for line in transcript)
    if not (order_confirmed or has_user_lines or (stage is not None and stage != "order_confirmation")):
        return None
    return {
        "order_id": order_id,
        "first_reply_record_index": first_reply_idx,
        "request_stage": stage,
        "request_order_confirmed": bool(order_confirmed),
        "request_transcript_head": [str(line) for line in transcript[:6] if isinstance(line, str)],
        "request_user_message": _trim_text(str(request.get("user_message") or ""), limit=220),
    }


def compute_assistant_progressed_before_first_meaningful_user_turn_fail_reason(
    session_dir: Path,
) -> dict[str, Any] | None:
    sip_session = _load_sip_bridge_session_payload(session_dir.name) or {}
    order_id = str(sip_session.get("order_id") or "").strip()
    if not order_id:
        return None
    records = _load_conversation_log(order_id)
    if not records:
        return None
    first_reply_idx: int | None = None
    first_reply: dict[str, Any] | None = None
    for idx, record in enumerate(records):
        if record.get("event") == "conversation_reply":
            first_reply_idx = idx
            first_reply = record if isinstance(record, dict) else None
            break
    if first_reply is None or first_reply_idx is None:
        return None
    request = first_reply.get("request")
    response = first_reply.get("response")
    if not isinstance(request, dict) or not isinstance(response, dict):
        return None
    user_message = str(request.get("user_message") or "")
    if not _looks_like_listening_ack_only_first_turn(user_message):
        return None
    response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
    response_stage = _normalize_stage(response_state.get("stage"))
    response_order_confirmed = response_state.get("order_confirmed") is True
    progressed = bool(response_order_confirmed) or (
        response_stage is not None and response_stage != "order_confirmation"
    )
    if not progressed:
        return None
    transcript = response_state.get("transcript")
    if not isinstance(transcript, list):
        transcript = []
    meaningful_user_lines: list[str] = []
    for line in transcript:
        if not isinstance(line, str):
            continue
        if not line.strip().startswith("user:"):
            continue
        user_line = line.split("user:", maxsplit=1)[1].strip()
        if user_line and not _looks_like_listening_ack_only_first_turn(user_line):
            meaningful_user_lines.append(_trim_text(user_line, limit=140))
    if meaningful_user_lines:
        return None
    return {
        "order_id": order_id,
        "first_reply_record_index": first_reply_idx,
        "request_user_message": _trim_text(user_message, limit=220),
        "response_suggested_action": _trim_text(str(response.get("suggested_action") or ""), limit=96),
        "response_stage": response_stage,
        "response_order_confirmed": bool(response_order_confirmed),
        "response_transcript_head": [str(line) for line in transcript[:6] if isinstance(line, str)],
    }


def compute_second_delivery_turn_transcribed_not_accepted_before_call_closed_reason(
    session_dir: Path,
) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    call_closed_at = _extract_call_closed_at(runtime_payload)
    if call_closed_at is None:
        return None
    journal = _read_jsonl(session_dir / "segment-journal.jsonl")
    if not journal:
        return None

    def _is_delivery_like(text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        return any(
            token in cleaned
            for token in (
                "укрпошт",
                "нова пошта",
                "укрпочт",
                "доставка",
                "адрес",
                "адррес",
                "вулиц",
                "улиц",
                "будинок",
                "будинок",
                "буд ",
                "дом",
                "квар",
                "відділен",
                "отделен",
                "поштомат",
                "постомат",
            )
        )

    accepted_tokens: set[str] = set()
    transcribed_events: list[dict[str, Any]] = []
    for row in journal:
        status = str(row.get("status") or "")
        token = str(row.get("token") or "").strip()
        ts = _safe_float(row.get("ts"))
        if not token or ts is None or ts <= 0:
            continue
        if ts > float(call_closed_at):
            continue
        if status == "accepted":
            accepted_tokens.add(token)
            continue
        if status != "transcribed":
            continue
        transcript = str(row.get("transcript") or row.get("text") or "")
        if transcript and _is_delivery_like(transcript):
            transcribed_events.append(
                {
                    "ts": float(ts),
                    "token": token,
                    "audio_dump": row.get("audio_dump"),
                    "transcript": _trim_text(transcript, limit=240),
                }
            )
    if len(transcribed_events) < 2:
        return None
    transcribed_events.sort(key=lambda item: float(item.get("ts") or 0.0))
    second = transcribed_events[1]
    second_token = str(second.get("token") or "")
    if second_token in accepted_tokens:
        return None
    return {
        "reason": "second_delivery_turn_transcribed_but_not_accepted_before_call_closed",
        "call_closed_at": float(call_closed_at),
        "second_transcribed": second,
        "transcribed_delivery_events_head": transcribed_events[:3],
        "accepted_tokens_count": len(accepted_tokens),
    }


def compute_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed_reason(
    session_dir: Path,
) -> dict[str, Any] | None:
    s2_signals = extract_s2_signals(session_dir)
    if not s2_signals.get("detected"):
        return None
    runtime_path = session_dir / "runtime-audio-delivery.json"
    runtime_payload = _read_json(runtime_path) if runtime_path.exists() else {}
    call_closed_at = _extract_call_closed_at(runtime_payload)
    if call_closed_at is None:
        return None
    journal = _read_jsonl(session_dir / "segment-journal.jsonl")
    if not journal:
        return None

    def _is_ack(text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        return cleaned in {"так", "да", "ок", "окей", "ага", "угу"}

    def _is_delivery_method(text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        return "укрпошт" in cleaned or "нова пошта" in cleaned or "новая почта" in cleaned

    accepted_tokens: set[str] = set()
    transcribed: list[dict[str, Any]] = []
    for row in journal:
        status = str(row.get("status") or "")
        token = str(row.get("token") or "").strip()
        ts = _safe_float(row.get("ts"))
        if not token or ts is None or ts <= 0:
            continue
        if ts > float(call_closed_at):
            continue
        if status == "accepted":
            accepted_tokens.add(token)
            continue
        if status != "transcribed":
            continue
        transcript = str(row.get("transcript") or row.get("text") or "")
        if transcript:
            transcribed.append({"ts": float(ts), "token": token, "audio_dump": row.get("audio_dump"), "transcript": transcript})
    if not transcribed:
        return None
    transcribed.sort(key=lambda item: float(item.get("ts") or 0.0))

    ack_event: dict[str, Any] | None = None
    for item in transcribed:
        if _is_ack(item.get("transcript") or ""):
            ack_event = item
            break
    if ack_event is None:
        return None
    delivery_event: dict[str, Any] | None = None
    for item in transcribed:
        if float(item.get("ts") or 0.0) <= float(ack_event.get("ts") or 0.0):
            continue
        if _is_delivery_method(item.get("transcript") or ""):
            delivery_event = item
            break
    if delivery_event is None:
        return None
    delivery_token = str(delivery_event.get("token") or "")
    if delivery_token in accepted_tokens:
        return None
    return {
        "reason": "delivery_method_transcribed_but_not_accepted_before_call_closed",
        "call_closed_at": float(call_closed_at),
        "ack_transcribed": {
            "ts": float(ack_event.get("ts") or 0.0),
            "token": ack_event.get("token"),
            "audio_dump": ack_event.get("audio_dump"),
            "transcript": _trim_text(str(ack_event.get("transcript") or ""), limit=140),
        },
        "delivery_method_transcribed": {
            "ts": float(delivery_event.get("ts") or 0.0),
            "token": delivery_event.get("token"),
            "audio_dump": delivery_event.get("audio_dump"),
            "transcript": _trim_text(str(delivery_event.get("transcript") or ""), limit=220),
        },
        "accepted_tokens_count": len(accepted_tokens),
    }


def _looks_like_s2_service_question(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    if ("скільки" in cleaned or "сколько" in cleaned) and ("днів" in cleaned or "дней" in cleaned):
        return True
    if ("срок" in cleaned or "строк" in cleaned or "термин" in cleaned or "термін" in cleaned) and "достав" in cleaned:
        return True
    return False


def _normalize_stage(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip().lower() or None
    return str(value).strip().lower() or None


def extract_s2_signals(session_dir: Path) -> dict[str, Any]:
    session_id = session_dir.name
    sip_session = _load_sip_bridge_session_payload(session_id) or {}
    state = sip_session.get("conversation_state") if isinstance(sip_session, dict) else None
    if not isinstance(state, dict):
        state = {}
    order_id = str(sip_session.get("order_id") or "").strip()

    detected = False
    if str(state.get("delivery_method") or "").strip().lower() == "ukrposhta":
        detected = True
    delivery_address = str(state.get("delivery_address") or "").strip().lower()
    if any(marker in delivery_address for marker in ("шевченк", "березовиц", "терноп")):
        detected = True

    transcript = state.get("transcript")
    if not isinstance(transcript, list):
        transcript = []

    service_question_survived = None
    service_question_seen = False
    service_question_answered = False
    last_user_message: str | None = None
    for item in transcript:
        line = str(item or "").strip()
        if line.startswith("user:"):
            last_user_message = line.split("user:", maxsplit=1)[1].strip()
            if any(
                marker in last_user_message.lower()
                for marker in ("укрпошт", "шевченк", "березовиц", "терноп", "квартира", "покращену версію")
            ):
                detected = True
            if _looks_like_s2_service_question(last_user_message):
                detected = True
                service_question_seen = True
        elif line.startswith("assistant:") and service_question_seen and not service_question_answered:
            answer = line.split("assistant:", maxsplit=1)[1].strip()
            if answer:
                service_question_answered = True

    if service_question_seen:
        service_question_survived = service_question_answered and _normalize_stage(state.get("stage")) in {"upsell", "closing"}

    delivery_method = str(state.get("delivery_method") or "").strip().lower()
    delivery_address = str(state.get("delivery_address") or "").strip()
    address_lower = delivery_address.lower()
    ukrposhta_address_captured = (
        delivery_method == "ukrposhta"
        and bool(delivery_address)
        and any(marker in address_lower for marker in ("шевченк", "вулиц", "буд", "квар", "терноп"))
    )
    final_stage = _normalize_stage(state.get("stage"))
    upsell_stage_reached = bool(
        final_stage in {"upsell", "closing"}
        or state.get("upsell_offered") is True
        or state.get("upsell_accepted") is True
        or str(state.get("selected_variant") or "").strip()
    )
    upsell_accepted = bool(state.get("upsell_accepted") is True)
    bounded_fallback_len = state.get("bounded_llm_fallback_last_used_transcript_len")
    bounded_fallback_bucket = str(state.get("bounded_llm_fallback_last_bucket") or "").strip().lower() or None
    bounded_fallback_use_count: int | None = None
    if order_id:
        records = _load_conversation_log(order_id)
        if records:
            last_seen_fallback_len: int | None = None
            bounded_fallback_use_count = 0
            for record in records:
                if record.get("event") != "conversation_reply":
                    continue
                response = record.get("response")
                if not isinstance(response, dict):
                    continue
                response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
                fallback_len = response_state.get("bounded_llm_fallback_last_used_transcript_len")
                bucket = str(response_state.get("bounded_llm_fallback_last_bucket") or "").strip().lower()
                if not (isinstance(fallback_len, int) and fallback_len >= 0 and bucket == "upsell"):
                    last_seen_fallback_len = None
                    continue
                if last_seen_fallback_len != fallback_len:
                    bounded_fallback_use_count += 1
                    last_seen_fallback_len = fallback_len
    if bounded_fallback_use_count is not None:
        bounded_fallback_used_once = bounded_fallback_use_count == 1
    else:
        bounded_fallback_used_once = (
            isinstance(bounded_fallback_len, int) and bounded_fallback_len >= 0 and bounded_fallback_bucket == "upsell"
        )
    post_fallback_recovery = compute_post_fallback_recovery_fail_reason(session_dir)
    upsell_accept_after_fallback = post_fallback_recovery is None if bounded_fallback_used_once else None

    return {
        "detected": detected,
        "session_id": session_id,
        "order_id": order_id,
        "ukrposhta_address_captured": ukrposhta_address_captured,
        "delivery_method": delivery_method or None,
        "delivery_address": delivery_address or None,
        "service_question_survived": service_question_survived,
        "upsell_stage_reached": upsell_stage_reached,
        "bounded_fallback_used_once": bounded_fallback_used_once,
        "bounded_fallback_use_count": bounded_fallback_use_count,
        "bounded_fallback_last_used_transcript_len": bounded_fallback_len if isinstance(bounded_fallback_len, int) else None,
        "bounded_fallback_last_bucket": bounded_fallback_bucket,
        "upsell_accept_after_fallback": upsell_accept_after_fallback,
        "upsell_accepted": upsell_accepted,
        "selected_variant": str(state.get("selected_variant") or "").strip() or None,
        "final_stage": final_stage,
    }


def extract_s3_signals(session_dir: Path) -> dict[str, Any]:
    session_id = session_dir.name
    sip_session = _load_sip_bridge_session_payload(session_id) or {}
    state = sip_session.get("conversation_state") if isinstance(sip_session, dict) else None
    if not isinstance(state, dict):
        state = {}
    order_id = str(sip_session.get("order_id") or "").strip()
    metadata = sip_session.get("metadata") if isinstance(sip_session, dict) else None
    if not isinstance(metadata, dict):
        metadata = {}
    spoken_script_id = str(metadata.get("spoken_script_id") or "").strip() or None
    spoken_script = _load_spoken_script(spoken_script_id) if spoken_script_id else None
    fallback_target_step_raw = spoken_script.get("fallback_turn_step") if isinstance(spoken_script, dict) else None
    fallback_backup_step_raw = (
        spoken_script.get("fallback_backup_turn_step") if isinstance(spoken_script, dict) else None
    )
    fallback_target_step = fallback_target_step_raw if isinstance(fallback_target_step_raw, int) else None
    fallback_backup_step = fallback_backup_step_raw if isinstance(fallback_backup_step_raw, int) else None
    if fallback_target_step is not None and fallback_backup_step is None:
        fallback_backup_step = fallback_target_step + 1

    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    correction_turns: list[dict[str, Any]] = []
    for row in _iter_accepted_turns(worker_turns):
        suggested_action = str(row.get("suggested_action") or "")
        if suggested_action != "ask_delivery_correction":
            continue
        correction_turns.append(
            {
                "turn_index": int(row.get("turn_index") or 0),
                "audio_dump": str(row.get("audio_dump") or ""),
                "transcript": _trim_text(str(row.get("transcript") or ""), limit=180),
                "assistant_reply": _trim_text(str(row.get("assistant_reply") or ""), limit=180),
            }
        )
    correction_turns.sort(key=lambda item: int(item.get("turn_index") or 0))
    if not correction_turns:
        accepted = list(_iter_accepted_turns(worker_turns))
        accepted.sort(key=lambda row: int(row.get("turn_index") or 0))

        def extract_city(reply: str) -> str | None:
            match = re.search(r"\(([^()]{2,80})\)", str(reply or ""))
            if not match:
                return None
            candidate = match.group(1).split(",", maxsplit=1)[0].strip()
            if not candidate:
                return None
            if re.search(r"\d", candidate):
                return None
            cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", candidate.lower())
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
            return cleaned or None

        prev_city: str | None = None
        for row in accepted:
            action = str(row.get("suggested_action") or "")
            if action not in {"ask_delivery", "review_delivery_details"} and not action.startswith("confirm_delivery:"):
                continue
            city = extract_city(str(row.get("assistant_reply") or ""))
            if not city:
                continue
            if prev_city is not None and city != prev_city:
                correction_turns.append(
                    {
                        "turn_index": int(row.get("turn_index") or 0),
                        "audio_dump": str(row.get("audio_dump") or ""),
                        "transcript": _trim_text(str(row.get("transcript") or ""), limit=180),
                        "assistant_reply": _trim_text(str(row.get("assistant_reply") or ""), limit=180),
                        "reason": "assistant_echo_city_changed",
                        "previous_city": prev_city,
                        "current_city": city,
                    }
                )
                break
            prev_city = city
    correction_seen = bool(correction_turns)

    strict_s3_profile = bool(spoken_script_id and spoken_script_id.startswith("S3-"))
    detected = strict_s3_profile or correction_seen

    def normalize_delivery_method(value: str | None) -> str | None:
        cleaned = str(value or "").strip().lower()
        if not cleaned:
            return None
        if "ukr" in cleaned or "укр" in cleaned:
            return "ukrposhta"
        if "nova" in cleaned or "nov" in cleaned or "нов" in cleaned:
            return "nova_poshta"
        return None

    correction_lost_after_wrong_fact: bool | None = None
    correction_lost_after_wrong_fact_detail: dict[str, Any] | None = None
    if correction_turns:
        try:
            correction_turn_index = int(correction_turns[0].get("turn_index") or 0)
        except (TypeError, ValueError):
            correction_turn_index = 0
        accepted_turns = list(_iter_accepted_turns(worker_turns))
        accepted_turns.sort(key=lambda row: int(row.get("turn_index") or 0))
        user_correction_turn: dict[str, Any] | None = None
        for row in accepted_turns:
            try:
                turn_index = int(row.get("turn_index") or 0)
            except (TypeError, ValueError):
                continue
            if turn_index > correction_turn_index:
                user_correction_turn = row
                break
        expected_method: str | None = None
        if user_correction_turn is not None:
            entities = _extract_delivery_method(str(user_correction_turn.get("transcript") or ""))
            if "delivery_method:ukrposhta" in entities:
                expected_method = "ukrposhta"
            elif "delivery_method:nova_poshta" in entities:
                expected_method = "nova_poshta"
        final_method = normalize_delivery_method(state.get("delivery_method"))
        if expected_method is not None:
            correction_lost_after_wrong_fact = final_method != expected_method
            if correction_lost_after_wrong_fact:
                correction_lost_after_wrong_fact_detail = {
                    "correction_turn_index": correction_turn_index,
                    "user_correction_turn_index": int(user_correction_turn.get("turn_index") or 0)
                    if user_correction_turn is not None
                    else None,
                    "user_correction_transcript": _trim_text(
                        str((user_correction_turn or {}).get("transcript") or ""), limit=180
                    )
                    if user_correction_turn is not None
                    else None,
                    "expected_delivery_method": expected_method,
                    "final_delivery_method": final_method,
                    "spoken_script_id": spoken_script_id,
                }

    transcript = state.get("transcript")
    if not isinstance(transcript, list):
        transcript = []
    service_question_survived = None
    service_question_seen = False
    service_question_answered = False
    for item in transcript:
        line = str(item or "").strip()
        if line.startswith("user:"):
            message = line.split("user:", maxsplit=1)[1].strip()
            if _looks_like_s2_service_question(message):
                service_question_seen = True
        elif line.startswith("assistant:") and service_question_seen and not service_question_answered:
            answer = line.split("assistant:", maxsplit=1)[1].strip()
            if answer:
                service_question_answered = True
    if service_question_seen:
        service_question_survived = service_question_answered and _normalize_stage(state.get("stage")) in {"upsell", "closing"}

    bounded_fallback_len = state.get("bounded_llm_fallback_last_used_transcript_len")
    bounded_fallback_bucket = str(state.get("bounded_llm_fallback_last_bucket") or "").strip().lower() or None
    bounded_fallback_use_count: int | None = None
    explicit_accept: dict[str, Any] | None = None
    fallback_index: int | None = None
    post_fallback_recovery_detail: dict[str, Any] | None = None
    post_fallback_recovery_ok: bool | None = None
    fallback_target_status: str | None = None
    fallback_target_detail: dict[str, Any] | None = None

    if order_id:
        records = _load_conversation_log(order_id)
        if records:
            last_seen_fallback_len: int | None = None
            bounded_fallback_use_count = 0
            for idx, record in enumerate(records):
                if record.get("event") != "conversation_reply":
                    continue
                response = record.get("response")
                if not isinstance(response, dict):
                    continue
                response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
                fallback_len = response_state.get("bounded_llm_fallback_last_used_transcript_len")
                bucket = str(response_state.get("bounded_llm_fallback_last_bucket") or "").strip().lower()
                if not (isinstance(fallback_len, int) and fallback_len >= 0 and bucket == "upsell"):
                    last_seen_fallback_len = None
                    continue
                if last_seen_fallback_len != fallback_len:
                    bounded_fallback_use_count += 1
                    last_seen_fallback_len = fallback_len
                    if fallback_index is None:
                        fallback_index = idx
            post_fallback_recovery_detail = compute_post_fallback_recovery_fail_reason(session_dir)
            post_fallback_recovery_ok = post_fallback_recovery_detail is None if fallback_index is not None else None
            if spoken_script is not None and fallback_target_step is not None:
                script_user_steps = _extract_script_user_turn_steps(spoken_script)
                reply_records = [record for record in records if record.get("event") == "conversation_reply"]
                invocations: list[dict[str, Any]] = []
                prev_len: int | None = None
                prev_bucket: str | None = None
                for idx, record in enumerate(reply_records):
                    if idx >= len(script_user_steps):
                        break
                    response = record.get("response")
                    if not isinstance(response, dict):
                        continue
                    response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
                    fallback_len = response_state.get("bounded_llm_fallback_last_used_transcript_len")
                    bucket = str(response_state.get("bounded_llm_fallback_last_bucket") or "").strip().lower() or None
                    step_raw = script_user_steps[idx].get("step")
                    script_step = step_raw if isinstance(step_raw, int) else None
                    is_new = False
                    if isinstance(fallback_len, int) and fallback_len >= 0 and bucket is not None:
                        if prev_len != fallback_len or prev_bucket != bucket:
                            is_new = True
                    prev_len = fallback_len if isinstance(fallback_len, int) else None
                    prev_bucket = bucket
                    if not is_new or bucket != "upsell":
                        continue
                    request = record.get("request")
                    user_message = str(request.get("user_message") or "") if isinstance(request, dict) else ""
                    invocations.append(
                        {
                            "script_step": script_step,
                            "record_index": idx,
                            "bounded_llm_bucket": bucket,
                            "bounded_llm_fallback_last_used_transcript_len": fallback_len,
                            "user_message": _trim_text(user_message, limit=240),
                        }
                    )
                first_step = invocations[0].get("script_step") if invocations else None
                first_step_int = first_step if isinstance(first_step, int) else None
                if first_step_int == fallback_target_step:
                    fallback_target_status = "target"
                elif fallback_backup_step is not None and first_step_int == fallback_backup_step:
                    fallback_target_status = "backup_only"
                elif first_step_int is None:
                    fallback_target_status = "missing"
                else:
                    fallback_target_status = "wrong_step"
                fallback_target_detail = {
                    "spoken_script_id": spoken_script_id,
                    "fallback_target_step": fallback_target_step,
                    "fallback_backup_step": fallback_backup_step,
                    "first_upsell_fallback_step": first_step_int,
                    "first_upsell_fallback": invocations[0] if invocations else None,
                }
            if fallback_index is not None:
                for idx in range(int(fallback_index) + 1, len(records)):
                    record = records[idx]
                    if record.get("event") != "conversation_reply":
                        continue
                    request = record.get("request")
                    response = record.get("response")
                    if not isinstance(request, dict) or not isinstance(response, dict):
                        continue
                    user_message = str(request.get("user_message") or "")
                    if not _looks_like_explicit_upsell_accept(user_message):
                        continue
                    response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
                    explicit_accept = {
                        "index": idx,
                        "user_message": _trim_text(user_message, limit=240),
                        "suggested_action": str(response.get("suggested_action") or ""),
                        "response_stage": _normalize_stage(response_state.get("stage")),
                    }
                    break

    if bounded_fallback_use_count is not None:
        bounded_fallback_used_once = bounded_fallback_use_count == 1
    else:
        bounded_fallback_used_once = (
            isinstance(bounded_fallback_len, int) and bounded_fallback_len >= 0 and bounded_fallback_bucket == "upsell"
        )

    return {
        "detected": detected,
        "strict_s3_profile": strict_s3_profile,
        "session_id": session_id,
        "order_id": order_id,
        "spoken_script_id": spoken_script_id,
        "correction_seen": correction_seen,
        "correction_turns": correction_turns[:3],
        "correction_lost_after_wrong_fact": correction_lost_after_wrong_fact,
        "correction_lost_after_wrong_fact_detail": correction_lost_after_wrong_fact_detail,
        "service_question_survived": service_question_survived,
        "bounded_fallback_used_once": bounded_fallback_used_once,
        "bounded_fallback_use_count": bounded_fallback_use_count,
        "bounded_fallback_last_used_transcript_len": bounded_fallback_len if isinstance(bounded_fallback_len, int) else None,
        "bounded_fallback_last_bucket": bounded_fallback_bucket,
        "fallback_target_status": fallback_target_status,
        "fallback_target_detail": fallback_target_detail,
        "post_fallback_recovery_ok": post_fallback_recovery_ok,
        "post_fallback_recovery_detail": post_fallback_recovery_detail,
        "explicit_upsell_accept": explicit_accept,
        "explicit_upsell_accept_seen": explicit_accept is not None,
        "explicit_upsell_accept_produced_accept_upsell": (
            True if explicit_accept is not None and explicit_accept.get("suggested_action") == "accept_upsell" else False
            if explicit_accept is not None
            else None
        ),
    }


def compute_s2_fail_reason(session_dir: Path) -> str | None:
    signals = extract_s2_signals(session_dir)
    if not signals.get("detected"):
        return None
    if not signals.get("ukrposhta_address_captured"):
        return "fail_s2_ukrposhta_address_not_captured"
    survived = signals.get("service_question_survived")
    if survived is False:
        return "fail_s2_service_question_broke_stage"
    if signals.get("upsell_stage_reached") is not True:
        return "fail_s2_fallback_not_reached"
    fallback_count = signals.get("bounded_fallback_use_count")
    if isinstance(fallback_count, int):
        if fallback_count <= 0:
            return "fail_s2_bounded_fallback_missing"
        if fallback_count != 1:
            return "fail_s2_bounded_fallback_not_once"
    elif not signals.get("bounded_fallback_used_once"):
        return "fail_s2_bounded_fallback_missing"
    if signals.get("upsell_accept_after_fallback") is not True:
        return "fail_s2_upsell_accept_after_fallback"
    return None


def compute_s3_fail_reason(session_dir: Path) -> str | None:
    signals = extract_s3_signals(session_dir)
    if not signals.get("detected"):
        return None
    if signals.get("correction_seen") is not True:
        return "fail_s3_missing_correction"
    if signals.get("correction_lost_after_wrong_fact") is True:
        return "fail_s3_correction_lost_after_wrong_fact"
    survived = signals.get("service_question_survived")
    if survived is False:
        return "fail_s3_service_question_broke_stage"
    if not signals.get("strict_s3_profile"):
        return None
    fallback_count = signals.get("bounded_fallback_use_count")
    if isinstance(fallback_count, int):
        if fallback_count <= 0:
            return "fail_s3_bounded_fallback_missing"
        if fallback_count != 1:
            return "fail_s3_bounded_fallback_not_once"
    elif not signals.get("bounded_fallback_used_once"):
        return "fail_s3_bounded_fallback_missing"
    if signals.get("fallback_target_status") == "wrong_step":
        return "fail_s3_bounded_fallback_wrong_step"
    if signals.get("post_fallback_recovery_ok") is False:
        return "fail_s3_post_fallback_recovery"
    if signals.get("explicit_upsell_accept_seen") is not True:
        return "fail_s3_explicit_upsell_accept_missing"
    if signals.get("explicit_upsell_accept_produced_accept_upsell") is not True:
        return "fail_s3_explicit_accept_did_not_accept_upsell"
    return None


def _looks_like_explicit_upsell_accept(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    if any(marker in cleaned for marker in ("покращен", "улучш", "преміум", "премиум")):
        return True
    if ("давайте" in cleaned or "беру" in cleaned or "візьму" in cleaned or "возьму" in cleaned) and (
        "верс" in cleaned or "модель" in cleaned
    ):
        return True
    return False


def compute_post_fallback_recovery_fail_reason(session_dir: Path) -> dict[str, Any] | None:
    sip_session = _load_sip_bridge_session_payload(session_dir.name) or {}
    order_id = str(sip_session.get("order_id") or "").strip()
    if not order_id:
        return None
    records = _load_conversation_log(order_id)
    if not records:
        return None

    fallback_index: int | None = None
    fallback_record: dict[str, Any] | None = None
    for idx, record in enumerate(records):
        if record.get("event") != "conversation_reply":
            continue
        response = record.get("response")
        if not isinstance(response, dict):
            continue
        response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
        bounded_len = response_state.get("bounded_llm_fallback_last_used_transcript_len")
        bucket = str(response_state.get("bounded_llm_fallback_last_bucket") or "").strip().lower()
        if isinstance(bounded_len, int) and bounded_len >= 0 and bucket == "upsell":
            fallback_index = idx
            fallback_record = {
                "index": idx,
                "suggested_action": str(response.get("suggested_action") or ""),
                "bounded_llm_fallback_last_used_transcript_len": bounded_len,
                "bounded_llm_fallback_last_bucket": bucket,
            }
            break
    if fallback_index is None:
        return None

    accept_index: int | None = None
    accept_record: dict[str, Any] | None = None
    for idx in range(int(fallback_index) + 1, len(records)):
        record = records[idx]
        if record.get("event") != "conversation_reply":
            continue
        request = record.get("request")
        response = record.get("response")
        if not isinstance(request, dict) or not isinstance(response, dict):
            continue
        suggested_action = str(response.get("suggested_action") or "")
        if suggested_action == "close_without_upsell":
            return {
                "reason": "closed_without_upsell_before_accept",
                "order_id": order_id,
                "fallback": fallback_record,
                "closing": {"index": idx, "suggested_action": suggested_action},
            }
        user_message = str(request.get("user_message") or "")
        if not _looks_like_explicit_upsell_accept(user_message):
            continue
        response_state = response.get("state") if isinstance(response.get("state"), dict) else {}
        accept_index = idx
        accept_record = {
            "index": idx,
            "user_message": _trim_text(user_message, limit=240),
            "suggested_action": suggested_action,
            "response_stage": _normalize_stage(response_state.get("stage")),
        }
        break

    if accept_index is None or accept_record is None:
        return None
    if accept_record.get("suggested_action") != "accept_upsell":
        return {
            "reason": "explicit_accept_did_not_produce_accept_upsell",
            "order_id": order_id,
            "fallback": fallback_record,
            "accept_turn": accept_record,
            "expected_suggested_action": "accept_upsell",
        }
    response_stage = accept_record.get("response_stage")
    if response_stage is not None and response_stage != "closing":
        return {
            "reason": "accept_upsell_did_not_reach_closing_stage",
            "order_id": order_id,
            "fallback": fallback_record,
            "accept_turn": accept_record,
        }
    return None


def _trim_text(value: str, *, limit: int = 240) -> str:
    text = str(value or "").replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"


def _safe_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _load_runtime_turns(session_dir: Path) -> dict[int, dict[str, Any]]:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    if not runtime_path.exists():
        return {}
    payload = _read_json(runtime_path)
    turns = payload.get("turns")
    if not isinstance(turns, dict):
        return {}
    resolved: dict[int, dict[str, Any]] = {}
    for key, row in turns.items():
        if not isinstance(row, dict):
            continue
        turn_index = row.get("turn_index")
        if not isinstance(turn_index, int):
            try:
                turn_index = int(key)
            except (TypeError, ValueError):
                turn_index = None
        if isinstance(turn_index, int):
            resolved[turn_index] = row
    return resolved


def _build_scenario_steps(session_dir: Path) -> list[dict[str, Any]]:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    if not accepted:
        return []
    runtime_payload = _read_json(session_dir / "runtime-audio-delivery.json")
    call_closed_at = _extract_call_closed_at(runtime_payload)
    runtime_turns = _load_runtime_turns(session_dir)
    steps: list[dict[str, Any]] = []
    for row in accepted:
        turn_index = int(row.get("turn_index") or 0)
        runtime_row = runtime_turns.get(turn_index) or {}
        accepted_at = _safe_float(runtime_row.get("segment_policy_accepted_at"))
        audible_at = _safe_float(runtime_row.get("assistant_audible_start_est_at"))
        accepted_after_call_closed = bool(
            call_closed_at is not None and accepted_at is not None and accepted_at > float(call_closed_at)
        )
        audible_after_call_closed = bool(
            call_closed_at is not None and audible_at is not None and audible_at > float(call_closed_at)
        )
        steps.append(
            {
                "turn_index": turn_index,
                "audio_dump": str(row.get("audio_dump") or ""),
                "stage": str(row.get("stage") or ""),
                "suggested_action": str(row.get("suggested_action") or ""),
                "transcript": _trim_text(str(row.get("transcript") or "")),
                "assistant_reply": _trim_text(str(row.get("assistant_reply") or "")),
                "segment_policy_accepted_at": accepted_at,
                "session_reply_done_at": _safe_float(runtime_row.get("session_reply_done_at")),
                "assistant_audible_start_est_at": audible_at,
                "accepted_after_call_closed": accepted_after_call_closed,
                "accepted_seconds_after_close": (
                    (accepted_at - float(call_closed_at)) if accepted_after_call_closed and accepted_at is not None else None
                ),
                "audible_after_call_closed": audible_after_call_closed,
                "audible_seconds_after_close": (
                    (audible_at - float(call_closed_at)) if audible_after_call_closed and audible_at is not None else None
                ),
            }
        )
    steps.sort(key=lambda item: int(item.get("turn_index") or 0))
    return steps


def _describe_fail_reply_after_close(session_dir: Path) -> dict[str, Any]:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    payload = _read_json(runtime_path) if runtime_path.exists() else {}
    call_closed_at = _extract_call_closed_at(payload)
    turns = payload.get("turns")
    if call_closed_at is None or not isinstance(turns, dict) or not turns:
        return {
            "call_closed_at": call_closed_at,
            "reason": "missing_call_closed_or_turns",
        }
    candidates: list[dict[str, Any]] = []
    accepted_candidates: list[dict[str, Any]] = []
    for row in turns.values():
        if not isinstance(row, dict):
            continue
        audible = _safe_float(row.get("assistant_audible_start_est_at"))
        accepted_at = _safe_float(row.get("segment_policy_accepted_at"))
        if accepted_at is not None and accepted_at > float(call_closed_at):
            accepted_candidates.append(
                {
                    "turn_index": row.get("turn_index"),
                    "audio_dump": row.get("audio_dump"),
                    "segment_policy_accepted_at": accepted_at,
                    "late_seconds": accepted_at - float(call_closed_at),
                }
            )
        if audible is None:
            continue
        if audible > float(call_closed_at):
            candidates.append(
                {
                    "turn_index": row.get("turn_index"),
                    "assistant_audible_start_est_at": audible,
                    "segment_policy_accepted_at": accepted_at,
                    "late_seconds": audible - float(call_closed_at),
                }
            )
    candidates.sort(key=lambda item: float(item.get("assistant_audible_start_est_at") or 0.0))
    accepted_candidates.sort(key=lambda item: float(item.get("segment_policy_accepted_at") or 0.0))
    return {
        "call_closed_at": float(call_closed_at),
        "late_turns": candidates[:5],
        "late_audible_turns": candidates[:5],
        "late_accepted_turns": accepted_candidates[:8],
    }


def _collect_accepted_turns_after_call_closed(session_dir: Path) -> dict[str, Any] | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    payload = _read_json(runtime_path) if runtime_path.exists() else {}
    call_closed_at = _extract_call_closed_at(payload)
    if call_closed_at is None:
        return None
    turns = payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return None
    accepted_after_close: list[dict[str, Any]] = []
    for row in turns.values():
        if not isinstance(row, dict):
            continue
        accepted_at = _safe_float(row.get("segment_policy_accepted_at"))
        if accepted_at is None:
            continue
        if accepted_at > float(call_closed_at):
            accepted_after_close.append(
                {
                    "turn_index": row.get("turn_index"),
                    "audio_dump": row.get("audio_dump"),
                    "segment_policy_accepted_at": accepted_at,
                    "late_seconds": accepted_at - float(call_closed_at),
                }
            )
    accepted_after_close.sort(key=lambda item: float(item.get("segment_policy_accepted_at") or 0.0))
    if not accepted_after_close:
        return None
    return {
        "call_closed_at": float(call_closed_at),
        "count": len(accepted_after_close),
        "turns": accepted_after_close[:8],
    }


def _describe_fail_silence(session_dir: Path) -> dict[str, Any]:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    payload = _read_json(runtime_path) if runtime_path.exists() else {}
    turns = payload.get("turns")
    accepted_count = 0
    if isinstance(turns, dict):
        for row in turns.values():
            if not isinstance(row, dict):
                continue
            if _safe_float(row.get("segment_policy_accepted_at")) is not None and _safe_float(
                row.get("assistant_audible_start_est_at")
            ) is not None:
                accepted_count += 1
    return {
        "has_runtime": runtime_path.exists(),
        "turn_count": len(turns) if isinstance(turns, dict) else 0,
        "accepted_count": accepted_count,
        "call_closed_at": _extract_call_closed_at(payload),
        "last_event_type": payload.get("last_event_type"),
        "last_event_at": payload.get("last_event_at"),
    }


def _describe_fail_stale_replay_order(session_dir: Path) -> dict[str, Any]:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    max_seq_seen: int | None = None
    max_seq_dump: str | None = None
    saw_delivery_turn = False
    for row in _iter_accepted_turns(worker_turns):
        suggested = str(row.get("suggested_action") or "")
        if suggested in {"review_delivery_details", "ask_delivery"} or suggested.startswith("confirm_delivery:"):
            reply = str(row.get("assistant_reply") or "").lower()
            if any(marker in reply for marker in ("зафіксувала", "звірю доставку", "правильно зрозуміла", "доставку зафіксувала")):
                saw_delivery_turn = True
        dump = str(row.get("audio_dump") or "")
        seq = _parse_rtp_sequence(dump)
        if seq is None:
            continue
        if max_seq_seen is None:
            max_seq_seen = seq
            max_seq_dump = dump
            continue
        if saw_delivery_turn and seq < max_seq_seen:
            return {
                "previous_seq": max_seq_seen,
                "previous_audio_dump": max_seq_dump,
                "current_seq": seq,
                "current_audio_dump": dump,
                "turn_index": row.get("turn_index"),
            }
        if seq > max_seq_seen:
            max_seq_seen = seq
            max_seq_dump = dump
    return {}


def _describe_fail_postomat_capture(session_dir: Path) -> dict[str, Any]:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted = list(_iter_accepted_turns(worker_turns))
    mentioned: list[tuple[int, set[str], str]] = []
    for row in accepted:
        digits = _extract_postomat_entities(str(row.get("transcript") or ""))
        if digits:
            mentioned.append((int(row.get("turn_index") or 0), digits, _trim_text(str(row.get("transcript") or ""), limit=180)))
    if not mentioned:
        return {"reason": "no_postomat_in_transcript"}
    mentioned.sort(key=lambda item: item[0])
    first_turn_index, digits, first_transcript = mentioned[0]
    replies: list[dict[str, Any]] = []
    for row in accepted:
        if int(row.get("turn_index") or 0) < first_turn_index:
            continue
        reply = str(row.get("assistant_reply") or "")
        reply_digits = _extract_postomat_entities(reply)
        replies.append(
            {
                "turn_index": int(row.get("turn_index") or 0),
                "suggested_action": str(row.get("suggested_action") or ""),
                "assistant_reply": _trim_text(reply, limit=180),
                "matched_digits": sorted(reply_digits & digits),
            }
        )
        if reply_digits & digits:
            return {
                "digits": sorted(digits),
                "first_mentioned_turn_index": first_turn_index,
                "first_transcript": first_transcript,
                "matched_on_turn_index": int(row.get("turn_index") or 0),
                "matched_reply": _trim_text(reply, limit=180),
            }
    return {
        "digits": sorted(digits),
        "first_mentioned_turn_index": first_turn_index,
        "first_transcript": first_transcript,
        "checked_replies": replies[:12],
    }


def _describe_fail_dead_end_without_reprompt(session_dir: Path) -> dict[str, Any]:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    payload = _read_json(runtime_path) if runtime_path.exists() else {}
    call_closed_at = _extract_call_closed_at(payload)
    journal = _read_jsonl(session_dir / "segment-journal.jsonl")
    failure_rows: list[dict[str, Any]] = []
    for row in journal:
        status = str(row.get("status") or "")
        if status not in {"validation_failed", "transcribe_failed"}:
            continue
        ts = _safe_float(row.get("ts"))
        if ts is None:
            continue
        failure_rows.append(
            {
                "ts": ts,
                "status": status,
                "token": row.get("token"),
                "audio_dump": row.get("audio_dump"),
                "reason": row.get("reason"),
            }
        )
    last_failure_ts = max((row["ts"] for row in failure_rows), default=None)
    turns = payload.get("turns")
    assistant_starts: list[float] = []
    if isinstance(turns, dict):
        for row in turns.values():
            if not isinstance(row, dict):
                continue
            value = _safe_float(row.get("assistant_audible_start_est_at"))
            if value is not None:
                assistant_starts.append(value)
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    has_fallback = any(isinstance(row.get("fallback"), bool) and row.get("fallback") for row in worker_turns)
    return {
        "call_closed_at": call_closed_at,
        "last_failure_ts": last_failure_ts,
        "failure_rows_tail": sorted(failure_rows, key=lambda item: float(item["ts"]))[-5:],
        "assistant_audible_start_after_failure": bool(
            last_failure_ts is not None and any(ts > float(last_failure_ts) for ts in assistant_starts)
        ),
        "has_any_fallback": has_fallback,
    }


def _describe_fail_truncated_assistant_reply(detail: dict[str, Any] | None) -> dict[str, Any]:
    return {"detail": detail} if detail else {}


FAIL_ORDER = (
    "fail_opening_playback_echo",
    "fail_first_turn_noise_false_positive",
    "fail_assistant_progressed_before_first_meaningful_user_turn",
    "fail_duplicate_suppression_blocked_correction",
    "fail_order_confirm_carry_over",
    "fail_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed",
    "fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed",
    "fail_s2_ukrposhta_address_not_captured",
    "fail_s2_service_question_broke_stage",
    "fail_s2_fallback_not_reached",
    "fail_s2_bounded_fallback_missing",
    "fail_s2_bounded_fallback_not_once",
    "fail_s2_upsell_accept_after_fallback",
    "fail_s3_missing_correction",
    "fail_s3_correction_lost_after_wrong_fact",
    "fail_s3_service_question_broke_stage",
    "fail_s3_bounded_fallback_missing",
    "fail_s3_bounded_fallback_not_once",
    "fail_s3_bounded_fallback_wrong_step",
    "fail_s3_post_fallback_recovery",
    "fail_s3_explicit_upsell_accept_missing",
    "fail_s3_explicit_accept_did_not_accept_upsell",
    "fail_post_fallback_recovery",
    "fail_upsell_accept_after_show_prompt",
    "fail_duplicate_upsell_close_after_decline",
    "fail_duplicate_step_reply",
    "fail_session_reply_exception_500",
    "fail_call_closed_before_closing_stage",
    "fail_reply_after_close",
    "fail_reply_generated_not_audible",
    "fail_pending_playback_starvation",
    "fail_playback_turn_order_mismatch",
    "fail_pending_turn_superseded",
    "fail_audible_attribution_mismatch",
    "fail_silence",
    "fail_stale_replay_order",
    "fail_truncated_assistant_reply",
    "fail_postomat_capture",
    "fail_dead_end_without_reprompt",
)


def build_live_harness_report(session_dir: Path) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    failures: list[str] = []
    failure_details: dict[str, Any] = {}

    opening_playback_echo = compute_opening_playback_echo_fail_reason(session_dir)
    checks["opening_playback_echo"] = "ok" if opening_playback_echo is None else "fail_opening_playback_echo"
    if opening_playback_echo is not None:
        failures.append("fail_opening_playback_echo")
        failure_details["fail_opening_playback_echo"] = opening_playback_echo

    order_confirm_carry_over = compute_order_confirm_carry_over_fail_reason(session_dir)
    checks["order_confirm_carry_over"] = (
        "ok" if order_confirm_carry_over is None else "fail_order_confirm_carry_over"
    )
    if order_confirm_carry_over is not None:
        failures.append("fail_order_confirm_carry_over")
        failure_details["fail_order_confirm_carry_over"] = order_confirm_carry_over

    assistant_progressed_before_first_meaningful = compute_assistant_progressed_before_first_meaningful_user_turn_fail_reason(
        session_dir
    )
    checks["assistant_progressed_before_first_meaningful_user_turn"] = (
        "ok"
        if assistant_progressed_before_first_meaningful is None
        else "fail_assistant_progressed_before_first_meaningful_user_turn"
    )
    if assistant_progressed_before_first_meaningful is not None:
        failures.append("fail_assistant_progressed_before_first_meaningful_user_turn")
        failure_details["fail_assistant_progressed_before_first_meaningful_user_turn"] = (
            assistant_progressed_before_first_meaningful
        )

    first_turn_noise_false_positive = compute_first_turn_noise_false_positive_fail_reason(session_dir)
    checks["first_turn_noise_false_positive"] = (
        "ok" if first_turn_noise_false_positive is None else "fail_first_turn_noise_false_positive"
    )
    if first_turn_noise_false_positive is not None:
        failures.append("fail_first_turn_noise_false_positive")
        failure_details["fail_first_turn_noise_false_positive"] = first_turn_noise_false_positive

    second_delivery_turn_not_accepted = (
        compute_second_delivery_turn_transcribed_not_accepted_before_call_closed_reason(session_dir)
    )
    checks["second_delivery_turn_not_accepted_before_call_closed"] = (
        "ok"
        if second_delivery_turn_not_accepted is None
        else "fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed"
    )
    if second_delivery_turn_not_accepted is not None:
        failures.append("fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed")
        failure_details["fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed"] = (
            second_delivery_turn_not_accepted
        )

    s2_delivery_method_turn_not_accepted = (
        compute_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed_reason(session_dir)
    )
    checks["s2_delivery_method_turn_not_accepted_before_call_closed"] = (
        "ok"
        if s2_delivery_method_turn_not_accepted is None
        else "fail_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed"
    )
    if s2_delivery_method_turn_not_accepted is not None:
        failures.append("fail_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed")
        failure_details["fail_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed"] = (
            s2_delivery_method_turn_not_accepted
        )

    post_fallback_recovery = compute_post_fallback_recovery_fail_reason(session_dir)
    checks["post_fallback_recovery"] = "ok" if post_fallback_recovery is None else "fail_post_fallback_recovery"
    if post_fallback_recovery is not None:
        failures.append("fail_post_fallback_recovery")
        failure_details["fail_post_fallback_recovery"] = post_fallback_recovery

    upsell_accept = compute_upsell_accept_after_show_prompt_fail_reason(session_dir)
    checks["upsell_accept_after_show_prompt"] = "ok" if upsell_accept is None else "fail_upsell_accept_after_show_prompt"
    if upsell_accept is not None:
        failures.append("fail_upsell_accept_after_show_prompt")
        failure_details["fail_upsell_accept_after_show_prompt"] = upsell_accept

    upsell_duplicate_close = compute_duplicate_upsell_close_after_decline_fail_reason(session_dir)
    checks["duplicate_upsell_close_after_decline"] = (
        "ok" if upsell_duplicate_close is None else "fail_duplicate_upsell_close_after_decline"
    )
    if upsell_duplicate_close is not None:
        failures.append("fail_duplicate_upsell_close_after_decline")
        failure_details["fail_duplicate_upsell_close_after_decline"] = upsell_duplicate_close

    duplicate_upsell_close = compute_duplicate_upsell_close_reason(session_dir)
    checks["duplicate_upsell_close"] = "ok" if duplicate_upsell_close is None else "survived_duplicate_upsell_close"
    if duplicate_upsell_close is not None:
        failure_details["survived_duplicate_upsell_close"] = duplicate_upsell_close

    duplicate_delivery_confirmation = compute_duplicate_delivery_confirmation_reason(session_dir)
    checks["duplicate_delivery_confirmation"] = (
        "ok" if duplicate_delivery_confirmation is None else "survived_duplicate_delivery_confirmation"
    )
    if duplicate_delivery_confirmation is not None:
        failure_details["survived_duplicate_delivery_confirmation"] = duplicate_delivery_confirmation

    duplicate_step = compute_duplicate_step_reply_reason(session_dir)
    checks["duplicate_step_reply"] = "ok" if duplicate_step is None else "survived_duplicate_step_reply"
    if duplicate_step is not None:
        failure_details["survived_duplicate_step_reply"] = duplicate_step
        if int(duplicate_step.get("count") or 0) >= 2:
            failures.append("fail_duplicate_step_reply")
            failure_details["fail_duplicate_step_reply"] = duplicate_step
        if int(duplicate_step.get("count") or 0) == 1:
            checks["recovered_after_duplicate_suppression"] = "survived_after_duplicate_suppression"
            failure_details["survived_after_duplicate_suppression"] = {
                "reason": "duplicate_step_reply_suppressed_and_recovered",
                "count": int(duplicate_step.get("count") or 0),
                "example": (duplicate_step.get("duplicates") or [None])[0],
            }
        else:
            checks["recovered_after_duplicate_suppression"] = "ok"
    else:
        checks["recovered_after_duplicate_suppression"] = "ok"

    blocked_correction = compute_duplicate_suppression_blocked_correction_fail_reason(session_dir)
    checks["duplicate_suppression_blocked_correction"] = (
        "ok" if blocked_correction is None else "fail_duplicate_suppression_blocked_correction"
    )
    if blocked_correction is not None:
        failures.append("fail_duplicate_suppression_blocked_correction")
        failure_details["fail_duplicate_suppression_blocked_correction"] = blocked_correction

    session_reply_500_detail = compute_session_reply_exception_500_detail(session_dir)
    checks["session_reply_exception_500"] = "ok" if session_reply_500_detail is None else "fail_session_reply_exception_500"
    if session_reply_500_detail is not None:
        failures.append("fail_session_reply_exception_500")
        failure_details["fail_session_reply_exception_500"] = session_reply_500_detail

    reply_not_audible = compute_reply_generated_not_audible_detail(session_dir)
    checks["reply_generated_not_audible"] = "ok" if reply_not_audible is None else "fail_reply_generated_not_audible"
    if reply_not_audible is not None:
        failures.append("fail_reply_generated_not_audible")
        failure_details["fail_reply_generated_not_audible"] = reply_not_audible

    feel = compute_feel_fail_reason(session_dir)
    if reply_not_audible is not None and (feel is None or feel == "fail_silence"):
        checks["feel"] = "fail_reply_generated_not_audible"
    else:
        checks["feel"] = "ok" if feel is None else feel
    if feel is not None and not (reply_not_audible is not None and feel == "fail_silence"):
        failures.append(feel)
        if feel == "fail_reply_after_close":
            failure_details[feel] = _describe_fail_reply_after_close(session_dir)
        elif feel == "fail_silence":
            failure_details[feel] = _describe_fail_silence(session_dir)

    pending_starvation = compute_pending_playback_starvation_detail(session_dir)
    checks["pending_playback_starvation"] = (
        "ok" if pending_starvation is None else "fail_pending_playback_starvation"
    )
    if pending_starvation is not None:
        failures.append("fail_pending_playback_starvation")
        failure_details["fail_pending_playback_starvation"] = pending_starvation

    playback_mismatch = compute_playback_turn_order_mismatch_detail(session_dir)
    checks["playback_turn_order_mismatch"] = (
        "ok" if playback_mismatch is None else "fail_playback_turn_order_mismatch"
    )
    if playback_mismatch is not None:
        failures.append("fail_playback_turn_order_mismatch")
        failure_details["fail_playback_turn_order_mismatch"] = playback_mismatch

    pending_superseded = compute_pending_turn_superseded_detail(session_dir)
    checks["pending_turn_superseded"] = "ok" if pending_superseded is None else "fail_pending_turn_superseded"
    if pending_superseded is not None:
        failures.append("fail_pending_turn_superseded")
        failure_details["fail_pending_turn_superseded"] = pending_superseded

    audible_mismatch = compute_audible_attribution_mismatch_detail(session_dir)
    checks["audible_attribution"] = "ok" if audible_mismatch is None else "fail_audible_attribution_mismatch"
    if audible_mismatch is not None:
        failures.append("fail_audible_attribution_mismatch")
        failure_details["fail_audible_attribution_mismatch"] = audible_mismatch

    close_safety = compute_call_closed_before_closing_stage_detail(session_dir)
    checks["close_safety"] = "ok" if close_safety is None else "fail_call_closed_before_closing_stage"
    if close_safety is not None:
        failures.append("fail_call_closed_before_closing_stage")
        failure_details["fail_call_closed_before_closing_stage"] = close_safety

    accepted_after_close = _collect_accepted_turns_after_call_closed(session_dir)
    checks["accepted_turns_after_call_closed"] = "ok" if accepted_after_close is None else "degraded"
    if accepted_after_close is not None:
        failure_details["accepted_turns_after_call_closed"] = accepted_after_close

    replay = compute_replay_order_fail_reason(session_dir)
    checks["replay_order"] = "ok" if replay is None else replay
    if replay is not None:
        failures.append(replay)
        if replay == "fail_stale_replay_order":
            failure_details[replay] = _describe_fail_stale_replay_order(session_dir)

    truncated = compute_truncated_assistant_reply_fail_reason(session_dir)
    checks["truncated_reply"] = "ok" if truncated is None else truncated
    if truncated is not None:
        failures.append(truncated)

    postomat = compute_postomat_capture_fail_reason(session_dir)
    checks["postomat_capture"] = "ok" if postomat is None else postomat
    if postomat is not None:
        failures.append(postomat)
        if postomat == "fail_postomat_capture":
            failure_details[postomat] = _describe_fail_postomat_capture(session_dir)

    dead_end = compute_dead_end_without_reprompt_fail_reason(session_dir)
    checks["dead_end_without_reprompt"] = "ok" if dead_end is None else dead_end
    if dead_end is not None:
        failures.append(dead_end)
        if dead_end == "fail_dead_end_without_reprompt":
            failure_details[dead_end] = _describe_fail_dead_end_without_reprompt(session_dir)

    semantic_degradation = compute_semantic_degradation_reason(session_dir)
    checks["semantic_integrity"] = "ok" if semantic_degradation is None else "survived_semantic_degraded"
    if semantic_degradation is not None:
        failure_details["survived_semantic_degraded"] = semantic_degradation
        checks["loud_partial_degradation_final_success"] = "survived_loud_partial_degradation_final_success"
        failure_details["survived_loud_partial_degradation_final_success"] = {
            "reason": "semantic_degradation_but_flow_completed",
            "detail": semantic_degradation,
        }
    else:
        checks["loud_partial_degradation_final_success"] = "ok"
    missed_unique_postomat = compute_missed_unique_postomat_recovery_reason(session_dir)
    checks["unique_postomat_recovery"] = (
        "ok" if missed_unique_postomat is None else "survived_missed_unique_postomat_recovery"
    )
    if missed_unique_postomat is not None:
        failure_details["survived_missed_unique_postomat_recovery"] = missed_unique_postomat
        checks["delivered_wrong_step_recovery"] = "survived_delivered_wrong_step_recovery"
        failure_details["survived_delivered_wrong_step_recovery"] = missed_unique_postomat
    else:
        checks["delivered_wrong_step_recovery"] = "ok"

    s2_signals = extract_s2_signals(session_dir)
    if order_confirm_carry_over is not None and not s2_signals.get("detected"):
        checks["scenario_s2"] = "fail_order_confirm_carry_over"
    elif assistant_progressed_before_first_meaningful is not None and not s2_signals.get("detected"):
        checks["scenario_s2"] = "fail_assistant_progressed_before_first_meaningful_user_turn"
    elif first_turn_noise_false_positive is not None and not s2_signals.get("detected"):
        checks["scenario_s2"] = "fail_first_turn_noise_false_positive"
    elif second_delivery_turn_not_accepted is not None and not s2_signals.get("detected"):
        checks["scenario_s2"] = "fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed"
    else:
        checks["scenario_s2"] = "skipped" if not s2_signals.get("detected") else "observed"
    failure_details["scenario_s2"] = s2_signals
    if s2_signals.get("detected"):
        checks["s2_ukrposhta_address_captured"] = (
            "ok" if s2_signals.get("ukrposhta_address_captured") else "fail_s2_ukrposhta_address_not_captured"
        )
        survived = s2_signals.get("service_question_survived")
        checks["s2_service_question_survived"] = (
            "ok" if survived is None or survived is True else "fail_s2_service_question_broke_stage"
        )
        upsell_stage_reached = s2_signals.get("upsell_stage_reached") is True
        checks["s2_upsell_stage_reached"] = "ok" if upsell_stage_reached else "fail_s2_fallback_not_reached"
        if upsell_stage_reached:
            fallback_count = s2_signals.get("bounded_fallback_use_count")
            if isinstance(fallback_count, int):
                checks["s2_bounded_fallback_used_once"] = (
                    "ok"
                    if fallback_count == 1
                    else "fail_s2_bounded_fallback_missing"
                    if fallback_count <= 0
                    else "fail_s2_bounded_fallback_not_once"
                )
            else:
                checks["s2_bounded_fallback_used_once"] = (
                    "ok" if s2_signals.get("bounded_fallback_used_once") else "fail_s2_bounded_fallback_missing"
                )
            checks["s2_upsell_accept_after_fallback"] = (
                "ok"
                if s2_signals.get("upsell_accept_after_fallback") is True
                else "fail_s2_upsell_accept_after_fallback"
            )
        else:
            checks["s2_bounded_fallback_used_once"] = "fail_s2_fallback_not_reached"
            checks["s2_upsell_accept_after_fallback"] = "fail_s2_fallback_not_reached"
    s2_fail = compute_s2_fail_reason(session_dir)
    if s2_fail is not None:
        failures.append(s2_fail)
        checks["scenario_s2"] = s2_fail
        failure_details[s2_fail] = s2_signals

    s3_signals = extract_s3_signals(session_dir)
    checks["scenario_s3"] = "skipped" if not s3_signals.get("detected") else "observed"
    failure_details["scenario_s3"] = s3_signals
    if s3_signals.get("detected"):
        checks["s3_correction_seen"] = (
            "ok" if s3_signals.get("correction_seen") is True else "fail_s3_missing_correction"
        )
        correction_lost = s3_signals.get("correction_lost_after_wrong_fact")
        checks["correction_lost_after_wrong_fact"] = (
            "ok" if not correction_lost else "fail_s3_correction_lost_after_wrong_fact"
        )
        survived = s3_signals.get("service_question_survived")
        checks["s3_service_question_survived"] = (
            "ok" if survived is None or survived is True else "fail_s3_service_question_broke_stage"
        )
        if s3_signals.get("strict_s3_profile"):
            fallback_count = s3_signals.get("bounded_fallback_use_count")
            if isinstance(fallback_count, int):
                checks["s3_bounded_fallback_used_once"] = (
                    "ok"
                    if fallback_count == 1
                    else "fail_s3_bounded_fallback_missing"
                    if fallback_count <= 0
                    else "fail_s3_bounded_fallback_not_once"
                )
            else:
                checks["s3_bounded_fallback_used_once"] = (
                    "ok" if s3_signals.get("bounded_fallback_used_once") else "fail_s3_bounded_fallback_missing"
                )
            fallback_target_status = str(s3_signals.get("fallback_target_status") or "")
            checks["s3_fallback_target_step"] = (
                "ok"
                if not fallback_target_status or fallback_target_status == "target"
                else "backup_only"
                if fallback_target_status == "backup_only"
                else "fail_s3_bounded_fallback_wrong_step"
                if fallback_target_status == "wrong_step"
                else "fail_s3_bounded_fallback_missing"
                if fallback_target_status == "missing"
                else "degraded"
            )
            post_recovery_ok = s3_signals.get("post_fallback_recovery_ok")
            checks["s3_post_fallback_recovery"] = (
                "ok"
                if post_recovery_ok is True or post_recovery_ok is None
                else "fail_s3_post_fallback_recovery"
            )
            checks["s3_explicit_upsell_accept_seen"] = (
                "ok" if s3_signals.get("explicit_upsell_accept_seen") is True else "fail_s3_explicit_upsell_accept_missing"
            )
            produced_accept = s3_signals.get("explicit_upsell_accept_produced_accept_upsell")
            checks["s3_explicit_accept_produced_accept_upsell"] = (
                "ok"
                if produced_accept is True or produced_accept is None
                else "fail_s3_explicit_accept_did_not_accept_upsell"
            )
        else:
            checks["s3_bounded_fallback_used_once"] = "skipped"
            checks["s3_fallback_target_step"] = "skipped"
            checks["s3_post_fallback_recovery"] = "skipped"
            checks["s3_explicit_upsell_accept_seen"] = "skipped"
            checks["s3_explicit_accept_produced_accept_upsell"] = "skipped"
    s3_fail = compute_s3_fail_reason(session_dir)
    if s3_fail is not None:
        failures.append(s3_fail)
        checks["scenario_s3"] = s3_fail
        failure_details[s3_fail] = s3_signals
    if s3_signals.get("detected") and s3_fail is None and s3_signals.get("correction_seen") is True:
        checks["s3_survived_after_correction"] = "survived_after_correction"
        correction_turns = s3_signals.get("correction_turns")
        if isinstance(correction_turns, list):
            correction_turns = correction_turns[:2]
        else:
            correction_turns = None
        failure_details["survived_after_correction"] = {
            "reason": "delivery_correction_seen_and_flow_continued",
            "spoken_script_id": s3_signals.get("spoken_script_id"),
            "correction_turns": correction_turns,
        }
    else:
        checks["s3_survived_after_correction"] = "ok"

    final: str | None = None
    for candidate in FAIL_ORDER:
        if candidate in failures:
            final = candidate
            break
    truncation_detail = _detect_truncated_assistant_reply(session_dir)
    if truncated == "fail_truncated_assistant_reply":
        failure_details[truncated] = _describe_fail_truncated_assistant_reply(truncation_detail)
    if final is None:
        if missed_unique_postomat is not None:
            final = "survived_missed_unique_postomat_recovery"
        elif semantic_degradation is not None:
            final = "survived_semantic_degraded"
        elif duplicate_delivery_confirmation is not None:
            final = "survived_duplicate_delivery_confirmation"
        elif duplicate_upsell_close is not None:
            final = "survived_duplicate_upsell_close"
        elif duplicate_step is not None:
            final = "survived_duplicate_step_reply"
        else:
            final = "survived_correct"

    return {
        "checked_at": time.time(),
        "session_dir": str(session_dir),
        "session_id": session_dir.name,
        "verdict": final,
        "failures": failures,
        "checks": checks,
        "truncation_detail": truncation_detail,
        "scenario_steps": _build_scenario_steps(session_dir),
        "failure_details": failure_details,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Live harness verifier over one big call session_dir.")
    parser.add_argument("--session-dir", required=True)
    parser.add_argument("--report-path", default="quality/survive_live_harness_report.json")
    args = parser.parse_args(argv)

    session_dir = _resolve_path(args.session_dir)
    report_path = _resolve_path(args.report_path)
    report = build_live_harness_report(session_dir)

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report.get("verdict") == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
