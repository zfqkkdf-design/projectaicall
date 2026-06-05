from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.binotel_baresip_ingest_observability import append_timeline_event, update_timeline_summary
from scripts.binotel_baresip_ctrl_tcp import BaresipCtrlTcpClient
from scripts.binotel_baresip_transport import build_launch_command
from scripts.binotel_runtime_audio_timing import (
    ensure_runtime_audio_timing_artifacts,
    has_runtime_audio_timing_value,
    record_runtime_audio_timing,
)

MAX_OPENING_ACCEPT_DELAY_SECONDS = 4.0
DEFAULT_MESSAGE_LISTEN_WINDOW_SECONDS = 0.5
FAST_PLAYBACK_LISTEN_WINDOW_SECONDS = 0.1
PLAYBACK_SPOOL_STABILITY_SECONDS = 0.05
POST_QUESTION_RESPONSE_GRACE_SECONDS = 3.0
POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS = 0.15
POST_QUESTION_CUSTOMER_REPLY_WINDOW_SECONDS = 10.0
ACCEPTED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS = 6.0
TRANSCRIBED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS = 20.0
# Follow-up replies after the first confirmed phrase can still spend tens of
# seconds in STT + policy before the assistant turn is published. Keep the
# supervisor alive long enough for `spool_updated -> playback activation`.
SEEN_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS = 120.0
PENDING_ASSISTANT_TURN_ACTIVATION_GRACE_SECONDS = 6.0
ACTIVE_ASSISTANT_PLAYBACK_COMPLETION_GRACE_SECONDS = 1.0


@dataclass(frozen=True)
class SupervisorDeadlineConfig:
    post_question_response_grace_seconds: float
    post_question_safe_wait_switch_buffer_seconds: float
    post_question_customer_reply_window_seconds: float
    accepted_customer_turn_processing_grace_seconds: float
    transcribed_customer_turn_processing_grace_seconds: float
    seen_customer_turn_processing_grace_seconds: float
    pending_assistant_turn_activation_grace_seconds: float
    active_assistant_playback_completion_grace_seconds: float


DEFAULT_DEADLINE_CONFIG = SupervisorDeadlineConfig(
    post_question_response_grace_seconds=POST_QUESTION_RESPONSE_GRACE_SECONDS,
    post_question_safe_wait_switch_buffer_seconds=POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS,
    post_question_customer_reply_window_seconds=POST_QUESTION_CUSTOMER_REPLY_WINDOW_SECONDS,
    accepted_customer_turn_processing_grace_seconds=ACCEPTED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
    transcribed_customer_turn_processing_grace_seconds=TRANSCRIBED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
    seen_customer_turn_processing_grace_seconds=SEEN_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
    pending_assistant_turn_activation_grace_seconds=PENDING_ASSISTANT_TURN_ACTIVATION_GRACE_SECONDS,
    active_assistant_playback_completion_grace_seconds=ACTIVE_ASSISTANT_PLAYBACK_COMPLETION_GRACE_SECONDS,
)

BIG_CALL_RUN_SECONDS = 900.0
BIG_CALL_DEADLINE_CONFIG = SupervisorDeadlineConfig(
    post_question_response_grace_seconds=6.0,
    post_question_safe_wait_switch_buffer_seconds=0.05,
    post_question_customer_reply_window_seconds=30.0,
    accepted_customer_turn_processing_grace_seconds=15.0,
    transcribed_customer_turn_processing_grace_seconds=60.0,
    seen_customer_turn_processing_grace_seconds=240.0,
    pending_assistant_turn_activation_grace_seconds=20.0,
    active_assistant_playback_completion_grace_seconds=3.0,
)


@dataclass
class SupervisorArtifacts:
    profile_dir: Path
    session_dir: Path
    events_log_path: Path
    playback_log_path: Path
    state_path: Path
    stdout_log_path: Path
    stderr_log_path: Path


def wait_for_ctrl_tcp(host: str, port: int, timeout_seconds: float) -> None:
    deadline = time.time() + timeout_seconds
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with BaresipCtrlTcpClient(host, port, timeout=1.0):
                return
        except Exception as exc:  # pragma: no cover - exercised in live run
            last_error = exc
            time.sleep(0.2)
    raise TimeoutError(f"ctrl_tcp {host}:{port} did not become ready: {last_error}")


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _float_or_default(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _load_latest_worker_turn(session_dir: Path) -> dict[str, Any] | None:
    log_path = session_dir / "worker-turns.jsonl"
    if not log_path.exists():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _load_worker_turn_by_index(
    session_dir: Path,
    *,
    turn_index: int,
    wait_timeout_seconds: float = 0.0,
) -> dict[str, Any] | None:
    if turn_index <= 0:
        return None
    log_path = session_dir / "worker-turns.jsonl"
    deadline = time.time() + max(wait_timeout_seconds, 0.0)
    while True:
        if log_path.exists():
            try:
                lines = log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                try:
                    payload_turn_index = int(payload.get("turn_index"))
                except (TypeError, ValueError):
                    continue
                if payload_turn_index == turn_index:
                    return payload
        if time.time() >= deadline:
            return None
        time.sleep(0.05)


def _load_worker_turn_by_assistant_wav(
    session_dir: Path,
    *,
    assistant_wav_path: Path,
    wait_timeout_seconds: float = 0.0,
) -> dict[str, Any] | None:
    assistant_wav_str = str(assistant_wav_path.resolve())
    log_path = session_dir / "worker-turns.jsonl"
    deadline = time.time() + max(wait_timeout_seconds, 0.0)
    while True:
        if log_path.exists():
            try:
                lines = log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                assistant_wav_raw = str(payload.get("assistant_wav") or "").strip()
                if not assistant_wav_raw:
                    continue
                try:
                    payload_assistant_wav = str(Path(assistant_wav_raw).resolve())
                except OSError:
                    payload_assistant_wav = assistant_wav_raw
                if payload_assistant_wav == assistant_wav_str:
                    return payload
        if time.time() >= deadline:
            return None
        time.sleep(0.05)


def _load_worker_turn_by_assistant_wav_mtime(
    session_dir: Path,
    *,
    assistant_wav_mtime: float,
    wait_timeout_seconds: float = 0.0,
    max_mtime_delta_seconds: float = 2.0,
) -> dict[str, Any] | None:
    if assistant_wav_mtime <= 0:
        return None
    log_path = session_dir / "worker-turns.jsonl"
    deadline = time.time() + max(wait_timeout_seconds, 0.0)
    while True:
        if log_path.exists():
            try:
                lines = log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            best_payload: dict[str, Any] | None = None
            best_delta: float | None = None
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                assistant_wav_raw = str(payload.get("assistant_wav") or "").strip()
                if not assistant_wav_raw:
                    continue
                try:
                    payload_assistant_wav_path = Path(assistant_wav_raw)
                    payload_assistant_wav_mtime = payload_assistant_wav_path.stat().st_mtime
                except OSError:
                    continue
                delta = assistant_wav_mtime - payload_assistant_wav_mtime
                if delta < 0 or delta > max_mtime_delta_seconds:
                    continue
                if best_delta is None or delta < best_delta:
                    best_payload = payload
                    best_delta = delta
            if best_payload is not None:
                return best_payload
        if time.time() >= deadline:
            return None
        time.sleep(0.05)


def _resolve_activated_playback_turn_index(
    session_dir: Path,
    *,
    pending_runtime_turn_index: int,
    playback_spool_mtime: float | None = None,
    wait_timeout_seconds: float = 0.0,
) -> int | None:
    if pending_runtime_turn_index > 0:
        return pending_runtime_turn_index
    latest_assistant_wav_path = session_dir / "media" / "playback-spool" / "latest-assistant.wav"
    if not latest_assistant_wav_path.exists():
        return None
    worker_turn = _load_worker_turn_by_assistant_wav(
        session_dir,
        assistant_wav_path=latest_assistant_wav_path,
        wait_timeout_seconds=wait_timeout_seconds,
    )
    if not isinstance(worker_turn, dict):
        worker_turn = _load_worker_turn_by_assistant_wav_mtime(
            session_dir,
            assistant_wav_mtime=_float_or_default(playback_spool_mtime, 0.0),
            wait_timeout_seconds=wait_timeout_seconds,
        )
    if not isinstance(worker_turn, dict):
        return None
    try:
        turn_index = int(worker_turn.get("turn_index"))
    except (TypeError, ValueError):
        return None
    return turn_index if turn_index > 0 else None


def _should_send_playback_activation(
    *,
    playback_activation_triggered: bool,
    planned_turn_index: int | None,
    activated_turn_indexes: set[int],
) -> bool:
    if not playback_activation_triggered:
        return False
    if planned_turn_index is None or planned_turn_index <= 0:
        return True
    return planned_turn_index not in activated_turn_indexes


def _load_session_bootstrap_metadata(session_dir: Path) -> dict[str, Any] | None:
    metadata_path = session_dir / "session-bootstrap.json"
    if not metadata_path.exists():
        return None
    try:
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _load_runtime_audio_summary(session_dir: Path) -> dict[str, Any] | None:
    summary_path = session_dir / "runtime-audio-delivery.json"
    if not summary_path.exists():
        return None
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _iter_not_audible_runtime_turns(runtime_summary: dict[str, Any] | None) -> list[dict[str, Any]]:
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if not isinstance(turns, dict):
        return []
    candidates: list[tuple[int, dict[str, Any]]] = []
    for turn_payload in turns.values():
        if not isinstance(turn_payload, dict):
            continue
        try:
            turn_index = int(turn_payload.get("turn_index"))
        except (TypeError, ValueError):
            continue
        if turn_index <= 0:
            continue
        spool_updated_at = _float_or_default(turn_payload.get("spool_updated_at"), 0.0)
        wav_ready_at = _float_or_default(turn_payload.get("wav_ready_at"), 0.0)
        if spool_updated_at <= 0.0 and wav_ready_at <= 0.0:
            continue
        if turn_payload.get("assistant_audible_start_est_at") is not None or turn_payload.get("ausrc_switch_confirmed_at") is not None:
            continue
        if turn_payload.get("generated_reply_not_audible_at") is not None:
            continue
        candidates.append((turn_index, turn_payload))
    candidates.sort(key=lambda row: row[0])
    return [payload for _turn_index, payload in candidates]


def _maybe_record_generated_reply_not_audible(session_dir: Path, *, call_closed_ts: float, source: str) -> None:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    if not isinstance(runtime_summary, dict):
        return
    candidates = _iter_not_audible_runtime_turns(runtime_summary)
    if not candidates:
        return
    call_closed_at_value = _float_or_default(runtime_summary.get("call_closed_at"), call_closed_ts)
    for candidate in candidates:
        try:
            turn_index = int(candidate.get("turn_index"))
        except (TypeError, ValueError):
            continue
        spool_updated_at = _float_or_default(candidate.get("spool_updated_at"), 0.0)
        wav_ready_at = _float_or_default(candidate.get("wav_ready_at"), 0.0)
        session_reply_done_at = _float_or_default(candidate.get("session_reply_done_at"), 0.0)
        tts_ready_at = _float_or_default(candidate.get("tts_ready_at"), 0.0)
        reason = "unknown"
        if spool_updated_at > 0.0:
            reason = "spool_updated_without_audibility"
        elif wav_ready_at > 0.0:
            reason = "wav_ready_without_spool_updated"
        record_runtime_audio_timing(
            session_dir,
            event_type="generated_reply_not_audible",
            ts=call_closed_ts,
            turn_index=turn_index,
            source=str(source),
            not_audible_reason=reason,
            call_closed_at=call_closed_at_value,
            session_reply_done_at=session_reply_done_at if session_reply_done_at > 0 else None,
            tts_ready_at=tts_ready_at if tts_ready_at > 0 else None,
            wav_ready_at=wav_ready_at if wav_ready_at > 0 else None,
            spool_updated_at=spool_updated_at if spool_updated_at > 0 else None,
            not_audible_seconds_after_wav_ready=(
                max(call_closed_ts - wav_ready_at, 0.0) if wav_ready_at > 0 else None
            ),
            not_audible_seconds_after_spool_updated=(
                max(call_closed_ts - spool_updated_at, 0.0) if spool_updated_at > 0 else None
            ),
        )


def _record_pending_turn_superseded(
    session_dir: Path,
    *,
    ts: float,
    planned_turn_index: int,
    resolved_turn_index: int,
    pending_runtime_turn_index: int,
    playback_spool_mtime: float,
) -> None:
    if planned_turn_index <= 0 or resolved_turn_index <= 0:
        return
    if resolved_turn_index == planned_turn_index:
        return
    record_runtime_audio_timing(
        session_dir,
        event_type="pending_turn_superseded",
        ts=ts,
        turn_index=planned_turn_index,
        superseded_by_turn_index=resolved_turn_index,
        planned_turn_index=planned_turn_index,
        resolved_turn_index=resolved_turn_index,
        pending_runtime_turn_index=pending_runtime_turn_index,
        playback_spool_mtime=playback_spool_mtime,
    )


def _load_latest_segment_journal_entry(session_dir: Path, *, status: str) -> dict[str, Any] | None:
    journal_path = session_dir / "segment-journal.jsonl"
    if not journal_path.exists():
        return None
    try:
        lines = journal_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if str(payload.get("status") or "") == status:
            return payload
    return None


def _build_deadline_audit_snapshot(
    session_dir: Path,
    *,
    now: float,
    current_deadline: float,
    deadline_config: SupervisorDeadlineConfig,
    pending_post_question_safe_wait: dict[str, Any] | None,
    recent_terminal_event_types: list[str],
) -> dict[str, Any]:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    latest_accepted = _load_latest_segment_journal_entry(session_dir, status="accepted")
    latest_transcribed = _load_latest_segment_journal_entry(session_dir, status="transcribed")
    latest_seen = _load_latest_segment_journal_entry(session_dir, status="seen")
    try:
        deadline_config_payload = dict(deadline_config.__dict__)
    except Exception:
        deadline_config_payload = {}
    call_closed_at = None
    if isinstance(runtime_summary, dict):
        call_closed_at = runtime_summary.get("call_closed_at")
    return {
        "ts": now,
        "current_deadline": current_deadline,
        "deadline_config": deadline_config_payload,
        "pending_post_question_safe_wait": pending_post_question_safe_wait,
        "recent_terminal_event_types": list(recent_terminal_event_types),
        "latest_segment_seen": latest_seen,
        "latest_segment_transcribed": latest_transcribed,
        "latest_segment_accepted": latest_accepted,
        "call_closed_at": call_closed_at,
        "runtime_summary_present": isinstance(runtime_summary, dict),
    }


def _get_latest_activated_turn_index(runtime_summary: dict[str, Any] | None) -> int:
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if not isinstance(turns, dict):
        return 0
    latest_turn_index = 0
    for turn_payload in turns.values():
        if not isinstance(turn_payload, dict):
            continue
        if turn_payload.get("ausrc_switch_confirmed_at") is None:
            continue
        try:
            turn_index = int(turn_payload.get("turn_index"))
        except (TypeError, ValueError):
            continue
        latest_turn_index = max(latest_turn_index, turn_index)
    return latest_turn_index


def _load_pending_runtime_playback_turn(session_dir: Path) -> dict[str, Any] | None:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    latest_activated_turn_index = _get_latest_activated_turn_index(runtime_summary)
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if not isinstance(turns, dict):
        return None
    earliest_pending_turn: dict[str, Any] | None = None
    earliest_pending_turn_index: int | None = None
    for turn_payload in turns.values():
        if not isinstance(turn_payload, dict):
            continue
        try:
            turn_index = int(turn_payload.get("turn_index"))
        except (TypeError, ValueError):
            continue
        if turn_index <= latest_activated_turn_index:
            continue
        spool_updated_at = _float_or_default(turn_payload.get("spool_updated_at"), 0.0)
        if spool_updated_at <= 0:
            continue
        if earliest_pending_turn_index is None or turn_index < earliest_pending_turn_index:
            earliest_pending_turn = turn_payload
            earliest_pending_turn_index = turn_index
    return earliest_pending_turn


def _get_wav_duration_seconds(path: Path) -> float | None:
    if not path.exists():
        return None
    try:
        with wave.open(str(path), "rb") as handle:
            frame_rate = handle.getframerate()
            if frame_rate <= 0:
                return None
            return handle.getnframes() / frame_rate
    except (OSError, wave.Error):
        return None


def _load_runtime_turn_payload(session_dir: Path, *, turn_index: int) -> dict[str, Any] | None:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if not isinstance(turns, dict):
        return None
    direct_payload = turns.get(str(turn_index))
    if isinstance(direct_payload, dict):
        return direct_payload
    for turn_payload in turns.values():
        if not isinstance(turn_payload, dict):
            continue
        try:
            payload_turn_index = int(turn_payload.get("turn_index"))
        except (TypeError, ValueError):
            continue
        if payload_turn_index == turn_index:
            return turn_payload
    return None


def _build_ausrc_params_for_turn(session_dir: Path, *, turn_index: int | None, default_params: str) -> str:
    normalized_default = str(default_params or "").strip()
    if not turn_index or turn_index <= 0:
        return normalized_default
    payload = _load_runtime_turn_payload(session_dir, turn_index=int(turn_index))
    assistant_wav_path_raw = str((payload or {}).get("assistant_wav_path") or "").strip()
    if not assistant_wav_path_raw:
        return normalized_default
    return f"aufile,{assistant_wav_path_raw}"


def _active_assistant_playback_end_ts(session_dir: Path) -> float | None:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if not isinstance(turns, dict):
        return None
    best_turn_index = 0
    best_payload: dict[str, Any] | None = None
    for payload in turns.values():
        if not isinstance(payload, dict):
            continue
        try:
            turn_index = int(payload.get("turn_index"))
        except (TypeError, ValueError):
            continue
        if turn_index <= best_turn_index:
            continue
        switch_confirmed_ts = _float_or_default(payload.get("ausrc_switch_confirmed_at"), 0.0)
        if switch_confirmed_ts <= 0:
            continue
        assistant_wav_path_raw = str(payload.get("assistant_wav_path") or "").strip()
        if not assistant_wav_path_raw:
            continue
        duration = _get_wav_duration_seconds(Path(assistant_wav_path_raw))
        if not duration or duration <= 0:
            continue
        best_turn_index = turn_index
        best_payload = payload
    if best_payload is None:
        return None
    switch_confirmed_ts = _float_or_default(best_payload.get("ausrc_switch_confirmed_at"), 0.0)
    assistant_wav_path_raw = str(best_payload.get("assistant_wav_path") or "").strip()
    duration = _get_wav_duration_seconds(Path(assistant_wav_path_raw)) or 0.0
    if switch_confirmed_ts <= 0 or duration <= 0:
        return None
    return float(switch_confirmed_ts + duration)


def _assistant_reply_expects_customer_reply(assistant_reply: str) -> bool:
    normalized_reply = str(assistant_reply or "").strip().lower()
    if not normalized_reply:
        return False
    if "?" in normalized_reply:
        return True
    reply_prompt_markers = (
        "підкажіть",
        "скажіть",
        "назвіть",
        "уточніть",
        "оберіть",
        "підтвердіть",
        "подтвердите",
    )
    return any(marker in normalized_reply for marker in reply_prompt_markers)


def maybe_extend_post_question_response_deadline(
    session_dir: Path,
    *,
    deadline_config: SupervisorDeadlineConfig,
    current_deadline: float,
    switch_confirmed_ts: float,
    applied_turn_indexes: set[int],
    turn_index: int | None = None,
    wait_for_turn_seconds: float = 0.0,
) -> tuple[float, dict[str, Any] | None]:
    if turn_index is not None:
        latest_turn = _load_worker_turn_by_index(
            session_dir,
            turn_index=turn_index,
            wait_timeout_seconds=wait_for_turn_seconds,
        )
    else:
        latest_turn = _load_latest_worker_turn(session_dir)
    if not isinstance(latest_turn, dict):
        return current_deadline, None
    try:
        turn_index = int(latest_turn.get("turn_index"))
    except (TypeError, ValueError):
        return current_deadline, None
    if turn_index <= 0 or turn_index in applied_turn_indexes:
        return current_deadline, None
    assistant_reply = str(latest_turn.get("assistant_reply") or "").strip()
    if not _assistant_reply_expects_customer_reply(assistant_reply):
        return current_deadline, None
    assistant_wav_raw = str(latest_turn.get("assistant_wav") or "").strip()
    if not assistant_wav_raw:
        return current_deadline, None
    assistant_wav_path = Path(assistant_wav_raw)
    assistant_wav_duration_seconds = _get_wav_duration_seconds(assistant_wav_path)
    if assistant_wav_duration_seconds is None or assistant_wav_duration_seconds <= 0:
        return current_deadline, None
    response_deadline = (
        switch_confirmed_ts + assistant_wav_duration_seconds + deadline_config.post_question_response_grace_seconds
    )
    new_deadline = max(current_deadline, response_deadline)
    applied_turn_indexes.add(turn_index)
    extension_payload = {
        "turn_index": turn_index,
        "assistant_reply": assistant_reply,
        "assistant_wav_path": str(assistant_wav_path),
        "assistant_wav_duration_seconds": assistant_wav_duration_seconds,
        "response_grace_seconds": deadline_config.post_question_response_grace_seconds,
        "previous_deadline": current_deadline,
        "new_deadline": new_deadline,
    }
    return new_deadline, extension_payload


def maybe_plan_post_question_safe_wait_switch(
    session_dir: Path,
    *,
    deadline_config: SupervisorDeadlineConfig,
    switch_confirmed_ts: float,
    applied_turn_indexes: set[int],
    turn_index: int | None = None,
    wait_for_turn_seconds: float = 0.0,
    force: bool = False,
) -> dict[str, Any] | None:
    if turn_index is not None:
        latest_turn = _load_worker_turn_by_index(
            session_dir,
            turn_index=turn_index,
            wait_timeout_seconds=wait_for_turn_seconds,
        )
    else:
        latest_turn = _load_latest_worker_turn(session_dir)
    if not isinstance(latest_turn, dict):
        return None
    try:
        turn_index = int(latest_turn.get("turn_index"))
    except (TypeError, ValueError):
        return None
    if turn_index <= 0 or turn_index in applied_turn_indexes:
        return None
    assistant_reply = str(latest_turn.get("assistant_reply") or "").strip()
    if not force and not _assistant_reply_expects_customer_reply(assistant_reply):
        return None
    assistant_wav_raw = str(latest_turn.get("assistant_wav") or "").strip()
    if not assistant_wav_raw:
        return None
    assistant_wav_path = Path(assistant_wav_raw)
    assistant_wav_duration_seconds = _get_wav_duration_seconds(assistant_wav_path)
    if assistant_wav_duration_seconds is None or assistant_wav_duration_seconds <= 0:
        return None
    metadata = _load_session_bootstrap_metadata(session_dir)
    if not isinstance(metadata, dict):
        return None
    hold_audio_source_path = str(metadata.get("hold_audio_source_path") or "").strip()
    if not hold_audio_source_path:
        return None
    applied_turn_indexes.add(turn_index)
    safe_wait_switch_at = (
        switch_confirmed_ts
        + assistant_wav_duration_seconds
        + deadline_config.post_question_safe_wait_switch_buffer_seconds
    )
    return {
        "turn_index": turn_index,
        "assistant_reply": assistant_reply,
        "assistant_wav_path": str(assistant_wav_path),
        "assistant_wav_duration_seconds": assistant_wav_duration_seconds,
        "hold_audio_source_path": hold_audio_source_path,
        "safe_wait_switch_at": safe_wait_switch_at,
        "customer_reply_window_deadline": safe_wait_switch_at + deadline_config.post_question_customer_reply_window_seconds,
    }


def maybe_backfill_post_question_windows(
    session_dir: Path,
    *,
    deadline_config: SupervisorDeadlineConfig,
    force_safe_wait: bool = False,
    current_deadline: float,
    post_question_grace_turn_indexes: set[int],
    post_question_safe_wait_turn_indexes: set[int],
) -> tuple[float, dict[str, Any] | None, dict[str, Any] | None]:
    latest_turn = _load_latest_worker_turn(session_dir)
    if not isinstance(latest_turn, dict):
        return current_deadline, None, None
    try:
        turn_index = int(latest_turn.get("turn_index"))
    except (TypeError, ValueError):
        return current_deadline, None, None
    if turn_index <= 0:
        return current_deadline, None, None
    runtime_turn_payload = _load_runtime_turn_payload(session_dir, turn_index=turn_index)
    if not isinstance(runtime_turn_payload, dict):
        return current_deadline, None, None
    switch_confirmed_ts = _float_or_default(runtime_turn_payload.get("ausrc_switch_confirmed_at"), 0.0)
    switch_ts_source = "ausrc_switch_confirmed_at"
    if switch_confirmed_ts <= 0:
        switch_confirmed_ts = _float_or_default(runtime_turn_payload.get("spool_updated_at"), 0.0)
        switch_ts_source = "spool_updated_at"
    if switch_confirmed_ts <= 0:
        return current_deadline, None, None
    deadline = current_deadline
    deadline, grace_payload = maybe_extend_post_question_response_deadline(
        session_dir,
        deadline_config=deadline_config,
        current_deadline=deadline,
        switch_confirmed_ts=switch_confirmed_ts,
        applied_turn_indexes=post_question_grace_turn_indexes,
    )
    if grace_payload is not None:
        grace_payload["switch_ts_source"] = switch_ts_source
    safe_wait_payload = maybe_plan_post_question_safe_wait_switch(
        session_dir,
        deadline_config=deadline_config,
        switch_confirmed_ts=switch_confirmed_ts,
        applied_turn_indexes=post_question_safe_wait_turn_indexes,
        force=force_safe_wait,
    )
    if safe_wait_payload is not None:
        safe_wait_payload["switch_ts_source"] = switch_ts_source
    if safe_wait_payload is not None:
        customer_reply_window_deadline = _float_or_default(
            safe_wait_payload.get("customer_reply_window_deadline"),
            deadline,
        )
        deadline = max(deadline, customer_reply_window_deadline)
    return deadline, grace_payload, safe_wait_payload


def coalesce_pending_post_question_safe_wait(
    current_payload: dict[str, Any] | None,
    next_payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if next_payload is not None:
        return next_payload
    return current_payload


def maybe_extend_deadline_for_pending_turn_processing(
    session_dir: Path,
    *,
    deadline_config: SupervisorDeadlineConfig,
    current_deadline: float,
) -> tuple[float, dict[str, Any] | None]:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    latest_activated_turn_index = _get_latest_activated_turn_index(runtime_summary)
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if isinstance(turns, dict):
        latest_turn_payload: dict[str, Any] | None = None
        latest_turn_index = 0
        for turn_payload in turns.values():
            if not isinstance(turn_payload, dict):
                continue
            try:
                turn_index = int(turn_payload.get("turn_index"))
            except (TypeError, ValueError):
                continue
            if turn_index > latest_turn_index:
                latest_turn_index = turn_index
                latest_turn_payload = turn_payload
        if latest_turn_payload is not None and latest_turn_index > latest_activated_turn_index:
            activation_anchor = latest_turn_payload.get("spool_updated_at")
            reason = "pending_assistant_turn_activation"
            if activation_anchor is None:
                activation_anchor = latest_turn_payload.get("assistant_reply_ready_at")
                reason = "pending_assistant_turn_publication"
            activation_anchor_ts = _float_or_default(activation_anchor, 0.0)
            if activation_anchor_ts > 0:
                new_deadline = max(
                    current_deadline,
                    activation_anchor_ts + deadline_config.pending_assistant_turn_activation_grace_seconds,
                )
                if new_deadline > current_deadline:
                    return new_deadline, {
                        "reason": reason,
                        "turn_index": latest_turn_index,
                        "activation_anchor_ts": activation_anchor_ts,
                        "latest_activated_turn_index": latest_activated_turn_index,
                        "grace_seconds": deadline_config.pending_assistant_turn_activation_grace_seconds,
                        "previous_deadline": current_deadline,
                        "new_deadline": new_deadline,
                    }
    latest_accepted_entry = _load_latest_segment_journal_entry(session_dir, status="accepted")
    accepted_ts = _float_or_default((latest_accepted_entry or {}).get("ts"), 0.0)
    if accepted_ts > 0:
        accepted_audio_dump = str((latest_accepted_entry or {}).get("audio_dump") or "").strip()
        new_deadline = max(
            current_deadline,
            accepted_ts + deadline_config.accepted_customer_turn_processing_grace_seconds,
        )
        if new_deadline > current_deadline:
            return new_deadline, {
                "reason": "accepted_customer_turn_processing",
                "audio_dump": accepted_audio_dump,
                "accepted_ts": accepted_ts,
                "latest_activated_turn_index": latest_activated_turn_index,
                "grace_seconds": deadline_config.accepted_customer_turn_processing_grace_seconds,
                "previous_deadline": current_deadline,
                "new_deadline": new_deadline,
            }

    latest_transcribed_entry = _load_latest_segment_journal_entry(session_dir, status="transcribed")
    transcribed_ts = _float_or_default((latest_transcribed_entry or {}).get("ts"), 0.0)
    if transcribed_ts > accepted_ts:
        transcribed_audio_dump = str((latest_transcribed_entry or {}).get("audio_dump") or "").strip()
        new_deadline = max(
            current_deadline,
            transcribed_ts + deadline_config.transcribed_customer_turn_processing_grace_seconds,
        )
        if new_deadline > current_deadline:
            return new_deadline, {
                "reason": "transcribed_customer_turn_processing",
                "audio_dump": transcribed_audio_dump,
                "transcribed_ts": transcribed_ts,
                "latest_activated_turn_index": latest_activated_turn_index,
                "grace_seconds": deadline_config.transcribed_customer_turn_processing_grace_seconds,
                "previous_deadline": current_deadline,
                "new_deadline": new_deadline,
            }

    latest_seen_entry = _load_latest_segment_journal_entry(session_dir, status="seen")
    seen_ts = _float_or_default((latest_seen_entry or {}).get("ts"), 0.0)
    if seen_ts > max(accepted_ts, transcribed_ts):
        seen_audio_dump = str((latest_seen_entry or {}).get("audio_dump") or "").strip()
        new_deadline = max(
            current_deadline,
            seen_ts + deadline_config.seen_customer_turn_processing_grace_seconds,
        )
        if new_deadline > current_deadline:
            return new_deadline, {
                "reason": "seen_customer_turn_processing",
                "audio_dump": seen_audio_dump,
                "seen_ts": seen_ts,
                "latest_activated_turn_index": latest_activated_turn_index,
                "grace_seconds": deadline_config.seen_customer_turn_processing_grace_seconds,
                "previous_deadline": current_deadline,
                "new_deadline": new_deadline,
            }
    return current_deadline, None


def maybe_extend_deadline_for_active_assistant_playback(
    session_dir: Path,
    *,
    deadline_config: SupervisorDeadlineConfig,
    current_deadline: float,
) -> tuple[float, dict[str, Any] | None]:
    runtime_summary = _load_runtime_audio_summary(session_dir)
    turns = runtime_summary.get("turns") if isinstance(runtime_summary, dict) else None
    if not isinstance(turns, dict):
        return current_deadline, None
    latest_active_turn: dict[str, Any] | None = None
    latest_active_turn_index = 0
    for turn_payload in turns.values():
        if not isinstance(turn_payload, dict):
            continue
        try:
            turn_index = int(turn_payload.get("turn_index"))
        except (TypeError, ValueError):
            continue
        if turn_index <= latest_active_turn_index:
            continue
        if _float_or_default(turn_payload.get("ausrc_switch_confirmed_at"), 0.0) <= 0:
            continue
        latest_active_turn = turn_payload
        latest_active_turn_index = turn_index
    if latest_active_turn is None:
        return current_deadline, None
    if _float_or_default(latest_active_turn.get("call_closed_at"), 0.0) > 0:
        return current_deadline, None
    assistant_wav_path_raw = str(latest_active_turn.get("assistant_wav_path") or "").strip()
    if not assistant_wav_path_raw:
        return current_deadline, None
    assistant_wav_duration_seconds = _get_wav_duration_seconds(Path(assistant_wav_path_raw))
    if not assistant_wav_duration_seconds or assistant_wav_duration_seconds <= 0:
        return current_deadline, None
    switch_confirmed_ts = _float_or_default(latest_active_turn.get("ausrc_switch_confirmed_at"), 0.0)
    if switch_confirmed_ts <= 0:
        return current_deadline, None
    playback_completion_deadline = (
        switch_confirmed_ts
        + assistant_wav_duration_seconds
        + deadline_config.active_assistant_playback_completion_grace_seconds
    )
    new_deadline = max(current_deadline, playback_completion_deadline)
    if new_deadline <= current_deadline:
        return current_deadline, None
    return new_deadline, {
        "reason": "active_assistant_playback_completion",
        "turn_index": latest_active_turn_index,
        "assistant_wav_path": assistant_wav_path_raw,
        "assistant_wav_duration_seconds": assistant_wav_duration_seconds,
        "switch_confirmed_ts": switch_confirmed_ts,
        "grace_seconds": deadline_config.active_assistant_playback_completion_grace_seconds,
        "previous_deadline": current_deadline,
        "new_deadline": new_deadline,
    }


def update_session_accept_audio_window(session_dir: Path, *, call_established_ts: float) -> dict[str, Any] | None:
    metadata_path = session_dir / "session-bootstrap.json"
    if not metadata_path.exists():
        return None
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(metadata, dict):
        return None

    opening_duration_seconds = _float_or_default(metadata.get("assistant_opening_duration_seconds") or 0.0, 0.0)
    opening_guard_seconds = _float_or_default(metadata.get("assistant_opening_guard_seconds") or 0.0, 0.0)
    max_opening_accept_delay_seconds = _float_or_default(
        metadata.get("max_opening_accept_delay_seconds") or MAX_OPENING_ACCEPT_DELAY_SECONDS,
        MAX_OPENING_ACCEPT_DELAY_SECONDS,
    )
    opening_accept_delay_seconds = min(
        opening_duration_seconds + opening_guard_seconds,
        max_opening_accept_delay_seconds,
    )
    existing_accept_audio_after_ts = metadata.get("accept_audio_after_ts")
    try:
        accept_audio_after_ts = min(float(existing_accept_audio_after_ts), float(call_established_ts) + opening_accept_delay_seconds)
    except (TypeError, ValueError):
        accept_audio_after_ts = float(call_established_ts) + opening_accept_delay_seconds

    metadata["call_established_ts"] = float(call_established_ts)
    metadata["accept_audio_after_ts"] = accept_audio_after_ts
    write_json(metadata_path, metadata)
    update_timeline_summary(
        session_dir,
        overwrite=True,
        call_established_at=float(call_established_ts),
        accept_audio_after_ts=accept_audio_after_ts,
    )
    append_timeline_event(
        session_dir,
        "call_established",
        call_established_at=float(call_established_ts),
        accept_audio_after_ts=accept_audio_after_ts,
        opening_accept_delay_seconds=opening_accept_delay_seconds,
        opening_accept_delay_capped=(opening_accept_delay_seconds < (opening_duration_seconds + opening_guard_seconds)),
    )
    return metadata


def get_message_listen_window_seconds(*, followup_sent: bool, followup_command: str | None) -> float:
    if followup_sent and followup_command:
        return FAST_PLAYBACK_LISTEN_WINDOW_SECONDS
    return DEFAULT_MESSAGE_LISTEN_WINDOW_SECONDS


def monitor_playback_spool(
    session_dir: Path,
    playback_log_path: Path,
    last_seen_mtime: float | None,
) -> tuple[float | None, bool]:
    latest_wav = session_dir / "media" / "playback-spool" / "latest-assistant.wav"
    if not latest_wav.exists():
        return last_seen_mtime, False
    if time.time() - latest_wav.stat().st_mtime < PLAYBACK_SPOOL_STABILITY_SECONDS:
        return last_seen_mtime, False
    current_mtime = latest_wav.stat().st_mtime
    if last_seen_mtime is None or current_mtime > last_seen_mtime:
        append_jsonl(
            playback_log_path,
            {
                "ts": time.time(),
                "event": "playback_spool_updated",
                "path": str(latest_wav),
                "size_bytes": latest_wav.stat().st_size,
            },
        )
        return current_mtime, True
    return last_seen_mtime, False


def record_followup_command_requested(
    session_dir: Path,
    *,
    followup_command: str | None,
    followup_params: str,
    ts: float,
    turn_index: int | None = None,
) -> None:
    def is_processing_ack_activation() -> bool:
        try:
            state_path = session_dir / "worker-state.json"
            if not state_path.exists():
                return False
            worker_state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return False
        try:
            published_at = float(worker_state.get("last_processing_ack_published_at") or 0.0)
        except (TypeError, ValueError):
            return False
        if published_at <= 0.0:
            return False
        return abs(float(ts) - published_at) <= 2.0

    if str(followup_command or "").strip().lower() != "ausrc":
        return
    if is_processing_ack_activation():
        return
    record_runtime_audio_timing(
        session_dir,
        event_type="ausrc_switch_requested",
        ts=ts,
        turn_index=turn_index,
        followup_command=str(followup_command),
        followup_params=str(followup_params),
    )


def record_followup_command_confirmed(
    session_dir: Path,
    *,
    followup_command: str | None,
    followup_params: str,
    response_raw: dict[str, Any],
    ts: float,
    turn_index: int | None = None,
) -> None:
    def is_processing_ack_activation() -> bool:
        try:
            state_path = session_dir / "worker-state.json"
            if not state_path.exists():
                return False
            worker_state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return False
        try:
            published_at = float(worker_state.get("last_processing_ack_published_at") or 0.0)
        except (TypeError, ValueError):
            return False
        if published_at <= 0.0:
            return False
        return abs(float(ts) - published_at) <= 2.0

    if str(followup_command or "").strip().lower() != "ausrc":
        return
    if not bool((response_raw or {}).get("ok")):
        return
    if is_processing_ack_activation():
        return
    record_runtime_audio_timing(
        session_dir,
        event_type="ausrc_switch_confirmed",
        ts=ts,
        turn_index=turn_index,
        followup_command=str(followup_command),
        followup_params=str(followup_params),
    )
    record_runtime_audio_timing(
        session_dir,
        event_type="assistant_audible_start_est",
        ts=ts,
        turn_index=turn_index,
        followup_command=str(followup_command),
        followup_params=str(followup_params),
    )
    update_timeline_summary(
        session_dir,
        assistant_audible_start_est_at=ts,
    )


def record_ctrl_message_timing(session_dir: Path, *, message_raw: dict[str, Any], ts: float) -> None:
    if not bool((message_raw or {}).get("event")):
        return
    if str((message_raw or {}).get("type") or "") != "CALL_CLOSED":
        return
    record_runtime_audio_timing(
        session_dir,
        event_type="call_closed",
        ts=ts,
        call_id=str((message_raw or {}).get("id") or ""),
        source="ctrl_event",
    )
    _maybe_record_generated_reply_not_audible(session_dir, call_closed_ts=ts, source="ctrl_event")


def parse_reginfo_payload(data: str) -> dict[str, Any]:
    stripped = (data or "").replace("\u001b[33m", "").replace("\u001b[;m", "")
    lines = [line.rstrip() for line in stripped.splitlines() if line.strip()]
    agents: list[dict[str, Any]] = []
    for line in lines:
        if not line.startswith("> "):
            continue
        body = line[2:].strip()
        expires = None
        if "Expires " in body:
            body, expires_part = body.rsplit("Expires ", 1)
            expires = expires_part.strip()
        parts = body.split()
        aor = parts[0] if parts else ""
        status = parts[1] if len(parts) > 1 else ""
        agents.append({"aor": aor, "status": status, "expires": expires})
    return {"agents": agents, "raw": data}


def build_supervisor_launch_command(profile_dir: Path) -> list[str]:
    # Let the supervisor own lifecycle decisions. baresip's internal -t timeout
    # can expire before dynamic deadline extensions for playback/reply handling.
    return build_launch_command(profile_dir)


def is_transport_terminal_event(message_raw: dict[str, Any] | None) -> bool:
    if not bool((message_raw or {}).get("event")):
        return False
    return str((message_raw or {}).get("type") or "") in {"SHUTDOWN", "UNREGISTERING", "EXIT", "CALL_CLOSED"}


def is_registration_ready(reginfo: dict[str, Any] | None) -> bool:
    if not isinstance(reginfo, dict):
        return False
    agents = reginfo.get("agents") or []
    if not agents:
        return False
    for agent in agents:
        status = str((agent or {}).get("status") or "").strip().lower()
        expires = str((agent or {}).get("expires") or "").strip().lower()
        if status in {"", "err", "zzz"}:
            return False
        if expires in {"", "0", "0s"}:
            return False
    return True


def run_supervisor(
    *,
    profile_dir: Path,
    session_dir: Path,
    ctrl_host: str,
    ctrl_port: int,
    startup_timeout: float,
    run_seconds: float,
    deadline_config: SupervisorDeadlineConfig | None = None,
    auto_hold_after_playback: bool = False,
    command: str | None = None,
    params: str = "",
    poll_command: str = "reginfo",
    poll_interval: float = 0.25,
    password: str | None = None,
    followup_command: str | None = None,
    followup_params: str = "",
    followup_event_type: str | None = None,
    followup_delay: float = 0.0,
) -> SupervisorArtifacts:
    runtime_dir = session_dir / "transport-supervisor"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    ensure_runtime_audio_timing_artifacts(session_dir)
    events_log_path = runtime_dir / "ctrl-events.jsonl"
    playback_log_path = runtime_dir / "playback-updates.jsonl"
    state_path = runtime_dir / "transport-state.json"
    stdout_log_path = runtime_dir / "baresip-stdout.log"
    stderr_log_path = runtime_dir / "baresip-stderr.log"

    command_line = build_supervisor_launch_command(profile_dir)
    env = dict(os.environ)
    if password:
        env["BINOTEL_SIP_PASSWORD"] = password

    with stdout_log_path.open("w", encoding="utf-8") as stdout_handle, stderr_log_path.open(
        "w", encoding="utf-8"
    ) as stderr_handle:
        process = subprocess.Popen(
            command_line,
            stdout=stdout_handle,
            stderr=stderr_handle,
            cwd=str(session_dir),
            env=env,
            text=True,
        )
        try:
            wait_for_ctrl_tcp(ctrl_host, ctrl_port, startup_timeout)
            last_seen_mtime: float | None = None
            next_poll_at = time.time()
            state_payload: dict[str, Any] = {
                "ctrl_host": ctrl_host,
                "ctrl_port": ctrl_port,
                "last_poll": None,
                "reginfo": None,
                "last_messages": [],
            }
            with BaresipCtrlTcpClient(ctrl_host, ctrl_port, timeout=2.0) as client:
                followup_sent = False
                initial_command_sent = False
                effective_deadline_config = deadline_config or DEFAULT_DEADLINE_CONFIG
                deadline = time.time() + run_seconds
                post_question_grace_turn_indexes: set[int] = set()
                post_question_safe_wait_turn_indexes: set[int] = set()
                runtime_playback_backfill_turn_indexes: set[int] = set()
                activated_playback_turn_indexes: set[int] = set()
                pending_post_question_safe_wait: dict[str, Any] | None = None
                recent_terminal_event_types: list[str] = []
                while True:
                    now = time.time()
                    deadline, grace_backfill_payload, safe_wait_backfill_payload = maybe_backfill_post_question_windows(
                        session_dir,
                        deadline_config=effective_deadline_config,
                        force_safe_wait=auto_hold_after_playback,
                        current_deadline=deadline,
                        post_question_grace_turn_indexes=post_question_grace_turn_indexes,
                        post_question_safe_wait_turn_indexes=post_question_safe_wait_turn_indexes,
                    )
                    if grace_backfill_payload is not None:
                        append_jsonl(
                            events_log_path,
                            {
                                "ts": now,
                                "kind": "post_question_response_grace_window_backfill",
                                **grace_backfill_payload,
                            },
                        )
                    if safe_wait_backfill_payload is not None:
                        pending_post_question_safe_wait = safe_wait_backfill_payload
                        append_jsonl(
                            events_log_path,
                            {
                                "ts": now,
                                "kind": "post_question_safe_wait_scheduled_backfill",
                                **safe_wait_backfill_payload,
                                "effective_deadline": deadline,
                                "safe_wait_followup_params": (
                                    f"aufile,{safe_wait_backfill_payload['hold_audio_source_path']}"
                                ),
                            },
                        )
                    if now >= deadline:
                        deadline_before_extension = deadline
                        append_jsonl(
                            events_log_path,
                            {
                                "ts": now,
                                "kind": "deadline_extension_evaluation",
                                "deadline_before": deadline_before_extension,
                                "grace_backfill_payload": grace_backfill_payload,
                                "safe_wait_backfill_payload": safe_wait_backfill_payload,
                                "audit": _build_deadline_audit_snapshot(
                                    session_dir,
                                    now=now,
                                    current_deadline=deadline_before_extension,
                                    deadline_config=effective_deadline_config,
                                    pending_post_question_safe_wait=pending_post_question_safe_wait,
                                    recent_terminal_event_types=recent_terminal_event_types[-8:],
                                ),
                                "process_returncode": process.poll(),
                                "followup_sent": followup_sent,
                                "followup_command": followup_command,
                            },
                        )
                        deadline, pending_payload = maybe_extend_deadline_for_pending_turn_processing(
                            session_dir,
                            deadline_config=effective_deadline_config,
                            current_deadline=deadline,
                        )
                        if pending_payload is None:
                            deadline, pending_payload = maybe_extend_deadline_for_active_assistant_playback(
                                session_dir,
                                deadline_config=effective_deadline_config,
                                current_deadline=deadline,
                            )
                        if pending_payload is not None:
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": now,
                                    "kind": "pending_turn_processing_deadline_extension",
                                    **pending_payload,
                                },
                            )
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": now,
                                    "kind": "deadline_extended",
                                    "deadline_before": deadline_before_extension,
                                    "deadline_after": deadline,
                                    "selected_extension": pending_payload,
                                },
                            )
                        else:
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": now,
                                    "kind": "deadline_expired",
                                    "deadline_before": deadline_before_extension,
                                    "audit": _build_deadline_audit_snapshot(
                                        session_dir,
                                        now=now,
                                        current_deadline=deadline_before_extension,
                                        deadline_config=effective_deadline_config,
                                        pending_post_question_safe_wait=pending_post_question_safe_wait,
                                        recent_terminal_event_types=recent_terminal_event_types[-8:],
                                    ),
                                    "process_returncode": process.poll(),
                                    "followup_sent": followup_sent,
                                    "followup_command": followup_command,
                                },
                            )
                            break
                    if pending_post_question_safe_wait is not None:
                        safe_wait_switch_at = _float_or_default(
                            pending_post_question_safe_wait.get("safe_wait_switch_at"),
                            0.0,
                        )
                        if safe_wait_switch_at > 0 and time.time() >= safe_wait_switch_at:
                            hold_audio_source_path = str(
                                pending_post_question_safe_wait.get("hold_audio_source_path") or ""
                            ).strip()
                            if hold_audio_source_path:
                                safe_wait_params = f"aufile,{hold_audio_source_path}"
                                safe_wait_request_ts = time.time()
                                append_jsonl(
                                    events_log_path,
                                    {
                                        "ts": safe_wait_request_ts,
                                        "kind": "post_question_safe_wait_requested",
                                        "turn_index": pending_post_question_safe_wait.get("turn_index"),
                                        "followup_command": "ausrc",
                                        "followup_params": safe_wait_params,
                                    },
                                )
                                safe_wait_response = client.send_command("ausrc", safe_wait_params)
                                safe_wait_confirmed_ts = time.time()
                                append_jsonl(
                                    events_log_path,
                                    {
                                        "ts": safe_wait_confirmed_ts,
                                        "kind": "post_question_safe_wait_response",
                                        "turn_index": pending_post_question_safe_wait.get("turn_index"),
                                        "response": safe_wait_response.raw.get("response"),
                                        "ok": safe_wait_response.raw.get("ok"),
                                        "data": safe_wait_response.raw.get("data"),
                                        "token": safe_wait_response.raw.get("token"),
                                    },
                                )
                            pending_post_question_safe_wait = None
                    last_seen_mtime, playback_updated = monitor_playback_spool(
                        session_dir,
                        playback_log_path,
                        last_seen_mtime,
                    )
                    playback_activation_triggered = playback_updated
                    pending_runtime_turn: dict[str, Any] | None = None
                    pending_runtime_turn_index = 0
                    if followup_sent and followup_command:
                        pending_runtime_turn = _load_pending_runtime_playback_turn(session_dir)
                        if isinstance(pending_runtime_turn, dict):
                            try:
                                pending_runtime_turn_index = int(pending_runtime_turn.get("turn_index"))
                            except (TypeError, ValueError):
                                pending_runtime_turn_index = 0
                    if isinstance(pending_runtime_turn, dict) and pending_runtime_turn_index > 0:
                        spool_updated_at = _float_or_default(pending_runtime_turn.get("spool_updated_at"), 0.0)
                        if spool_updated_at > 0.0:
                            pending_age_seconds = max(time.time() - spool_updated_at, 0.0)
                            starvation_threshold = _float_or_default(
                                effective_deadline_config.pending_assistant_turn_activation_grace_seconds,
                                PENDING_ASSISTANT_TURN_ACTIVATION_GRACE_SECONDS,
                            )
                            if pending_age_seconds >= starvation_threshold:
                                current_turn_payload = _load_runtime_turn_payload(
                                    session_dir,
                                    turn_index=pending_runtime_turn_index,
                                )
                                if (
                                    not isinstance(current_turn_payload, dict)
                                    or current_turn_payload.get("pending_playback_starvation_at") is None
                                ):
                                    record_runtime_audio_timing(
                                        session_dir,
                                        event_type="pending_playback_starvation",
                                        ts=time.time(),
                                        turn_index=pending_runtime_turn_index,
                                        spool_updated_at=spool_updated_at,
                                        pending_age_seconds=pending_age_seconds,
                                        pending_runtime_turn_index=pending_runtime_turn_index,
                                    )
                    active_playback_end_ts = _active_assistant_playback_end_ts(session_dir)
                    if followup_sent and followup_command and isinstance(pending_runtime_turn, dict):
                        if (
                            not playback_activation_triggered
                            and pending_runtime_turn_index > 0
                            and pending_runtime_turn_index not in runtime_playback_backfill_turn_indexes
                        ):
                            runtime_playback_backfill_turn_indexes.add(pending_runtime_turn_index)
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": time.time(),
                                    "kind": "playback_activation_backfill",
                                    "turn_index": pending_runtime_turn_index,
                                    "spool_updated_at": pending_runtime_turn.get("spool_updated_at"),
                                    "assistant_wav_path": pending_runtime_turn.get("assistant_wav_path"),
                                },
                            )
                        if pending_runtime_turn_index > 0:
                            if active_playback_end_ts is None or time.time() >= active_playback_end_ts:
                                playback_activation_triggered = True
                            else:
                                append_jsonl(
                                    events_log_path,
                                    {
                                        "ts": time.time(),
                                        "kind": "playback_activation_deferred_active_playback",
                                        "turn_index": pending_runtime_turn_index,
                                        "active_playback_end_ts": active_playback_end_ts,
                                    },
                                )
                    planned_playback_turn_index = _resolve_activated_playback_turn_index(
                        session_dir,
                        pending_runtime_turn_index=pending_runtime_turn_index,
                        playback_spool_mtime=last_seen_mtime,
                        wait_timeout_seconds=0.0,
                    )
                    if not _should_send_playback_activation(
                        playback_activation_triggered=playback_activation_triggered,
                        planned_turn_index=planned_playback_turn_index,
                        activated_turn_indexes=activated_playback_turn_indexes,
                    ):
                        if playback_activation_triggered and planned_playback_turn_index:
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": time.time(),
                                    "kind": "playback_activation_duplicate_skipped",
                                    "turn_index": planned_playback_turn_index,
                                },
                            )
                        playback_activation_triggered = False
                    if followup_sent and followup_command and playback_activation_triggered:
                        active_playback_end_ts = _active_assistant_playback_end_ts(session_dir)
                        if active_playback_end_ts is not None and time.time() < active_playback_end_ts:
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": time.time(),
                                    "kind": "playback_activation_skipped_active_playback",
                                    "turn_index": planned_playback_turn_index,
                                    "active_playback_end_ts": active_playback_end_ts,
                                },
                            )
                            playback_activation_triggered = False
                            continue
                        effective_followup_params = str(followup_params or "")
                        if str(followup_command or "").strip().lower() == "ausrc":
                            effective_followup_params = _build_ausrc_params_for_turn(
                                session_dir,
                                turn_index=planned_playback_turn_index,
                                default_params=effective_followup_params,
                            )
                        playback_request_ts = time.time()
                        record_followup_command_requested(
                            session_dir,
                            followup_command=followup_command,
                            followup_params=effective_followup_params,
                            ts=playback_request_ts,
                            turn_index=planned_playback_turn_index,
                        )
                        playback_response = client.send_command(followup_command, effective_followup_params)
                        playback_confirmed_ts = time.time()
                        record_followup_command_confirmed(
                            session_dir,
                            followup_command=followup_command,
                            followup_params=effective_followup_params,
                            response_raw=playback_response.raw,
                            ts=playback_confirmed_ts,
                            turn_index=planned_playback_turn_index,
                        )
                        append_jsonl(
                            events_log_path,
                            {"ts": playback_confirmed_ts, "kind": "playback_command_response", **playback_response.raw},
                        )
                        playback_turn_index = _resolve_activated_playback_turn_index(
                            session_dir,
                            pending_runtime_turn_index=pending_runtime_turn_index,
                            playback_spool_mtime=last_seen_mtime,
                            wait_timeout_seconds=0.5,
                        )
                        if (
                            planned_playback_turn_index
                            and planned_playback_turn_index > 0
                            and playback_turn_index
                            and playback_turn_index > 0
                            and playback_turn_index != planned_playback_turn_index
                        ):
                            record_runtime_audio_timing(
                                session_dir,
                                event_type="playback_turn_order_mismatch",
                                ts=playback_confirmed_ts,
                                turn_index=planned_playback_turn_index,
                                planned_turn_index=planned_playback_turn_index,
                                resolved_turn_index=playback_turn_index,
                                pending_runtime_turn_index=pending_runtime_turn_index,
                                playback_spool_mtime=last_seen_mtime,
                            )
                            _record_pending_turn_superseded(
                                session_dir,
                                ts=playback_confirmed_ts,
                                planned_turn_index=planned_playback_turn_index,
                                resolved_turn_index=playback_turn_index,
                                pending_runtime_turn_index=pending_runtime_turn_index,
                                playback_spool_mtime=last_seen_mtime,
                            )
                        if planned_playback_turn_index and planned_playback_turn_index > 0:
                            activated_playback_turn_indexes.add(planned_playback_turn_index)
                        if playback_turn_index and playback_turn_index > 0:
                            activated_playback_turn_indexes.add(playback_turn_index)
                        deadline, grace_payload = maybe_extend_post_question_response_deadline(
                            session_dir,
                            deadline_config=effective_deadline_config,
                            current_deadline=deadline,
                            switch_confirmed_ts=playback_confirmed_ts,
                            applied_turn_indexes=post_question_grace_turn_indexes,
                            turn_index=playback_turn_index,
                            wait_for_turn_seconds=0.0,
                        )
                        if grace_payload is not None:
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": playback_confirmed_ts,
                                    "kind": "post_question_response_grace_window",
                                    **grace_payload,
                                },
                            )
                        next_post_question_safe_wait = maybe_plan_post_question_safe_wait_switch(
                            session_dir,
                            deadline_config=effective_deadline_config,
                            switch_confirmed_ts=playback_confirmed_ts,
                            applied_turn_indexes=post_question_safe_wait_turn_indexes,
                            turn_index=playback_turn_index,
                            wait_for_turn_seconds=0.0,
                            force=auto_hold_after_playback,
                        )
                        pending_post_question_safe_wait = coalesce_pending_post_question_safe_wait(
                            pending_post_question_safe_wait,
                            next_post_question_safe_wait,
                        )
                        if next_post_question_safe_wait is not None:
                            customer_reply_window_deadline = _float_or_default(
                                pending_post_question_safe_wait.get("customer_reply_window_deadline"),
                                deadline,
                            )
                            deadline = max(deadline, customer_reply_window_deadline)
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": playback_confirmed_ts,
                                    "kind": "post_question_safe_wait_scheduled",
                                    **pending_post_question_safe_wait,
                                    "previous_deadline": grace_payload.get("previous_deadline") if grace_payload else None,
                                    "effective_deadline": deadline,
                                    "safe_wait_followup_params": (
                                        f"aufile,{pending_post_question_safe_wait['hold_audio_source_path']}"
                                    ),
                                },
                            )
                    if poll_command and time.time() >= next_poll_at:
                        poll_response = client.send_command(poll_command, "")
                        append_jsonl(events_log_path, {"ts": time.time(), "kind": "poll_response", **poll_response.raw})
                        if poll_command == "reginfo" and poll_response.raw.get("ok"):
                            state_payload["reginfo"] = parse_reginfo_payload(str(poll_response.raw.get("data") or ""))
                        state_payload["last_poll"] = {
                            "command": poll_command,
                            "ts": time.time(),
                            "ok": poll_response.raw.get("ok"),
                        }
                        write_json(state_path, state_payload)
                        next_poll_at = time.time() + poll_interval
                    if command and not initial_command_sent:
                        registration_ready = True
                        if command == "dial":
                            registration_ready = is_registration_ready(state_payload.get("reginfo"))
                        if registration_ready:
                            response = client.send_command(command, params)
                            append_jsonl(events_log_path, {"ts": time.time(), "kind": "command_response", **response.raw})
                            initial_command_sent = True
                            if not followup_command:
                                followup_sent = True
                    try:
                        batch_messages = []
                        listen_window_seconds = get_message_listen_window_seconds(
                            followup_sent=followup_sent,
                            followup_command=followup_command,
                        )
                        for message in client.collect_messages(listen_window_seconds):
                            event_ts = time.time()
                            event_payload = {"ts": event_ts, "kind": "message", **message.raw}
                            batch_messages.append(event_payload)
                            append_jsonl(events_log_path, event_payload)
                            record_ctrl_message_timing(session_dir, message_raw=message.raw, ts=event_ts)
                            if is_transport_terminal_event(message.raw):
                                event_type = str(message.raw.get("type") or "")
                                recent_terminal_event_types.append(event_type)
                                recent_terminal_event_types = recent_terminal_event_types[-5:]
                                append_jsonl(
                                    events_log_path,
                                    {
                                        "ts": event_ts,
                                        "kind": "transport_terminal_event",
                                        "event_type": event_type,
                                        "deadline": deadline,
                                        "followup_sent": followup_sent,
                                    },
                                )
                            if (
                                message.raw.get("event")
                                and str(message.raw.get("type") or "") == "CALL_ESTABLISHED"
                            ):
                                updated_metadata = update_session_accept_audio_window(
                                    session_dir,
                                    call_established_ts=float(event_payload["ts"]),
                                )
                                if updated_metadata is not None:
                                    append_jsonl(
                                        events_log_path,
                                        {
                                            "ts": time.time(),
                                            "kind": "session_metadata_update",
                                            "call_established_ts": updated_metadata.get("call_established_ts"),
                                            "accept_audio_after_ts": updated_metadata.get("accept_audio_after_ts"),
                                        },
                                    )
                            if (
                                message.raw.get("event")
                                and str(message.raw.get("type") or "") == "CALL_RTPESTAB"
                            ):
                                update_timeline_summary(
                                    session_dir,
                                    first_rtp_at=float(event_payload["ts"]),
                                )
                                append_timeline_event(
                                    session_dir,
                                    "first_rtp",
                                    first_rtp_at=float(event_payload["ts"]),
                                )
                            if (
                                not followup_sent
                                and followup_command
                                and message.raw.get("event")
                                and str(message.raw.get("type") or "") == str(followup_event_type or "")
                            ):
                                if followup_delay > 0:
                                    time.sleep(followup_delay)
                                followup_request_ts = time.time()
                                record_followup_command_requested(
                                    session_dir,
                                    followup_command=followup_command,
                                    followup_params=followup_params,
                                    ts=followup_request_ts,
                                )
                                followup_response = client.send_command(followup_command, followup_params)
                                followup_confirmed_ts = time.time()
                                record_followup_command_confirmed(
                                    session_dir,
                                    followup_command=followup_command,
                                    followup_params=followup_params,
                                    response_raw=followup_response.raw,
                                    ts=followup_confirmed_ts,
                                )
                                append_jsonl(
                                    events_log_path,
                                    {"ts": followup_confirmed_ts, "kind": "followup_command_response", **followup_response.raw},
                                )
                                followup_sent = True
                        if batch_messages:
                            state_payload["last_messages"] = batch_messages[-10:]
                            write_json(state_path, state_payload)
                    except Exception as exc:
                        error_ts = time.time()
                        process_returncode = process.poll()
                        append_jsonl(
                            events_log_path,
                            {
                                "ts": error_ts,
                                "kind": "collect_messages_error",
                                "error_type": exc.__class__.__name__,
                                "error": str(exc),
                                "process_returncode": process_returncode,
                                "recent_terminal_event_types": recent_terminal_event_types[-5:],
                            },
                        )
                        if process_returncode is not None:
                            append_jsonl(
                                events_log_path,
                                {
                                    "ts": error_ts,
                                    "kind": "process_exit_detected",
                                    "returncode": process_returncode,
                                    "during": "collect_messages",
                                    "recent_terminal_event_types": recent_terminal_event_types[-5:],
                                },
                            )
                            break
            try:
                process.wait(timeout=max(3.0, run_seconds + 3.0))
            except subprocess.TimeoutExpired:
                pass
        finally:
            if not has_runtime_audio_timing_value(session_dir, "call_closed_at"):
                closed_ts = time.time()
                record_runtime_audio_timing(
                    session_dir,
                    event_type="call_closed",
                    ts=closed_ts,
                    source="process_teardown",
                )
                _maybe_record_generated_reply_not_audible(session_dir, call_closed_ts=closed_ts, source="process_teardown")
            else:
                runtime_summary = _load_runtime_audio_summary(session_dir)
                closed_ts = _float_or_default(runtime_summary.get("call_closed_at") if isinstance(runtime_summary, dict) else None, 0.0)
                if closed_ts > 0.0:
                    _maybe_record_generated_reply_not_audible(session_dir, call_closed_ts=closed_ts, source="process_teardown")
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    process.kill()
    return SupervisorArtifacts(
        profile_dir=profile_dir,
        session_dir=session_dir,
        events_log_path=events_log_path,
        playback_log_path=playback_log_path,
        state_path=state_path,
        stdout_log_path=stdout_log_path,
        stderr_log_path=stderr_log_path,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a lightweight supervisor around baresip ctrl_tcp and playback spool.")
    parser.add_argument("--profile-dir", required=True, help="Path to generated baresip profile")
    parser.add_argument("--session-dir", required=True, help="Media bridge session directory")
    parser.add_argument("--ctrl-host", default="127.0.0.1", help="ctrl_tcp host")
    parser.add_argument("--ctrl-port", type=int, default=4444, help="ctrl_tcp port")
    parser.add_argument("--startup-timeout", type=float, default=5.0, help="Seconds to wait for ctrl_tcp")
    parser.add_argument("--run-seconds", type=float, default=5.0, help="How long to monitor after startup")
    parser.add_argument(
        "--big-call",
        action="store_true",
        help="Enable extended deadlines for long calls (run_seconds, post-question window, and pending processing grace).",
    )
    parser.add_argument("--command", default=None, help="Optional ctrl_tcp command to send after connect")
    parser.add_argument("--params", default="", help="Parameters for --command")
    parser.add_argument("--poll-command", default="reginfo", help="Command to poll during supervision")
    parser.add_argument("--poll-interval", type=float, default=0.25, help="Seconds between poll commands")
    parser.add_argument("--password", default=None, help="Optional SIP password; otherwise read env")
    parser.add_argument("--followup-command", default=None, help="Optional ctrl_tcp command to send after an event")
    parser.add_argument("--followup-params", default="", help="Parameters for --followup-command")
    parser.add_argument("--followup-event-type", default=None, help="Event type that triggers the follow-up command")
    parser.add_argument("--followup-delay", type=float, default=0.0, help="Optional delay before follow-up command")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    deadline_config = BIG_CALL_DEADLINE_CONFIG if args.big_call else None
    run_seconds = max(float(args.run_seconds), BIG_CALL_RUN_SECONDS) if args.big_call else float(args.run_seconds)
    artifacts = run_supervisor(
        profile_dir=Path(args.profile_dir).resolve(),
        session_dir=Path(args.session_dir).resolve(),
        ctrl_host=args.ctrl_host,
        ctrl_port=args.ctrl_port,
        startup_timeout=args.startup_timeout,
        run_seconds=run_seconds,
        deadline_config=deadline_config,
        auto_hold_after_playback=args.big_call,
        command=args.command,
        params=args.params,
        poll_command=args.poll_command,
        poll_interval=args.poll_interval,
        password=args.password,
        followup_command=args.followup_command,
        followup_params=args.followup_params,
        followup_event_type=args.followup_event_type,
        followup_delay=args.followup_delay,
    )
    print(
        json.dumps(
            {
                "profile_dir": str(artifacts.profile_dir),
                "session_dir": str(artifacts.session_dir),
                "events_log_path": str(artifacts.events_log_path),
                "playback_log_path": str(artifacts.playback_log_path),
                "state_path": str(artifacts.state_path),
                "stdout_log_path": str(artifacts.stdout_log_path),
                "stderr_log_path": str(artifacts.stderr_log_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
