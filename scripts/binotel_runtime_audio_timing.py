from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

_SUMMARY_FILE_NAME = "runtime-audio-delivery.json"
_EVENTS_FILE_NAME = "runtime-audio-delivery.jsonl"
_SUMMARY_LOCK = threading.Lock()

_EVENT_TO_FIELD = {
    "audio_seen": "audio_seen_at",
    "first_partial": "first_partial_at",
    "committed": "committed_at",
    "final_transcript": "final_transcript_at",
    "segment_policy_accepted": "segment_policy_accepted_at",
    "session_reply_done": "session_reply_done_at",
    "assistant_reply_ready": "assistant_reply_ready_at",
    "tts_ready": "tts_ready_at",
    "wav_ready": "wav_ready_at",
    "spool_updated": "spool_updated_at",
    "ausrc_switch_requested": "ausrc_switch_requested_at",
    "ausrc_switch_confirmed": "ausrc_switch_confirmed_at",
    "assistant_audible_start_est": "assistant_audible_start_est_at",
    "call_closed": "call_closed_at",
    "generated_reply_not_audible": "generated_reply_not_audible_at",
    "pending_playback_starvation": "pending_playback_starvation_at",
    "playback_turn_order_mismatch": "playback_turn_order_mismatch_at",
    "pending_turn_superseded": "pending_turn_superseded_at",
}

_SUMMARY_DEFAULTS = {
    "audio_seen_at": None,
    "first_partial_at": None,
    "committed_at": None,
    "final_transcript_at": None,
    "segment_policy_accepted_at": None,
    "session_reply_done_at": None,
    "assistant_reply_ready_at": None,
    "tts_ready_at": None,
    "wav_ready_at": None,
    "spool_updated_at": None,
    "ausrc_switch_requested_at": None,
    "ausrc_switch_confirmed_at": None,
    "assistant_audible_start_est_at": None,
    "call_closed_at": None,
    "generated_reply_not_audible_at": None,
    "pending_playback_starvation_at": None,
    "playback_turn_order_mismatch_at": None,
    "pending_turn_superseded_at": None,
}

_LATENCY_SPLIT_STAGES = (
    "audio_seen_at",
    "first_partial_at",
    "final_transcript_at",
    "committed_at",
    "session_reply_done_at",
    "tts_ready_at",
    "wav_ready_at",
    "spool_updated_at",
    "ausrc_switch_confirmed_at",
    "generated_reply_not_audible_at",
)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(path)


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_worker_turn_index(session_dir: Path) -> int | None:
    state = _load_json(session_dir / "worker-state.json")
    try:
        turn_index = int(state.get("turn_index"))
    except (TypeError, ValueError):
        return None
    return turn_index if turn_index > 0 else None


def _compute_latency_split(payload: dict[str, Any]) -> dict[str, Any]:
    split: dict[str, Any] = {}
    last_stage_name: str | None = None
    last_stage_ts: float | None = None
    first_stage_ts: float | None = None
    for stage_name in _LATENCY_SPLIT_STAGES:
        raw_value = payload.get(stage_name)
        try:
            stage_ts = float(raw_value) if raw_value is not None else None
        except (TypeError, ValueError):
            stage_ts = None
        split[stage_name] = stage_ts
        if stage_ts is None:
            continue
        if first_stage_ts is None:
            first_stage_ts = stage_ts
        if last_stage_name is not None and last_stage_ts is not None:
            split[f"{last_stage_name}__to__{stage_name}"] = max(stage_ts - last_stage_ts, 0.0)
        last_stage_name = stage_name
        last_stage_ts = stage_ts
    if first_stage_ts is not None and last_stage_ts is not None:
        split["end_to_end_seconds"] = max(last_stage_ts - first_stage_ts, 0.0)
    return split


def timing_summary_path(session_dir: Path) -> Path:
    return session_dir / _SUMMARY_FILE_NAME


def timing_events_path(session_dir: Path) -> Path:
    return session_dir / _EVENTS_FILE_NAME


def ensure_runtime_audio_timing_artifacts(session_dir: Path) -> tuple[Path, Path]:
    events_path = timing_events_path(session_dir)
    summary_path = timing_summary_path(session_dir)
    with _SUMMARY_LOCK:
        events_path.parent.mkdir(parents=True, exist_ok=True)
        if not events_path.exists():
            events_path.write_text("", encoding="utf-8")
        summary = _load_json(summary_path)
        summary.setdefault("session_id", session_dir.name)
        summary.setdefault("turns", {})
        for key, value in _SUMMARY_DEFAULTS.items():
            summary.setdefault(key, value)
        summary.setdefault("latency_split", _compute_latency_split(summary))
        _write_json_atomic(summary_path, summary)
    return events_path, summary_path


def has_runtime_audio_timing_value(session_dir: Path, field_name: str) -> bool:
    _events_path, summary_path = ensure_runtime_audio_timing_artifacts(session_dir)
    with _SUMMARY_LOCK:
        summary = _load_json(summary_path)
        return summary.get(field_name) is not None


def record_runtime_audio_timing(
    session_dir: Path,
    *,
    event_type: str,
    ts: float | None = None,
    turn_index: int | None = None,
    **details: Any,
) -> tuple[Path, Path]:
    event_ts = float(ts if ts is not None else time.time())
    resolved_turn_index = turn_index if turn_index is not None else _read_worker_turn_index(session_dir)
    events_path, summary_path = ensure_runtime_audio_timing_artifacts(session_dir)
    event_payload: dict[str, Any] = {
        "ts": event_ts,
        "event_type": str(event_type),
    }
    if resolved_turn_index is not None:
        event_payload["turn_index"] = int(resolved_turn_index)
    event_payload.update(details)

    with _SUMMARY_LOCK:
        events_path.parent.mkdir(parents=True, exist_ok=True)
        with events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event_payload, ensure_ascii=False) + "\n")

        summary = _load_json(summary_path)
        summary.setdefault("session_id", session_dir.name)
        summary.setdefault("turns", {})
        for key, value in _SUMMARY_DEFAULTS.items():
            summary.setdefault(key, value)
        summary["last_event_type"] = str(event_type)
        summary["last_event_at"] = event_ts

        mapped_field = _EVENT_TO_FIELD.get(str(event_type))
        if mapped_field:
            summary[mapped_field] = event_ts

        if resolved_turn_index is not None:
            turn_key = str(int(resolved_turn_index))
            turn_payload = summary["turns"].setdefault(turn_key, {})
            turn_payload["turn_index"] = int(resolved_turn_index)
            turn_payload["last_event_type"] = str(event_type)
            turn_payload["last_event_at"] = event_ts
            if mapped_field:
                turn_payload[mapped_field] = event_ts
            for key, value in details.items():
                if key not in {"reply_preview"}:
                    turn_payload[key] = value
            turn_payload["latency_split"] = _compute_latency_split(turn_payload)

        summary["latency_split"] = _compute_latency_split(summary)

        _write_json_atomic(summary_path, summary)

    return events_path, summary_path
