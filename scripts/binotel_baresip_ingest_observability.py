from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


def append_jsonl(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return path


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(default)
    return payload if isinstance(payload, dict) else dict(default)


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def timeline_summary_path(session_dir: Path) -> Path:
    return session_dir / "ingest-timeline.json"


def timeline_events_path(session_dir: Path) -> Path:
    return session_dir / "ingest-timeline.jsonl"


def segment_journal_path(session_dir: Path) -> Path:
    return session_dir / "segment-journal.jsonl"


def load_timeline_summary(session_dir: Path) -> dict[str, Any]:
    return _read_json(
        timeline_summary_path(session_dir),
        {
            "session_id": session_dir.name,
            "call_established_at": None,
            "first_rtp_at": None,
            "accept_audio_after_ts": None,
            "first_segment_seen_at": None,
            "first_dump_ready_at": None,
            "first_segment_buffered_at": None,
            "first_segment_discarded_at": None,
            "first_segment_transcribed_at": None,
            "first_segment_accepted_at": None,
            "segment_policy_accepted_at": None,
            "session_reply_done_at": None,
            "tts_ready_at": None,
            "wav_ready_at": None,
            "assistant_audible_start_est_at": None,
            "drop_reason": None,
        },
    )


def update_timeline_summary(
    session_dir: Path,
    *,
    overwrite: bool = False,
    **fields: Any,
) -> Path:
    summary = load_timeline_summary(session_dir)
    for key, value in fields.items():
        if value is None:
            continue
        if overwrite or summary.get(key) is None:
            summary[key] = value
    return _write_json(timeline_summary_path(session_dir), summary)


def append_timeline_event(session_dir: Path, event: str, **fields: Any) -> Path:
    payload = {"ts": time.time(), "event": event, **fields}
    return append_jsonl(timeline_events_path(session_dir), payload)


def append_segment_event(
    session_dir: Path,
    *,
    token: str,
    audio_dump: str,
    status: str,
    reason: str | None = None,
    audio_mtime: float | None = None,
    transcript: str | None = None,
    reached_stt: bool | None = None,
    accepted_by_policy: bool | None = None,
    **extra: Any,
) -> Path:
    payload: dict[str, Any] = {
        "ts": time.time(),
        "token": token,
        "audio_dump": audio_dump,
        "status": status,
    }
    if reason is not None:
        payload["reason"] = reason
    if audio_mtime is not None:
        payload["audio_mtime"] = audio_mtime
    if transcript is not None:
        payload["transcript"] = transcript
    if reached_stt is not None:
        payload["reached_stt"] = reached_stt
    if accepted_by_policy is not None:
        payload["accepted_by_policy"] = accepted_by_policy
    payload.update(extra)
    path = append_jsonl(segment_journal_path(session_dir), payload)

    if status == "seen":
        update_timeline_summary(session_dir, first_segment_seen_at=payload["ts"])
    elif status == "buffered":
        update_timeline_summary(session_dir, first_segment_buffered_at=payload["ts"])
    elif status in {"discarded_before_accept_window", "discarded_playback_window", "discarded_echo", "expired"}:
        update_timeline_summary(
            session_dir,
            first_segment_discarded_at=payload["ts"],
            drop_reason=reason or status,
        )
    elif status == "transcribed":
        update_timeline_summary(session_dir, first_segment_transcribed_at=payload["ts"])
    elif status == "accepted":
        update_timeline_summary(session_dir, first_segment_accepted_at=payload["ts"])
    return path
