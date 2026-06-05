from __future__ import annotations

import argparse
import datetime
import json
import re
import shutil
import sys
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.services.deepgram_service import DeepgramService
from scripts.binotel_baresip_ingest_observability import (
    append_segment_event,
    append_timeline_event,
    update_timeline_summary,
)
from app.text_normalizer import normalize_transcript_text, parse_spoken_digit_sequence, validate_transcript_text
from scripts.binotel_baresip_media_bridge import append_silence_tail, convert_mp3_to_wav, get_wav_duration_seconds
from scripts.binotel_runtime_audio_timing import record_runtime_audio_timing

SEGMENT_BUFFER_TTL_SECONDS = 12.0
SEGMENT_BUFFER_RETRY_SECONDS = 0.5
PROVISIONAL_LISTEN_EVENT_TYPES = {"CALL_REMOTE_SDP", "CALL_RTPESTAB"}
DEFAULT_PROVISIONAL_LISTEN_TIMEOUT_SECONDS = 2.5
DEFAULT_LATE_OPEN_RELEASE_MARGIN_SECONDS = 1.5
TURN_PLAYBACK_TAIL_SECONDS = 0.75
FAST_VOICE_TURN_PLAYBACK_TAIL_SECONDS = 0.35
PROCESSING_ACK_THRESHOLD_SECONDS = 1.35
PROCESSING_ACK_PLAYBACK_TAIL_SECONDS = 0.2
PROCESSING_ACK_NEAR_READY_GRACE_SECONDS = 0.25
PROCESSING_ACK_MIN_INTERVAL_SECONDS = 45.0
STAGE_FALLBACK_REPEAT_MIN_INTERVAL_SECONDS = 6.0
SHORT_FIRST_TURN_MIN_SECONDS = 1.8
REALTIME_SHORT_FIRST_TURN_MIN_SECONDS = 1.2
ORDER_CONFIRMATION_SHORT_FIRST_TURN_MIN_SECONDS = 1.4
FIRST_TURN_GROWING_DUMP_MIN_SNAPSHOT_INTERVAL_SECONDS = 0.6
FIRST_TURN_GROWING_DUMP_MIN_SNAPSHOT_DELTA_BYTES = 48_000
FIRST_TURN_GROWING_DUMP_SLICE_PRE_ROLL_SECONDS = 0.35
FIRST_TURN_GROWING_DUMP_SLICE_DURATION_SECONDS = 3.2
SHORT_FIRST_TURN_MAX_FILES = 4
DELIVERY_CAPTURE_DIGIT_BUFFER_TTL_SECONDS = 7.0
DELIVERY_CAPTURE_DIGIT_BUFFER_MAX_FILES = 6
RTP_CHUNK_MIN_SIZE_BYTES = 1024
CONFIRMATION_AMBIGUITY_HEAD_WINDOWS = (0.5, 0.55, 0.7, 1.0)
REALTIME_CONFIRMATION_AMBIGUITY_HEAD_WINDOWS = (0.5, 0.7)
FIRST_TURN_ACK_ONLY_VALIDATION_ERROR = "First-turn greeting/listening ack is unsafe for order confirmation."
FAST_LIVE_STAGE_STT_HINTS = {"delivery", "delivery_capture", "delivery_confirmation", "upsell"}
TRANSCRIPT_HELPER = DeepgramService(Settings(deepgram_api_key="worker-ambiguity-helper"))


def _dbg_report(hypothesis_id: str, *, location: str, msg: str, data: dict[str, Any] | None = None) -> None:
    try:
        import json as _json
        import os as _os
        import urllib.request as _ur

        if str(_os.getenv("TRAE_DEBUG_DISABLED") or "").strip() in {"1", "true", "yes", "on"}:
            return
        run_id = str(_os.getenv("TRAE_DEBUG_RUN_ID") or "pre").strip() or "pre"
        env_path = PROJECT_ROOT / ".dbg" / "s3-playback-window-delivery.env"
        server_url = "http://127.0.0.1:7777/event"
        session_id = "s3-playback-window-delivery"
        try:
            content = env_path.read_text(encoding="utf-8")
            for line in content.splitlines():
                if line.startswith("DEBUG_SERVER_URL="):
                    server_url = line.split("=", 1)[1].strip() or server_url
                elif line.startswith("DEBUG_SESSION_ID="):
                    session_id = line.split("=", 1)[1].strip() or session_id
        except Exception:
            pass
        payload = {
            "sessionId": session_id,
            "runId": run_id,
            "hypothesisId": str(hypothesis_id or "").strip() or "X",
            "location": str(location or "").strip(),
            "msg": str(msg or "").strip(),
            "data": data or {},
            "ts": int(time.time() * 1000),
        }
        _ur.urlopen(
            _ur.Request(server_url, data=_json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json"}),
            timeout=0.25,
        ).read()
    except Exception:
        return


def latency_instrumentation_enabled() -> bool:
    return Settings().runtime_latency_instrumentation


def _metadata_fast_voice_policy_enabled(metadata: dict[str, Any] | None) -> bool:
    if not isinstance(metadata, dict):
        return False
    bootstrap = metadata.get("bootstrap")
    bootstrap_metadata = bootstrap.get("metadata") if isinstance(bootstrap, dict) else None
    if not isinstance(bootstrap_metadata, dict):
        return False
    marker = str(bootstrap_metadata.get("fast_voice_policy") or "").strip().lower()
    runtime_channel = str(bootstrap_metadata.get("runtime_channel") or "").strip().lower()
    return marker in {"1", "true", "yes", "on"} and runtime_channel == "sip_live"


def resolve_turn_playback_tail_seconds(metadata: dict[str, Any] | None) -> float:
    if _metadata_fast_voice_policy_enabled(metadata):
        return FAST_VOICE_TURN_PLAYBACK_TAIL_SECONDS
    return TURN_PLAYBACK_TAIL_SECONDS


def resolve_processing_ack_threshold_seconds(metadata: dict[str, Any] | None) -> float:
    if not isinstance(metadata, dict):
        return PROCESSING_ACK_THRESHOLD_SECONDS
    bootstrap = metadata.get("bootstrap")
    bootstrap_metadata = bootstrap.get("metadata") if isinstance(bootstrap, dict) else None
    if not isinstance(bootstrap_metadata, dict):
        return PROCESSING_ACK_THRESHOLD_SECONDS
    runtime_channel = str(bootstrap_metadata.get("runtime_channel") or "").strip().lower()
    if runtime_channel != "sip_live":
        return 0.0
    raw_value = bootstrap_metadata.get("processing_ack_threshold_seconds")
    if raw_value is None:
        return PROCESSING_ACK_THRESHOLD_SECONDS
    try:
        threshold = float(raw_value)
    except (TypeError, ValueError):
        return PROCESSING_ACK_THRESHOLD_SECONDS
    if threshold <= 0:
        return 0.0
    return threshold


def select_processing_ack_text(language: str) -> str:
    lang = str(language or "").strip().lower()
    if lang == "ru":
        options = ("Секунду.", "Сейчас уточню.", "Секунду, проверю.")
    else:
        options = ("Одну мить.", "Зараз уточню.", "Секунду, перевірю.")
    return options[int(time.time() * 1000) % len(options)]


def resolve_processing_ack_language(language: str, bridge_session: dict[str, Any] | None) -> str:
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        candidate = language
    else:
        last_explicit_language = str(conversation_state.get("last_explicit_language") or "").strip()
        language_mode = str(conversation_state.get("language_mode") or "").strip()
        candidate = last_explicit_language or language_mode or language
    normalized = str(candidate or "").strip().lower()
    if normalized.startswith("ru"):
        return "ru"
    if normalized.startswith(("uk", "ua")):
        return "uk"
    fallback = str(language or "uk").strip().lower()
    return fallback or "uk"


@dataclass
class AudioWorkerArtifacts:
    session_id: str
    processed_file: str
    transcript: str
    assistant_reply: str
    assistant_mp3_path: Path
    assistant_wav_path: Path
    latest_assistant_wav_path: Path
    state_path: Path
    turns_log_path: Path


class BackendAudioWorkerClient:
    def __init__(self, api_client: httpx.Client) -> None:
        self.api_client = api_client

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ) -> dict[str, Any]:
        with audio_path.open("rb") as audio_file:
            form_data: dict[str, Any] = {"language": language}
            if stage_hint:
                form_data["stage_hint"] = stage_hint
            if skip_validation:
                form_data["skip_validation"] = "true"
            if best_effort:
                form_data["best_effort"] = "true"
            if provider:
                form_data["provider"] = provider
            response = self.api_client.post(
                "/api/audio/transcribe",
                data=form_data,
                files={"audio_file": (audio_path.name, audio_file, "audio/wav")},
            )
        response.raise_for_status()
        return response.json()

    def session_reply(self, *, session_id: str, user_message: str) -> dict[str, Any]:
        response = self.api_client.post(
            "/api/binotel/sip-bridge/session-reply",
            json={"session_id": session_id, "user_message": user_message},
        )
        response.raise_for_status()
        return response.json()

    def synthesize(self, *, text: str, language: str, voice_id: str | None, voice_profile: str | None = None) -> bytes:
        response = self.api_client.post(
            "/api/audio/speak",
            json={"text": text, "language": language, "voice_id": voice_id, "voice_profile": voice_profile},
        )
        response.raise_for_status()
        return response.content


def ensure_processing_ack_wav(
    *,
    base_url: str,
    media_dir: Path,
    language: str,
    voice_id: str | None,
    voice_profile: str | None,
) -> tuple[Path, str] | None:
    if not voice_id:
        return None
    ack_dir = media_dir / "processing-ack"
    ack_dir.mkdir(parents=True, exist_ok=True)
    safe_language = re.sub(r"[^a-z0-9_-]+", "-", str(language or "uk").strip().lower()) or "uk"
    safe_voice_id = re.sub(r"[^a-z0-9_-]+", "-", str(voice_id or "default").strip().lower()) or "default"
    safe_voice_profile = re.sub(r"[^a-z0-9_-]+", "-", str(voice_profile or "default").strip().lower()) or "default"
    wav_path = ack_dir / f"processing-ack-{safe_language}-{safe_voice_id}-{safe_voice_profile}.wav"
    if wav_path.exists():
        return wav_path, ""
    mp3_path = wav_path.with_suffix(".mp3")
    text = select_processing_ack_text(language)
    with httpx.Client(base_url=base_url, timeout=90.0) as api_client:
        client = BackendAudioWorkerClient(api_client)
        mp3_path.write_bytes(
            client.synthesize(
                text=text,
                language=language,
                voice_id=voice_id,
                voice_profile=voice_profile,
            )
        )
    convert_mp3_to_wav(mp3_path, wav_path)
    return wav_path, text


def _extract_http_error(exc: Exception) -> tuple[int | None, str]:
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        detail = response.text
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("detail"):
                detail = str(payload["detail"])
        except ValueError:
            pass
        return response.status_code, detail
    return None, str(exc)


def load_session_metadata(session_dir: Path) -> dict[str, Any]:
    metadata_path = session_dir / "session-bootstrap.json"
    return json.loads(metadata_path.read_text(encoding="utf-8"))


def load_worker_state(session_dir: Path) -> dict[str, Any]:
    state_path = session_dir / "worker-state.json"
    if not state_path.exists():
        return {"processed_files": [], "turn_index": 0, "segment_buffer": {}, "observed_segments": []}
    return json.loads(state_path.read_text(encoding="utf-8"))


def _load_call_closed_at(session_dir: Path) -> float | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    if not runtime_path.exists():
        return None
    try:
        payload = json.loads(runtime_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    raw_ts = payload.get("call_closed_at")
    if raw_ts is not None:
        try:
            value = float(raw_ts)
        except (TypeError, ValueError):
            value = None
        if value is not None and value > 0:
            return value
    turns = payload.get("turns")
    if not isinstance(turns, dict):
        return None
    values: list[float] = []
    for row in turns.values():
        if not isinstance(row, dict):
            continue
        raw = row.get("call_closed_at")
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            values.append(value)
    return max(values) if values else None


def _is_call_closed(session_dir: Path, *, now: float | None = None, grace_seconds: float = 0.0) -> bool:
    call_closed_at = _load_call_closed_at(session_dir)
    if call_closed_at is None:
        return False
    current_ts = time.time() if now is None else float(now)
    return current_ts >= float(call_closed_at) + max(0.0, float(grace_seconds))


def _load_pending_snapshot_guard(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    guard = state.get("pending_snapshot_guard")
    return guard if isinstance(guard, dict) else {}


def _snapshot_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    mtime_ns = getattr(stat, "st_mtime_ns", None)
    if isinstance(mtime_ns, int):
        mtime_ms = int(mtime_ns // 1_000_000)
    else:
        mtime_ms = int(float(stat.st_mtime) * 1000)
    return int(stat.st_size), mtime_ms


def _should_attempt_pending_snapshot(
    state: dict[str, Any],
    *,
    token: str,
    signature: tuple[int, int],
    accept_allowed: bool,
) -> bool:
    guard = _load_pending_snapshot_guard(state)
    entry = guard.get(token)
    if not isinstance(entry, dict):
        return True
    try:
        previous_size = int(entry.get("size"))
        previous_mtime_ms = int(entry.get("mtime_ms"))
        previous_accept_allowed = entry.get("accept_allowed")
    except (TypeError, ValueError):
        return True
    except Exception:
        return True
    size, mtime_ms = signature
    if size != previous_size or mtime_ms != previous_mtime_ms:
        return True
    if isinstance(previous_accept_allowed, bool) and previous_accept_allowed != accept_allowed:
        return True
    return False


def _record_pending_snapshot_attempt(
    state: dict[str, Any], *, token: str, signature: tuple[int, int], accept_allowed: bool
) -> None:
    guard = _load_pending_snapshot_guard(state)
    size, mtime_ms = signature
    previous = guard.get(token) if isinstance(guard.get(token), dict) else {}
    guard[token] = {
        "size": size,
        "mtime_ms": mtime_ms,
        "accept_allowed": accept_allowed,
        "ts": time.time(),
        "block_until_ts": None,
        "outcome": previous.get("outcome") or "attempted",
    }
    state["pending_snapshot_guard"] = guard


def _update_pending_snapshot_guard_outcome(
    state: dict[str, Any],
    *,
    token: str,
    signature: tuple[int, int],
    accept_allowed: bool,
    outcome: str,
    block_until_ts: float | None,
) -> None:
    guard = _load_pending_snapshot_guard(state)
    size, mtime_ms = signature
    guard[token] = {
        "size": size,
        "mtime_ms": mtime_ms,
        "accept_allowed": accept_allowed,
        "ts": time.time(),
        "block_until_ts": block_until_ts,
        "outcome": outcome,
    }
    state["pending_snapshot_guard"] = guard


def _latest_segment_status(session_dir: Path, *, token: str) -> tuple[str | None, float | None]:
    journal_path = session_dir / "segment-journal.jsonl"
    last_status: str | None = None
    last_ts: float | None = None
    for event in _read_jsonl_rows(journal_path):
        if str(event.get("token") or "") != token:
            continue
        last_status = str(event.get("status") or "") or None
        try:
            last_ts = float(event.get("ts")) if event.get("ts") is not None else last_ts
        except (TypeError, ValueError):
            pass
    return last_status, last_ts



def should_accept_incoming_audio(metadata: dict[str, Any]) -> bool:
    if metadata.get("await_call_established_for_audio") and metadata.get("accept_audio_after_ts") is None:
        return False
    accept_audio_after_ts = metadata.get("accept_audio_after_ts")
    if accept_audio_after_ts is None:
        return True
    try:
        return time.time() >= float(accept_audio_after_ts)
    except (TypeError, ValueError):
        return True


def get_assistant_playback_until_ts(state: dict[str, Any]) -> float | None:
    value = state.get("assistant_playback_until_ts")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def get_accept_audio_after_ts(metadata: dict[str, Any]) -> float | None:
    value = metadata.get("accept_audio_after_ts")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _write_session_metadata(session_dir: Path, metadata: dict[str, Any]) -> None:
    metadata_path = session_dir / "session-bootstrap.json"
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_jsonl_rows(path: Path) -> list[dict[str, Any]]:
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


def maybe_open_provisional_accept_window(
    *,
    session_dir: Path,
    metadata: dict[str, Any],
    audio_dump: Path,
) -> float | None:
    if not metadata.get("await_call_established_for_audio"):
        return None
    if _metadata_fast_voice_policy_enabled(metadata):
        return None
    if get_accept_audio_after_ts(metadata) is not None:
        return None
    if metadata.get("call_established_ts") is not None:
        return None

    ctrl_events_path = session_dir / "transport-supervisor" / "ctrl-events.jsonl"
    media_ready_events = [
        event
        for event in _read_jsonl_rows(ctrl_events_path)
        if event.get("event") and str(event.get("type") or "") in PROVISIONAL_LISTEN_EVENT_TYPES
    ]
    if not media_ready_events:
        return None
    if any(event.get("event") and str(event.get("type") or "") == "CALL_ESTABLISHED" for event in _read_jsonl_rows(ctrl_events_path)):
        return None

    media_ready_event = min(
        media_ready_events,
        key=lambda event: float(event.get("ts") or 0.0),
    )
    try:
        media_ready_ts = float(media_ready_event.get("ts"))
    except (TypeError, ValueError):
        return None
    try:
        bounded_timeout_seconds = float(
            metadata.get("provisional_listen_timeout_seconds") or DEFAULT_PROVISIONAL_LISTEN_TIMEOUT_SECONDS
        )
    except (TypeError, ValueError):
        bounded_timeout_seconds = DEFAULT_PROVISIONAL_LISTEN_TIMEOUT_SECONDS
    if time.time() < media_ready_ts + bounded_timeout_seconds:
        return None

    audio_mtime = audio_dump.stat().st_mtime
    provisional_accept_audio_after_ts = min(audio_mtime, media_ready_ts + bounded_timeout_seconds)
    metadata["accept_audio_after_ts"] = provisional_accept_audio_after_ts
    metadata["provisional_accept_audio_after_ts"] = provisional_accept_audio_after_ts
    metadata["provisional_accept_source_event"] = str(media_ready_event.get("type") or "")
    metadata["provisional_accept_triggered_at"] = time.time()
    _write_session_metadata(session_dir, metadata)
    update_timeline_summary(
        session_dir,
        overwrite=True,
        accept_audio_after_ts=provisional_accept_audio_after_ts,
        provisional_accept_audio_after_ts=provisional_accept_audio_after_ts,
    )
    append_timeline_event(
        session_dir,
        "provisional_accept_window_opened",
        accept_audio_after_ts=provisional_accept_audio_after_ts,
        provisional_source_event=str(media_ready_event.get("type") or ""),
        media_ready_ts=media_ready_ts,
        bounded_timeout_seconds=bounded_timeout_seconds,
        first_audio_mtime=audio_mtime,
    )
    return provisional_accept_audio_after_ts


def get_segment_buffer(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    buffer_payload = state.get("segment_buffer")
    return buffer_payload if isinstance(buffer_payload, dict) else {}


def get_observed_segments(state: dict[str, Any]) -> set[str]:
    observed = state.get("observed_segments") or []
    return {str(token) for token in observed}


def mark_segment_seen(
    *,
    session_dir: Path,
    state: dict[str, Any],
    token: str,
    audio_dump: Path,
) -> None:
    observed = get_observed_segments(state)
    is_first_segment = len(observed) == 0
    if token in observed:
        return
    observed.add(token)
    state["observed_segments"] = sorted(observed)
    audio_mtime = audio_dump.stat().st_mtime
    append_segment_event(
        session_dir,
        token=token,
        audio_dump=audio_dump.name,
        status="seen",
        audio_mtime=audio_mtime,
    )
    append_timeline_event(
        session_dir,
        "segment_seen",
        token=token,
        audio_dump=audio_dump.name,
        audio_mtime=audio_mtime,
    )
    if is_first_segment:
        update_timeline_summary(session_dir, first_dump_ready_at=time.time())
        append_timeline_event(
            session_dir,
            "first_dump_ready",
            token=token,
            audio_dump=audio_dump.name,
            audio_mtime=audio_mtime,
        )
    if latency_instrumentation_enabled():
        pending_turn_index = int(state.get("turn_index") or 0) + 1
        record_runtime_audio_timing(
            session_dir,
            event_type="audio_seen",
            ts=audio_mtime,
            turn_index=pending_turn_index,
            audio_dump=audio_dump.name,
            token=token,
        )


def buffer_segment_for_retry(
    *,
    session_dir: Path,
    state: dict[str, Any],
    token: str,
    audio_dump: Path,
    reason: str,
    retry_after_ts: float | None,
    ttl_seconds: float = SEGMENT_BUFFER_TTL_SECONDS,
) -> None:
    now = time.time()
    retry_after = retry_after_ts if retry_after_ts is not None else now + SEGMENT_BUFFER_RETRY_SECONDS
    expires_at = max(now + ttl_seconds, retry_after + ttl_seconds)
    segment_buffer = get_segment_buffer(state)
    current = dict(segment_buffer.get(token) or {})
    current.update(
        {
            "token": token,
            "audio_dump": audio_dump.name,
            "audio_mtime": audio_dump.stat().st_mtime,
            "status": "buffered",
            "buffer_reason": reason,
            "first_seen_at": current.get("first_seen_at") or now,
            "last_seen_at": now,
            "retry_after_ts": retry_after,
            "expires_at": max(float(current.get("expires_at") or 0.0), expires_at),
        }
    )
    segment_buffer[token] = current
    state["segment_buffer"] = segment_buffer
    append_segment_event(
        session_dir,
        token=token,
        audio_dump=audio_dump.name,
        status="buffered",
        reason=reason,
        audio_mtime=current["audio_mtime"],
        retry_after_ts=retry_after,
        expires_at=current["expires_at"],
    )
    append_timeline_event(
        session_dir,
        "segment_buffered",
        token=token,
        audio_dump=audio_dump.name,
        reason=reason,
        retry_after_ts=retry_after,
        expires_at=current["expires_at"],
    )


def release_segment_from_buffer(state: dict[str, Any], token: str) -> None:
    segment_buffer = get_segment_buffer(state)
    if token in segment_buffer:
        segment_buffer.pop(token, None)
        state["segment_buffer"] = segment_buffer


def release_segment_tokens(state: dict[str, Any], tokens: set[str] | list[str]) -> None:
    for token in tokens:
        release_segment_from_buffer(state, str(token))


def _collect_stale_playback_buffer_tokens(
    state: dict[str, Any],
    *,
    accepted_audio_mtime: float,
    playback_until_ts: float | None,
    keep_tokens: set[str],
    retry_after_tolerance_seconds: float = 0.25,
) -> list[str]:
    stale: list[str] = []
    for token, payload in get_segment_buffer(state).items():
        if token in keep_tokens:
            continue
        if str((payload or {}).get("buffer_reason") or "") != "assistant_playback_window":
            continue
        if playback_until_ts is not None:
            try:
                retry_after_ts = float((payload or {}).get("retry_after_ts"))
            except (TypeError, ValueError):
                continue
            if abs(retry_after_ts - float(playback_until_ts)) > float(retry_after_tolerance_seconds):
                continue
        try:
            audio_mtime = float((payload or {}).get("audio_mtime") or 0.0)
        except (TypeError, ValueError):
            audio_mtime = 0.0
        if audio_mtime <= float(accepted_audio_mtime):
            stale.append(str(token))
    return stale


def _is_upsell_close_action(suggested_action: str) -> bool:
    normalized = str(suggested_action or "").strip().lower()
    return normalized in {"close_without_upsell", "close_with_upsell"}


def _looks_like_delivery_correction_or_address(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    if len(cleaned) < 6:
        return False
    if re.search(r"\d{2,}", cleaned):
        return True
    markers = (
        "область",
        "район",
        "смт",
        "вулиц",
        "улиц",
        "буд",
        "дом",
        "квар",
        "під'їзд",
        "підїзд",
        "поверх",
        "укрпошт",
        "нова пошта",
        "відділен",
        "отделен",
        "поштомат",
        "постомат",
    )
    return any(marker in cleaned for marker in markers)


def _looks_like_delivery_method_surface(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    candidates = {raw.lower()}
    try:
        candidates.add(normalize_transcript_text(raw, "uk").lower())
    except Exception:
        pass
    try:
        candidates.add(normalize_transcript_text(raw, "ru").lower())
    except Exception:
        pass
    cleaned = " ".join(sorted(candidates))
    if not cleaned:
        return False
    if re.search(r"\b(?:nova|nava)\s+posht\w*\b", cleaned):
        return True
    if re.search(r"\bнов\w*\s+(?:пошт|почт)\w*\b", cleaned):
        return True
    return bool(re.search(r"\b(?:укр|укрп)\w*(?:пошт|почт)\w*\b", cleaned))


def _looks_like_order_confirmation_carry_over_tail(
    transcript: str,
    *,
    bridge_session: dict[str, Any] | None,
    stage_hint: str | None,
) -> tuple[bool, dict[str, Any]]:
    normalized_stage = str(stage_hint or "").strip().lower()
    if normalized_stage not in {"delivery", "delivery_capture"}:
        return False, {}
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        return False, {}
    if str(conversation_state.get("stage") or "").strip().lower() != "delivery":
        return False, {}
    if not bool(conversation_state.get("order_confirmed")):
        return False, {}
    if bool(conversation_state.get("delivery_confirmed")):
        return False, {}
    if any(
        str(conversation_state.get(key) or "").strip()
        for key in ("delivery_method", "delivery_city", "delivery_branch", "delivery_address")
    ):
        return False, {}
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False, {}
    delivery_markers = (
        "достав",
        "нова",
        "новая",
        "укрпошт",
        "укрпочт",
        "пошт",
        "почт",
        "відділен",
        "отделен",
        "поштомат",
        "постомат",
        "адрес",
        "вулиц",
        "улиц",
        "будин",
        "дом",
        "індекс",
        "индекс",
    )
    if any(marker in cleaned for marker in delivery_markers):
        return False, {}
    if re.search(r"\b\d{2,}\b", cleaned):
        return False, {}
    tail_markers = (
        "можу",
        "могу",
        "слухаю",
        "слушаю",
        "говорити",
        "говорить",
        "замовлен",
        "заказ",
        "актуал",
    )
    if not any(marker in cleaned for marker in tail_markers):
        return False, {}
    if not (("замовлен" in cleaned or "заказ" in cleaned) and ("актуал" in cleaned)):
        return False, {}
    transcript_items = conversation_state.get("transcript") or []
    last_assistant = ""
    try:
        for item in reversed(transcript_items):
            if str(item).startswith("assistant:"):
                last_assistant = str(item).split("assistant:", maxsplit=1)[1].strip().lower()
                break
    except Exception:
        last_assistant = ""
    if not last_assistant:
        return False, {}
    if not ("достав" in last_assistant and "пошт" in last_assistant):
        return False, {}
    return True, {"stage_hint": normalized_stage, "last_assistant": last_assistant, "cleaned": cleaned}


def _split_action_slot_intent(suggested_action: str) -> tuple[str, str]:
    normalized = str(suggested_action or "").strip()
    if ":" not in normalized:
        return normalized, ""
    head, tail = normalized.split(":", 1)
    return head.strip(), tail.strip()


def _build_slot_intent_signature(stage_hint: str | None, suggested_action: str) -> str:
    stage = str(stage_hint or "").strip().lower()
    intent, entity = _split_action_slot_intent(suggested_action)
    normalized_intent = str(intent or "").strip().lower()
    normalized_entity = str(entity or "").strip()
    if normalized_intent.startswith("confirm_delivery_") or normalized_intent in {
        "review_delivery_details",
        "ask_delivery",
        "set_delivery_city",
        "set_delivery_method",
        "set_pickup_machine_number",
        "set_branch_number",
    }:
        stage = "delivery"
    if normalized_intent in {"close_without_upsell", "close_with_upsell"}:
        stage = "upsell_close"
    return f"{stage}:{normalized_intent}:{normalized_entity}"


def _should_suppress_duplicate_step_replay(
    state: dict[str, Any],
    *,
    stage_hint: str | None,
    suggested_action: str,
    transcript: str,
    current_buffer_payload: dict[str, Any] | None,
) -> tuple[bool, dict[str, Any]]:
    normalized_stage_hint = str(stage_hint or "").strip().lower()
    if normalized_stage_hint not in FAST_LIVE_STAGE_STT_HINTS:
        return False, {}
    if not isinstance(current_buffer_payload, dict):
        return False, {}
    buffer_reason = str(current_buffer_payload.get("buffer_reason") or "")
    if buffer_reason != "assistant_playback_window":
        return False, {}
    signature = _build_slot_intent_signature(stage_hint, suggested_action)
    last_signature = str(state.get("last_slot_intent_signature") or "")
    if not last_signature:
        return False, {}
    if signature != last_signature:
        return False, {}
    if normalized_stage_hint.startswith("delivery") and _looks_like_delivery_correction_or_address(transcript):
        return False, {}
    if normalized_stage_hint.startswith("delivery") and _looks_like_delivery_method_surface(transcript):
        return False, {}
    return True, {
        "reason": "duplicate_slot_intent_replay",
        "stage_hint": normalized_stage_hint,
        "signature": signature,
        "buffer_reason": buffer_reason,
        "previous_turn_index": state.get("last_slot_intent_turn_index"),
        "previous_audio_dump": state.get("last_slot_intent_audio_dump"),
    }


def _should_suppress_stale_playback_buffer_for_stage(stage_hint: str, suggested_action: str) -> bool:
    normalized_stage_hint = str(stage_hint or "").strip().lower()
    intent, _ = _split_action_slot_intent(suggested_action)
    normalized_intent = str(intent or "").strip().lower()
    if normalized_stage_hint in {"delivery", "delivery_capture", "delivery_confirmation"}:
        if normalized_intent in {"ask_delivery", "repeat_last_question_short", "unclear_keep_stage"}:
            return False
    return True


def suppress_stale_playback_buffer_after_upsell_close(
    session_dir: Path,
    *,
    state: dict[str, Any],
    processed_files: set[str],
) -> set[str]:
    anchor_raw = state.get("upsell_closed_anchor_mtime")
    try:
        anchor_mtime = float(anchor_raw) if anchor_raw is not None else None
    except (TypeError, ValueError):
        anchor_mtime = None
    if anchor_mtime is None:
        return processed_files
    stale_tokens = set(
        _collect_stale_playback_buffer_tokens(
            state,
            accepted_audio_mtime=anchor_mtime,
            playback_until_ts=None,
            keep_tokens=set(),
        )
    )
    if not stale_tokens:
        return processed_files
    anchor_token = str(state.get("upsell_closed_anchor_token") or "").strip() or "upsell_closed_guard"
    anchor_audio_dump = str(state.get("upsell_closed_anchor_audio_dump") or "").strip() or anchor_token
    for stale_token in sorted(stale_tokens):
        payload = (get_segment_buffer(state).get(stale_token) or {})
        append_segment_event(
            session_dir,
            token=stale_token,
            audio_dump=str(payload.get("audio_dump") or stale_token),
            status="suppressed_stale",
            reason="stale_buffer_after_upsell_close",
            audio_mtime=payload.get("audio_mtime"),
            accepted_by_policy=False,
            anchor_token=anchor_token,
            anchor_audio_dump=anchor_audio_dump,
        )
    append_timeline_event(
        session_dir,
        "upsell_stale_buffer_suppressed",
        anchor_token=anchor_token,
        anchor_audio_dump=anchor_audio_dump,
        suppressed_tokens=sorted(stale_tokens),
    )
    release_segment_tokens(state, stale_tokens)
    return set(processed_files) | stale_tokens


def expire_buffered_segments(
    *,
    session_dir: Path,
    state: dict[str, Any],
    metadata: dict[str, Any],
    processed_files: set[str],
) -> set[str]:
    now = time.time()
    segment_buffer = get_segment_buffer(state)
    if not segment_buffer:
        return processed_files
    updated_processed = set(processed_files)
    for token, payload in list(segment_buffer.items()):
        reason = str(payload.get("buffer_reason") or "buffer_expired")
        try:
            expires_at = float(payload.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires_at = 0.0
        if expires_at and now < expires_at:
            if not should_expire_assistant_playback_buffer(state, token, now=now):
                continue
        if reason == "before_accept_window" and should_release_before_accept_window_buffer(
            state, metadata, token, now=now
        ):
            continue
        if reason == "assistant_playback_window" and should_release_assistant_playback_buffer(
            state, token, now=now
        ):
            continue
        audio_dump = str(payload.get("audio_dump") or token)
        append_segment_event(
            session_dir,
            token=token,
            audio_dump=audio_dump,
            status="expired",
            reason=reason,
            audio_mtime=payload.get("audio_mtime"),
        )
        append_timeline_event(
            session_dir,
            "segment_expired",
            token=token,
            audio_dump=audio_dump,
            reason=reason,
        )
        updated_processed.add(token)
        segment_buffer.pop(token, None)
    state["segment_buffer"] = segment_buffer
    return updated_processed


def get_buffered_segment_retry_after(state: dict[str, Any], token: str) -> float | None:
    payload = get_segment_buffer(state).get(token)
    if not isinstance(payload, dict):
        return None
    try:
        value = payload.get("retry_after_ts")
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def get_buffered_segment_expires_at(state: dict[str, Any], token: str) -> float | None:
    payload = get_segment_buffer(state).get(token)
    if not isinstance(payload, dict):
        return None
    try:
        value = payload.get("expires_at")
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def should_release_before_accept_window_buffer(
    state: dict[str, Any],
    metadata: dict[str, Any],
    token: str,
    *,
    now: float | None = None,
) -> bool:
    payload = get_segment_buffer(state).get(token)
    if not isinstance(payload, dict):
        return False
    if str(payload.get("buffer_reason") or "") != "before_accept_window":
        return False
    current_ts = time.time() if now is None else now
    expires_at = get_buffered_segment_expires_at(state, token)
    accept_audio_after_raw = metadata.get("accept_audio_after_ts")
    try:
        accept_audio_after_ts = float(accept_audio_after_raw) if accept_audio_after_raw is not None else None
    except (TypeError, ValueError):
        accept_audio_after_ts = None
    try:
        retry_after_ts = float(payload.get("retry_after_ts"))
    except (TypeError, ValueError):
        retry_after_ts = None
    if accept_audio_after_ts is not None:
        try:
            call_established_ts = float(metadata.get("call_established_ts"))
            audio_mtime = float(payload.get("audio_mtime"))
            late_open_release_margin_seconds = float(
                metadata.get("late_open_release_margin_seconds") or DEFAULT_LATE_OPEN_RELEASE_MARGIN_SECONDS
            )
        except (TypeError, ValueError):
            call_established_ts = None
            audio_mtime = None
            late_open_release_margin_seconds = DEFAULT_LATE_OPEN_RELEASE_MARGIN_SECONDS
        if (
            call_established_ts is not None
            and audio_mtime is not None
            and accept_audio_after_ts > call_established_ts
            and current_ts >= call_established_ts
            and audio_mtime >= call_established_ts - late_open_release_margin_seconds
        ):
            return True
        if current_ts < accept_audio_after_ts:
            return False
        effective_retry_after = accept_audio_after_ts if retry_after_ts is None else max(retry_after_ts, accept_audio_after_ts)
        return current_ts >= effective_retry_after
    if expires_at is not None and current_ts >= expires_at:
        return True
    try:
        call_established_ts = float(metadata.get("call_established_ts"))
        audio_mtime = float(payload.get("audio_mtime"))
        late_open_release_margin_seconds = float(
            metadata.get("late_open_release_margin_seconds") or DEFAULT_LATE_OPEN_RELEASE_MARGIN_SECONDS
        )
    except (TypeError, ValueError):
        return False
    if current_ts < call_established_ts:
        return False
    # Release segments that started just before answer once the call is actually established.
    return audio_mtime >= call_established_ts - late_open_release_margin_seconds


def should_release_assistant_playback_buffer(
    state: dict[str, Any],
    token: str,
    *,
    now: float | None = None,
) -> bool:
    payload = get_segment_buffer(state).get(token)
    if not isinstance(payload, dict):
        return False
    if str(payload.get("buffer_reason") or "") != "assistant_playback_window":
        return False
    current_ts = time.time() if now is None else now
    expires_at = get_buffered_segment_expires_at(state, token)
    if expires_at is not None and current_ts >= expires_at:
        return False
    retry_after_ts = get_buffered_segment_retry_after(state, token)
    if retry_after_ts is None:
        return False
    return current_ts >= retry_after_ts


def should_expire_assistant_playback_buffer(
    state: dict[str, Any],
    token: str,
    *,
    now: float | None = None,
) -> bool:
    payload = get_segment_buffer(state).get(token)
    if not isinstance(payload, dict):
        return False
    if str(payload.get("buffer_reason") or "") != "assistant_playback_window":
        return False
    try:
        retry_after_ts = float(payload.get("retry_after_ts"))
    except (TypeError, ValueError):
        return False
    current_ts = time.time() if now is None else now
    return current_ts >= retry_after_ts


def is_within_first_turn_grace_window(
    state: dict[str, Any],
    metadata: dict[str, Any],
    audio_dump: Path,
    *,
    guard_seconds: float = 4.0,
) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    accept_audio_after_ts = metadata.get("accept_audio_after_ts")
    try:
        return accept_audio_after_ts is not None and audio_dump.stat().st_mtime <= float(accept_audio_after_ts) + guard_seconds
    except (TypeError, ValueError, OSError):
        return False


def should_use_first_turn_grace(detail: str) -> bool:
    lowered = (detail or "").lower()
    return (
        "speech was not recognized" in lowered
        or "recognition confidence is too low" in lowered
        or FIRST_TURN_ACK_ONLY_VALIDATION_ERROR.lower() in lowered
    )


def should_ignore_released_before_accept_first_turn_failure(
    *,
    state: dict[str, Any],
    current_buffer_payload: dict[str, Any] | None,
    stage_hint: str | None,
    detail: str,
) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    if not isinstance(current_buffer_payload, dict):
        return False
    if str(current_buffer_payload.get("buffer_reason") or "") != "before_accept_window":
        return False
    normalized_stage = str(stage_hint or "").strip().lower()
    if normalized_stage and normalized_stage not in {"order_confirmation", "greeting"}:
        return False
    lowered = str(detail or "").strip().lower()
    return (
        "noise or backchannel speech" in lowered
        or "contains no meaningful tokens" in lowered
        or FIRST_TURN_ACK_ONLY_VALIDATION_ERROR.lower() in lowered
    )


def should_rebuffer_released_before_accept_first_turn_failure(
    *,
    state: dict[str, Any],
    current_buffer_payload: dict[str, Any] | None,
    stage_hint: str | None,
    detail: str,
) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    if not isinstance(current_buffer_payload, dict):
        return False
    if str(current_buffer_payload.get("buffer_reason") or "") != "before_accept_window":
        return False
    normalized_stage = str(stage_hint or "").strip().lower()
    if normalized_stage and normalized_stage not in {"order_confirmation", "greeting"}:
        return False
    return should_use_first_turn_grace(detail)


def is_post_answer_candidate(candidate: Path, metadata: dict[str, Any]) -> bool:
    try:
        call_established_ts = float(metadata.get("call_established_ts"))
    except (TypeError, ValueError):
        return False
    try:
        late_open_release_margin_seconds = float(
            metadata.get("late_open_release_margin_seconds") or DEFAULT_LATE_OPEN_RELEASE_MARGIN_SECONDS
        )
    except (TypeError, ValueError):
        late_open_release_margin_seconds = DEFAULT_LATE_OPEN_RELEASE_MARGIN_SECONDS
    try:
        return candidate.stat().st_mtime >= call_established_ts - late_open_release_margin_seconds
    except OSError:
        return False


def is_within_late_open_accept_margin(audio_dump: Path, metadata: dict[str, Any]) -> bool:
    return is_post_answer_candidate(audio_dump, metadata)


def should_buffer_first_turn_audio(state: dict[str, Any], bridge_session: dict[str, Any] | None) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        return True
    if bool(conversation_state.get("order_confirmed")):
        return False
    stage = str(conversation_state.get("stage") or "").strip().lower()
    return not stage or stage == "order_confirmation"


def _get_total_wav_duration_seconds(paths: list[Path]) -> float | None:
    total = 0.0
    for path in paths:
        try:
            total += max(get_wav_duration_seconds(path), 0.0)
        except Exception:
            return None
    return total


def should_buffer_short_first_turn_audio(
    *,
    state: dict[str, Any],
    buffered_paths: list[Path],
    stage_hint: str | None,
    allow_retry_buffering: bool,
    primary_stt_provider: str | None = None,
) -> tuple[bool, float | None]:
    if not allow_retry_buffering:
        return False, None
    if int(state.get("turn_index") or 0) != 0:
        return False, None
    if not buffered_paths:
        return False, None
    total_buffered_seconds = _get_total_wav_duration_seconds(buffered_paths)
    if total_buffered_seconds is None:
        return False, None
    if len(buffered_paths) >= SHORT_FIRST_TURN_MAX_FILES:
        return False, total_buffered_seconds
    min_seconds = resolve_short_first_turn_min_seconds(primary_stt_provider, stage_hint=stage_hint)
    return total_buffered_seconds < float(min_seconds), total_buffered_seconds


def resolve_short_first_turn_min_seconds(provider: str | None, *, stage_hint: str | None = None) -> float:
    short_turn_min_seconds = (
        REALTIME_SHORT_FIRST_TURN_MIN_SECONDS
        if normalize_stt_provider(provider) == "elevenlabs_realtime"
        else SHORT_FIRST_TURN_MIN_SECONDS
    )
    if str(stage_hint or "").strip().lower() == "order_confirmation":
        return min(short_turn_min_seconds, ORDER_CONFIRMATION_SHORT_FIRST_TURN_MIN_SECONDS)
    return short_turn_min_seconds


def resolve_confirmation_ambiguity_head_windows(provider: str | None) -> tuple[float, ...]:
    return (
        REALTIME_CONFIRMATION_AMBIGUITY_HEAD_WINDOWS
        if normalize_stt_provider(provider) == "elevenlabs_realtime"
        else CONFIRMATION_AMBIGUITY_HEAD_WINDOWS
    )


def resolve_first_turn_stt_provider(
    *,
    bootstrap: dict[str, Any] | None,
    state: dict[str, Any],
    bridge_session: dict[str, Any] | None,
    stage_hint: str | None,
) -> str | None:
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return None
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if isinstance(conversation_state, dict) and bool(conversation_state.get("order_confirmed")):
        return None
    speech_config = bootstrap.get("speech_config") if isinstance(bootstrap, dict) else None
    if not isinstance(speech_config, dict):
        return None
    provider = str(speech_config.get("stt_first_turn_provider") or "").strip().lower()
    return provider or None


def _bootstrap_fast_voice_policy_enabled(bootstrap: dict[str, Any] | None) -> bool:
    if not isinstance(bootstrap, dict):
        return False
    metadata = bootstrap.get("metadata")
    if not isinstance(metadata, dict):
        return False
    marker = str(metadata.get("fast_voice_policy") or "").strip().lower()
    runtime_channel = str(metadata.get("runtime_channel") or "").strip().lower()
    return marker in {"1", "true", "yes", "on"} and runtime_channel == "sip_live"


def resolve_fast_live_stage_stt_provider(
    *,
    bootstrap: dict[str, Any] | None,
    stage_hint: str | None,
) -> str | None:
    if not _bootstrap_fast_voice_policy_enabled(bootstrap):
        return None
    normalized_stage = str(stage_hint or "").strip().lower()
    if normalized_stage not in FAST_LIVE_STAGE_STT_HINTS:
        return None
    speech_config = bootstrap.get("speech_config") if isinstance(bootstrap, dict) else None
    if not isinstance(speech_config, dict):
        return None
    provider = str(speech_config.get("stt_first_turn_provider") or "").strip().lower()
    return provider or None


def resolve_primary_stt_provider(
    *,
    bootstrap: dict[str, Any] | None,
    state: dict[str, Any],
    bridge_session: dict[str, Any] | None,
    stage_hint: str | None,
    default_provider: str,
) -> str:
    routed_provider = resolve_first_turn_stt_provider(
        bootstrap=bootstrap,
        state=state,
        bridge_session=bridge_session,
        stage_hint=stage_hint,
    )
    if routed_provider:
        return routed_provider
    fast_live_stage_provider = resolve_fast_live_stage_stt_provider(
        bootstrap=bootstrap,
        stage_hint=stage_hint,
    )
    return fast_live_stage_provider or default_provider


def resolve_stt_fallback_provider(*, requested_provider: str, default_provider: str) -> str | None:
    normalized_requested = str(requested_provider or "").strip().lower()
    normalized_default = str(default_provider or "").strip().lower() or "deepgram"
    if normalized_requested == "elevenlabs_realtime" and normalized_default != normalized_requested:
        return normalized_default
    return None


def normalize_stt_provider(provider: str | None) -> str:
    normalized = str(provider or "").strip().lower()
    return normalized or "deepgram"


def build_transcribe_provider_override(provider: str | None) -> str | None:
    normalized = normalize_stt_provider(provider)
    return None if normalized == "deepgram" else normalized


def resolve_first_turn_failure_rescue_provider(
    *,
    primary_provider: str | None,
    fallback_provider: str | None,
) -> str | None:
    normalized_primary = normalize_stt_provider(primary_provider)
    if normalized_primary == "elevenlabs_realtime":
        return build_transcribe_provider_override(normalized_primary)
    return build_transcribe_provider_override(fallback_provider or primary_provider)


def is_unsafe_first_turn_greeting_or_listening_ack(
    *,
    transcript: str,
    stage_hint: str | None,
    provider: str | None,
    state: dict[str, Any],
) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return False
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", (transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    greeting_markers = (
        "добрий день",
        "доброго дня",
        "добрый день",
        "здравствуйте",
    )
    listening_markers = (
        "слухаю",
        "слушаю",
        "я вас слухаю",
        "я вас слушаю",
        "алло",
        "аллоу",
    )
    has_ack_surface = any(marker in cleaned for marker in (*greeting_markers, *listening_markers))
    if not has_ack_surface:
        return False
    order_markers = (
        "замовлен",
        "заказ",
        "актуаль",
        "підтвер",
        "подтверд",
    )
    has_order_marker = any(marker in cleaned for marker in order_markers)
    if has_order_marker:
        return False
    has_listening_marker = any(marker in cleaned for marker in listening_markers)
    if has_listening_marker:
        return True
    return True


def clear_first_turn_best_transcript(state: dict[str, Any]) -> None:
    state.pop("first_turn_best_transcript", None)
    state.pop("first_turn_best_transcript_score", None)
    state.pop("first_turn_best_transcript_audio_dump", None)
    state.pop("first_turn_best_transcript_updated_at", None)


def _score_first_turn_transcript(transcript: str) -> int:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", (transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return 0
    tokens = cleaned.split()
    if not tokens:
        return 0
    noise_tokens = {"а", "ага", "алло", "аллоу", "да", "добре", "угу", "ок", "окей", "слухаю", "слушаю", "так"}
    meaningful = [token for token in tokens if token not in noise_tokens and len(token) >= 2]
    has_digits = bool(re.search(r"\d", cleaned))
    base = len(meaningful) * 10
    if has_digits:
        base += 3
    base += min(len(cleaned), 40) // 10
    return max(base, 0)


def maybe_update_first_turn_best_transcript(
    *,
    state: dict[str, Any],
    transcript: str,
    stage_hint: str | None,
    audio_dump_name: str,
    session_dir: Path | None = None,
    token: str | None = None,
) -> None:
    if int(state.get("turn_index") or 0) != 0:
        return
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return
    normalized = str(transcript or "").strip()
    if not normalized:
        return
    score = _score_first_turn_transcript(normalized)
    if score <= 0:
        return
    existing_score = 0
    try:
        existing_score = int(state.get("first_turn_best_transcript_score") or 0)
    except (TypeError, ValueError):
        existing_score = 0
    if score <= existing_score:
        return
    state["first_turn_best_transcript"] = normalized
    state["first_turn_best_transcript_score"] = score
    state["first_turn_best_transcript_audio_dump"] = str(audio_dump_name or "").strip() or None
    state["first_turn_best_transcript_updated_at"] = time.time()
    if session_dir and token:
        append_timeline_event(
            session_dir,
            "first_turn_best_transcript_updated",
            token=token,
            audio_dump=audio_dump_name,
            transcript=normalized,
            transcript_score=score,
        )


def maybe_override_first_turn_transcript_with_best(
    *,
    state: dict[str, Any],
    transcript: str,
    stage_hint: str | None,
    session_dir: Path,
    token: str,
    audio_dump_name: str,
) -> str:
    if int(state.get("turn_index") or 0) != 0:
        return transcript
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return transcript
    best = str(state.get("first_turn_best_transcript") or "").strip()
    if not best or best == transcript:
        return transcript
    best_score = 0
    try:
        best_score = int(state.get("first_turn_best_transcript_score") or 0)
    except (TypeError, ValueError):
        best_score = 0
    current_score = _score_first_turn_transcript(transcript)
    if best_score <= current_score:
        return transcript

    lowered_current = transcript.lower()
    if TRANSCRIPT_HELPER._looks_like_explicit_order_yes(lowered_current):
        return transcript
    order_markers = (
        "замовлен",
        "заказ",
        "актуаль",
        "підтвер",
        "подтверд",
    )
    best_cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", best.lower())
    best_cleaned = re.sub(r"\s{2,}", " ", best_cleaned).strip()
    best_has_order_marker = any(marker in best_cleaned for marker in order_markers)
    if TRANSCRIPT_HELPER._looks_like_weak_yes(lowered_current) and not best_has_order_marker:
        return transcript
    append_timeline_event(
        session_dir,
        "first_turn_best_transcript_used",
        token=token,
        audio_dump=audio_dump_name,
        transcript=transcript,
        transcript_score=current_score,
        best_transcript=best,
        best_score=best_score,
        best_audio_dump=state.get("first_turn_best_transcript_audio_dump"),
    )
    return best


def _looks_like_mixed_weak_yes_and_listening_ack(transcript: str) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", (transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    if not re.match(r"^(?:так|да|угу|ага)\b", cleaned):
        return False
    listening_markers = (
        "слухаю",
        "слушаю",
        "я вас слухаю",
        "я вас слушаю",
        "алло",
        "аллоу",
    )
    return any(marker in cleaned for marker in listening_markers)


def is_neutral_listening_ack_transcript(*, transcript: str, stage_hint: str | None) -> bool:
    normalized_stage = str(stage_hint or "").strip().lower()
    if normalized_stage not in {"delivery", "delivery_capture"}:
        return False
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    if re.search(r"\d", cleaned):
        return False
    if any(token in cleaned for token in ("ви тут", "вы тут", "тут", "тут?")):
        return False
    if any(
        marker in cleaned
        for marker in (
            "нова пошта",
            "новая почта",
            "укрпошта",
            "укрпочта",
            "пошт",
            "відділен",
            "отделен",
            "поштомат",
            "постамат",
            "місто",
            "город",
        )
    ):
        return False
    listening_markers = ("слухаю", "слушаю", "алло", "аллоу", "чути", "слышно", "слыхно")
    if not any(marker in cleaned for marker in listening_markers):
        return False
    tokens = cleaned.split()
    allowed_tokens = {
        "так",
        "да",
        "угу",
        "ага",
        "слухаю",
        "слушаю",
        "алло",
        "аллоу",
        "вас",
        "ви",
        "вы",
        "я",
        "мене",
        "меня",
        "чути",
        "слышно",
        "слыхно",
    }
    if any(token not in allowed_tokens for token in tokens):
        return False
    return True


def should_soft_retry_first_turn_greeting_ack(
    *,
    transcript: str,
    stage_hint: str | None,
    provider: str | None,
    state: dict[str, Any],
    audio_path: Path,
) -> bool:
    if not is_unsafe_first_turn_greeting_or_listening_ack(
        transcript=transcript,
        stage_hint=stage_hint,
        provider=provider,
        state=state,
    ):
        return False
    if int(state.get("first_turn_failure_count") or 0) >= 1:
        return False
    duration_seconds = get_wav_duration_seconds(audio_path)
    if duration_seconds <= 0 or duration_seconds > 3.0:
        return False
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", (transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return False
    if re.match(r"^(?:так|да|угу|ага)\b", cleaned):
        return False
    if re.search(r"\d", cleaned):
        return False
    tokens = cleaned.split()
    if len(tokens) > 10:
        return False
    return True


def should_skip_order_confirmation_realtime_provider_fallback(
    *,
    detail: str,
    stage_hint: str | None,
    requested_provider: str,
    fallback_provider: str | None,
    audio_dump_name: str | None = None,
) -> bool:
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return False
    if normalize_stt_provider(requested_provider) != "elevenlabs_realtime":
        return False
    if normalize_stt_provider(fallback_provider) != "deepgram":
        return False
    lowered = str(detail or "").strip().lower()
    if "speech was not recognized" in lowered and str(audio_dump_name or "").strip().lower().startswith("rtp-"):
        return True
    return (
        "noise or backchannel speech" in lowered
        or "contains no meaningful tokens" in lowered
    )


def transcribe_with_provider_failover(
    *,
    client: BackendAudioWorkerClient,
    session_dir: Path,
    token: str,
    audio_dump: Path,
    audio_path: Path,
    language: str,
    stage_hint: str | None,
    requested_provider: str,
    fallback_provider: str | None,
    skip_validation: bool = False,
    best_effort: bool = False,
) -> tuple[dict[str, Any], str, str | None]:
    primary_provider = normalize_stt_provider(requested_provider)
    normalized_fallback = normalize_stt_provider(fallback_provider) if fallback_provider else None

    def _transcribe(provider: str) -> dict[str, Any]:
        start_ts = time.time()
        append_timeline_event(
            session_dir,
            "transcribe_start",
            token=token,
            audio_dump=audio_dump.name,
            provider=provider,
            ts=start_ts,
        )
        transcribe_kwargs: dict[str, Any] = {
            "audio_path": audio_path,
            "language": language,
            "stage_hint": stage_hint,
            "skip_validation": skip_validation,
            "best_effort": best_effort,
        }
        provider_override = build_transcribe_provider_override(provider)
        if provider_override:
            transcribe_kwargs["provider"] = provider_override
        # #region debug-point A:stt-call
        _dbg_report(
            "A",
            location="binotel_baresip_audio_worker.py:transcribe_with_provider_failover:_transcribe",
            msg="[DEBUG] STT call",
            data={
                "token": token,
                "audio_dump": audio_dump.name,
                "audio_path": str(audio_path),
                "audio_path_stat": safe_file_stat(audio_path),
                "provider": provider,
                "stage_hint": str(stage_hint or ""),
                "skip_validation": bool(skip_validation),
                "best_effort": bool(best_effort),
            },
        )
        # #endregion
        result = client.transcribe(**transcribe_kwargs)
        # #region debug-point E:stt-result
        _dbg_report(
            "E",
            location="binotel_baresip_audio_worker.py:transcribe_with_provider_failover:_transcribe:result",
            msg="[DEBUG] STT result received",
            data={
                "token": token,
                "audio_dump": audio_dump.name,
                "provider": provider,
                "stage_hint": str(stage_hint or ""),
                "transcript_len": len(str(result.get("transcript") or "").strip()),
                "transcript_head": str(result.get("transcript") or "").strip()[:160],
            },
        )
        # #endregion
        end_ts = time.time()
        append_timeline_event(
            session_dir,
            "transcribe_end",
            token=token,
            audio_dump=audio_dump.name,
            provider=provider,
            ts=end_ts,
        )
        return result

    try:
        return _transcribe(primary_provider), primary_provider, None
    except Exception as primary_exc:
        if not normalized_fallback or normalized_fallback == primary_provider:
            raise
        status_code, detail = _extract_http_error(primary_exc)
        if should_skip_order_confirmation_realtime_provider_fallback(
            detail=detail,
            stage_hint=stage_hint,
            requested_provider=primary_provider,
            fallback_provider=normalized_fallback,
            audio_dump_name=audio_dump.name,
        ):
            append_timeline_event(
                session_dir,
                "segment_stt_provider_fallback_skipped",
                token=token,
                audio_dump=audio_dump.name,
                requested_provider=primary_provider,
                fallback_provider=normalized_fallback,
                status_code=status_code,
                reason=detail,
            )
            raise
        append_timeline_event(
            session_dir,
            "segment_stt_provider_fallback_requested",
            token=token,
            audio_dump=audio_dump.name,
            requested_provider=primary_provider,
            fallback_provider=normalized_fallback,
            status_code=status_code,
            reason=detail,
        )
        try:
            fallback_result = _transcribe(normalized_fallback)
        except Exception as fallback_exc:
            fallback_status_code, fallback_detail = _extract_http_error(fallback_exc)
            append_timeline_event(
                session_dir,
                "segment_stt_provider_fallback_failed",
                token=token,
                audio_dump=audio_dump.name,
                requested_provider=primary_provider,
                fallback_provider=normalized_fallback,
                status_code=fallback_status_code,
                reason=fallback_detail,
            )
            raise
        append_timeline_event(
            session_dir,
            "segment_stt_provider_fallback_succeeded",
            token=token,
            audio_dump=audio_dump.name,
            requested_provider=primary_provider,
            fallback_provider=normalized_fallback,
        )
        return fallback_result, normalized_fallback, primary_provider


def maybe_fast_accept_first_turn_confirmation_yes(
    *,
    client: BackendAudioWorkerClient,
    session_dir: Path,
    token: str,
    audio_dump: Path,
    audio_path: Path,
    language: str,
    stage_hint: str | None,
    provider: str | None = None,
) -> str | None:
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return None
    if not audio_path.exists():
        return None
    try:
        duration_seconds = get_wav_duration_seconds(audio_path)
    except Exception:
        return None
    if duration_seconds <= 0 or duration_seconds >= resolve_short_first_turn_min_seconds(
        provider,
        stage_hint=stage_hint,
    ):
        return None
    try:
        start_ts = time.time()
        append_timeline_event(
            session_dir,
            "transcribe_start",
            token=token,
            audio_dump=audio_dump.name,
            provider=normalize_stt_provider(provider),
            ts=start_ts,
            fast_path="short_confirmation_best_effort",
        )
        transcribe_kwargs: dict[str, Any] = {
            "audio_path": audio_path,
            "language": language,
            "stage_hint": stage_hint,
            "skip_validation": True,
            "best_effort": True,
        }
        if provider:
            transcribe_kwargs["provider"] = provider
        transcription = client.transcribe(
            **transcribe_kwargs,
        )
        end_ts = time.time()
        append_timeline_event(
            session_dir,
            "transcribe_end",
            token=token,
            audio_dump=audio_dump.name,
            provider=normalize_stt_provider(provider),
            ts=end_ts,
            fast_path="short_confirmation_best_effort",
        )
    except Exception:
        return None
    transcript = str(transcription.get("transcript") or "").strip()
    if not transcript:
        return None
    return TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
        head_transcripts=[transcript],
        language=language,
    )


def _is_wav_not_ready_error(exc: BaseException) -> bool:
    message = str(exc or "").lower()
    return any(
        marker in message
        for marker in (
            "fmt chunk",
            "data chunk",
            "file does not start with riff",
            "unknown format",
            "not a wav file",
            "truncated",
        )
    )


def combine_wav_segments(
    input_paths: list[Path],
    output_path: Path,
    *,
    min_required_segments: int = 1,
) -> dict[str, Any]:
    if not input_paths:
        return {
            "succeeded": False,
            "reason": "no_inputs",
            "valid_inputs": [],
            "skipped_inputs": [],
        }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_min_required = max(1, int(min_required_segments))
    params: tuple[int, int, int] | None = None
    frames: list[bytes] = []
    valid_inputs: list[str] = []
    skipped_inputs: list[dict[str, Any]] = []
    for path in input_paths:
        try:
            with wave.open(str(path), "rb") as wav_file:
                if str(wav_file.getcomptype() or "").upper() != "NONE":
                    raise ValueError(f"Unsupported wav compression: {wav_file.getcomptype()}")
                current_params = (
                    int(wav_file.getnchannels()),
                    int(wav_file.getsampwidth()),
                    int(wav_file.getframerate()),
                )
                if params is None:
                    params = current_params
                elif params != current_params:
                    raise ValueError("Incompatible wav params in first-turn buffer.")
                chunk = wav_file.readframes(wav_file.getnframes())
        except Exception as exc:
            skipped_inputs.append(
                {
                    "path": str(path),
                    "error": str(exc),
                    "not_ready": _is_wav_not_ready_error(exc),
                }
            )
            continue
        frames.append(chunk)
        valid_inputs.append(str(path))
    if params is None or len(valid_inputs) < resolved_min_required:
        return {
            "succeeded": False,
            "reason": "insufficient_valid_inputs",
            "valid_inputs": valid_inputs,
            "skipped_inputs": skipped_inputs,
        }
    tmp_path = output_path.with_suffix(".tmp.wav")
    try:
        with wave.open(str(tmp_path), "wb") as wav_file:
            wav_file.setnchannels(params[0])
            wav_file.setsampwidth(params[1])
            wav_file.setframerate(params[2])
            for chunk in frames:
                wav_file.writeframes(chunk)
        tmp_path.replace(output_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "succeeded": True,
        "reason": None,
        "valid_inputs": valid_inputs,
        "skipped_inputs": skipped_inputs,
        "output_path": str(output_path),
    }


def write_wav_head(input_path: Path, output_path: Path, *, duration_seconds: float) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(input_path), "rb") as wav_reader:
        params = wav_reader.getparams()
        frame_rate = wav_reader.getframerate()
        total_frames = wav_reader.getnframes()
        head_frames = min(total_frames, max(1, int(frame_rate * duration_seconds)))
        frames = wav_reader.readframes(head_frames)
    with wave.open(str(output_path), "wb") as wav_writer:
        wav_writer.setparams(params)
        wav_writer.writeframes(frames)


def write_wav_tail(input_path: Path, output_path: Path, *, duration_seconds: float) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(input_path), "rb") as wav_reader:
        params = wav_reader.getparams()
        frame_rate = wav_reader.getframerate()
        total_frames = wav_reader.getnframes()
        tail_frames = min(total_frames, max(1, int(frame_rate * duration_seconds)))
        start_frame = max(total_frames - tail_frames, 0)
        wav_reader.setpos(start_frame)
        frames = wav_reader.readframes(tail_frames)
    with wave.open(str(output_path), "wb") as wav_writer:
        wav_writer.setparams(params)
        wav_writer.writeframes(frames)


def maybe_rescue_first_turn_confirmation_ambiguity(
    *,
    client: BackendAudioWorkerClient,
    primary_transcript: str,
    latest_audio_path: Path,
    language: str,
    stage_hint: str | None,
    media_dir: Path,
    provider: str | None = None,
) -> str:
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return primary_transcript
    normalized_primary = TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
        head_transcripts=[primary_transcript],
        language=language,
    )
    if normalized_primary:
        return normalized_primary
    if not latest_audio_path.exists():
        return primary_transcript
    head_transcripts: list[str] = []
    for index, duration_seconds in enumerate(resolve_confirmation_ambiguity_head_windows(provider), start=1):
        head_path = media_dir / f"order-confirmation-head-{index}.wav"
        try:
            write_wav_head(latest_audio_path, head_path, duration_seconds=duration_seconds)
            transcribe_kwargs: dict[str, Any] = {
                "audio_path": head_path,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": True,
            }
            if provider:
                transcribe_kwargs["provider"] = provider
            head_transcription = client.transcribe(**transcribe_kwargs)
        except Exception:
            continue
        transcript = str(head_transcription.get("transcript") or "").strip()
        if transcript:
            normalized_head = TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
                head_transcripts=[transcript],
                language=language,
            )
            if normalized_head:
                return normalized_head
            head_transcripts.append(transcript)
    rescued = TRANSCRIPT_HELPER.resolve_order_confirmation_ambiguity(
        primary_transcript=primary_transcript,
        head_transcripts=head_transcripts,
        language=language,
    )
    return rescued or primary_transcript


def maybe_rescue_first_turn_confirmation_transcribe_failure(
    *,
    client: BackendAudioWorkerClient,
    audio_path: Path,
    language: str,
    stage_hint: str | None,
    detail: str,
    media_dir: Path,
    provider: str | None = None,
) -> str | None:
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return None
    normalized_detail = str(detail or "").strip().lower()
    if not normalized_detail:
        return None
    if (
        "speech was not recognized" not in normalized_detail
        and "noise or backchannel speech" not in normalized_detail
        and "contains no meaningful tokens" not in normalized_detail
    ):
        return None
    if not audio_path.exists():
        return None
    head_transcripts: list[str] = []
    for index, duration_seconds in enumerate(resolve_confirmation_ambiguity_head_windows(provider), start=1):
        head_path = media_dir / f"order-confirmation-rescue-head-{index}.wav"
        try:
            write_wav_head(audio_path, head_path, duration_seconds=duration_seconds)
            transcribe_kwargs: dict[str, Any] = {
                "audio_path": head_path,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": True,
                "best_effort": True,
            }
            if provider:
                transcribe_kwargs["provider"] = provider
            head_transcription = client.transcribe(**transcribe_kwargs)
        except Exception:
            continue
        transcript = str(head_transcription.get("transcript") or "").strip()
        if transcript:
            normalized_head = TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
                head_transcripts=[transcript],
                language=language,
            )
            if normalized_head:
                return normalized_head
            head_transcripts.append(transcript)
    return TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
        head_transcripts=head_transcripts,
        language=language,
    )


def maybe_rescue_first_turn_confirmation_ack_tail(
    *,
    client: BackendAudioWorkerClient,
    audio_path: Path,
    language: str,
    stage_hint: str | None,
    media_dir: Path,
    provider: str | None = None,
) -> str | None:
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return None
    if not audio_path.exists():
        return None
    tail_transcripts: list[str] = []
    for index, duration_seconds in enumerate(resolve_confirmation_ambiguity_head_windows(provider), start=1):
        tail_path = media_dir / f"order-confirmation-tail-{index}.wav"
        try:
            write_wav_tail(audio_path, tail_path, duration_seconds=duration_seconds)
            transcribe_kwargs: dict[str, Any] = {
                "audio_path": tail_path,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": True,
                "best_effort": True,
            }
            if provider:
                transcribe_kwargs["provider"] = provider
            tail_transcription = client.transcribe(**transcribe_kwargs)
        except Exception:
            continue
        transcript = str(tail_transcription.get("transcript") or "").strip()
        if transcript:
            normalized_tail = TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
                head_transcripts=[transcript],
                language=language,
            )
            if normalized_tail:
                return normalized_tail
            tail_transcripts.append(transcript)
    return TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
        head_transcripts=tail_transcripts,
        language=language,
    )


def should_attempt_followup_short_confirmation_transcribe_rescue(*, stage_hint: str | None, detail: str) -> bool:
    if str(stage_hint or "").strip().lower() not in {"delivery_confirmation", "upsell"}:
        return False
    normalized_detail = str(detail or "").strip().lower()
    if not normalized_detail:
        return False
    return (
        "speech was not recognized" in normalized_detail
        or "noise or backchannel speech" in normalized_detail
    )


def maybe_rescue_followup_short_confirmation_transcribe_failure(
    *,
    client: BackendAudioWorkerClient,
    audio_path: Path,
    language: str,
    stage_hint: str | None,
    detail: str,
    media_dir: Path,
    provider: str | None = None,
) -> str | None:
    if not should_attempt_followup_short_confirmation_transcribe_rescue(stage_hint=stage_hint, detail=detail):
        return None
    if not audio_path.exists():
        return None
    head_transcripts: list[str] = []
    for index, duration_seconds in enumerate(resolve_confirmation_ambiguity_head_windows(provider), start=1):
        head_path = media_dir / f"followup-confirmation-rescue-head-{index}.wav"
        try:
            write_wav_head(audio_path, head_path, duration_seconds=duration_seconds)
            transcribe_kwargs: dict[str, Any] = {
                "audio_path": head_path,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": True,
                "best_effort": True,
            }
            if provider:
                transcribe_kwargs["provider"] = provider
            head_transcription = client.transcribe(**transcribe_kwargs)
        except Exception:
            continue
        transcript = str(head_transcription.get("transcript") or "").strip()
        if transcript:
            normalized_head = TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
                head_transcripts=[transcript],
                language=language,
            )
            if normalized_head:
                return normalized_head
            head_transcripts.append(transcript)
    return TRANSCRIPT_HELPER.resolve_short_confirmation_from_head_transcripts(
        head_transcripts=head_transcripts,
        language=language,
    )


def should_attempt_delivery_capture_transcribe_rescue(*, stage_hint: str | None, detail: str) -> bool:
    if str(stage_hint or "").strip().lower() != "delivery_capture":
        return False
    normalized_detail = str(detail or "").strip().lower()
    return "does not contain enough delivery details" in normalized_detail


def maybe_rescue_delivery_capture_transcribe_failure(
    *,
    client: BackendAudioWorkerClient,
    session_dir: Path,
    token: str,
    audio_dump: Path,
    audio_path: Path,
    language: str,
    stage_hint: str | None,
    detail: str,
    requested_provider: str,
    fallback_provider: str | None,
) -> tuple[str | None, str | None, str | None]:
    if not should_attempt_delivery_capture_transcribe_rescue(stage_hint=stage_hint, detail=detail):
        return None, None, None
    if not audio_path.exists():
        return None, None, None
    try:
        transcription, effective_provider, fallback_from = transcribe_with_provider_failover(
            client=client,
            session_dir=session_dir,
            token=token,
            audio_dump=audio_dump,
            audio_path=audio_path,
            language=language,
            stage_hint=stage_hint,
            requested_provider=requested_provider,
            fallback_provider=fallback_provider,
            skip_validation=True,
            best_effort=True,
        )
    except Exception:
        return None, None, None
    transcript = str(transcription.get("transcript") or "").strip()
    if not transcript:
        return None, None, None
    return transcript, effective_provider, fallback_from


def _tokenize_for_overlap(text: str) -> list[str]:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", (text or "").lower())
    return [token for token in cleaned.split() if len(token) >= 2]


def looks_like_opening_echo(transcript: str, metadata: dict[str, Any], state: dict[str, Any]) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    opening_text = str(((metadata.get("bootstrap") or {}).get("conversation_start") or {}).get("reply") or "").strip()
    if not opening_text:
        return False

    transcript_tokens = _tokenize_for_overlap(transcript)
    opening_tokens = _tokenize_for_overlap(opening_text)
    if len(transcript_tokens) < 4 or len(opening_tokens) < 4:
        return False

    transcript_set = set(transcript_tokens)
    opening_set = set(opening_tokens)
    shared = transcript_set & opening_set
    return len(shared) >= 4 and (len(shared) / max(1, len(transcript_set))) >= 0.6


def should_defer_first_turn_fallback(state: dict[str, Any], bridge_session: dict[str, Any] | None) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        return False
    if bool(conversation_state.get("order_confirmed")):
        return False
    stage = str(conversation_state.get("stage") or "").strip().lower()
    if stage and stage != "order_confirmation":
        return False
    failures = int(state.get("first_turn_failure_count") or 0) + 1
    state["first_turn_failure_count"] = failures
    return failures < 2


def should_defer_generic_fallback(state: dict[str, Any], bridge_session: dict[str, Any] | None = None) -> bool:
    if int(state.get("turn_index") or 0) == 0:
        return False
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if isinstance(conversation_state, dict):
        order_confirmed = bool(conversation_state.get("order_confirmed"))
        delivery_confirmed = bool(conversation_state.get("delivery_confirmed"))
        stage = str(conversation_state.get("stage") or "").strip().lower()
        if order_confirmed and not delivery_confirmed and stage == "delivery":
            return False
        if stage in {"delivery_confirmation", "upsell"}:
            return False
    failures = int(state.get("consecutive_input_failure_count") or 0) + 1
    state["consecutive_input_failure_count"] = failures
    return failures < 2


def _load_pending_first_turn_inputs(state: dict[str, Any]) -> list[str]:
    pending_inputs = [str(name) for name in state.get("pending_first_turn_inputs") or []]
    if pending_inputs:
        return pending_inputs
    return [str(name) for name in state.get("pending_first_turn_files") or []]


def _serialize_pending_first_turn_input(*, session_dir: Path, dumps_dir: Path, audio_path: Path) -> str:
    if audio_path.is_absolute():
        try:
            if audio_path.is_relative_to(dumps_dir):
                return audio_path.name
        except ValueError:
            pass
        try:
            if audio_path.is_relative_to(session_dir):
                return str(audio_path.relative_to(session_dir))
        except ValueError:
            pass
        return str(audio_path)
    return str(audio_path)


def _resolve_pending_first_turn_input_path(*, session_dir: Path, dumps_dir: Path, pending_input: str) -> Path:
    serialized = str(pending_input or "").strip()
    if not serialized:
        return session_dir / "__missing_pending_first_turn_input__.wav"
    candidate = Path(serialized)
    if candidate.is_absolute():
        return candidate
    if candidate.parent != Path("."):
        return session_dir / candidate
    dump_candidate = dumps_dir / candidate.name
    if dump_candidate.exists():
        return dump_candidate
    return session_dir / candidate


def clear_pending_first_turn_inputs(state: dict[str, Any]) -> None:
    state.pop("pending_first_turn_inputs", None)
    state.pop("pending_first_turn_files", None)


def _load_pending_delivery_capture_inputs(state: dict[str, Any]) -> list[str]:
    return [str(name) for name in state.get("pending_delivery_capture_inputs") or [] if str(name).strip()]


def clear_pending_delivery_capture_inputs(state: dict[str, Any]) -> None:
    state.pop("pending_delivery_capture_inputs", None)
    state.pop("pending_delivery_capture_started_at", None)


def build_delivery_capture_buffer_paths(
    *,
    state: dict[str, Any],
    session_dir: Path,
    dumps_dir: Path,
    current_audio_input: Path,
) -> tuple[list[str], list[Path]]:
    pending_inputs = _load_pending_delivery_capture_inputs(state)
    current_input = _serialize_pending_first_turn_input(
        session_dir=session_dir,
        dumps_dir=dumps_dir,
        audio_path=current_audio_input,
    )
    ordered_inputs: list[str] = []
    for pending_input in pending_inputs + [current_input]:
        if pending_input not in ordered_inputs:
            ordered_inputs.append(pending_input)
    resolved_paths = [
        _resolve_pending_first_turn_input_path(
            session_dir=session_dir,
            dumps_dir=dumps_dir,
            pending_input=pending_input,
        )
        for pending_input in ordered_inputs
    ]
    resolved_paths = [path for path in resolved_paths if path.exists()]
    return ordered_inputs, resolved_paths


def _delivery_capture_context_expects_pickup_machine_digits(bridge_session: dict[str, Any] | None) -> bool:
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        return False
    if not bool(conversation_state.get("order_confirmed")) or bool(conversation_state.get("delivery_confirmed")):
        return False
    if str(conversation_state.get("delivery_method") or "").strip().lower() != "nova_poshta":
        return False
    if str(conversation_state.get("delivery_point_type") or "").strip().lower() != "pickup_machine":
        return False
    if bool(conversation_state.get("delivery_confirmation_pending")):
        return False
    branch = str(conversation_state.get("delivery_branch") or "").strip()
    return not (branch.isdigit() and len(branch) >= 5)


def should_buffer_delivery_capture_digit_chunk(
    *,
    state: dict[str, Any],
    bridge_session: dict[str, Any] | None,
    stage_hint: str | None,
    detail: str,
    audio_path: Path,
) -> bool:
    if str(stage_hint or "").strip().lower() != "delivery_capture":
        return False
    if not _delivery_capture_context_expects_pickup_machine_digits(bridge_session):
        return False
    lowered = str(detail or "").strip().lower()
    if "speech was not recognized" not in lowered and "recording is too short" not in lowered:
        return False
    started_at = 0.0
    try:
        started_at = float(state.get("pending_delivery_capture_started_at") or 0.0)
    except (TypeError, ValueError):
        started_at = 0.0
    if started_at > 0 and (time.time() - started_at) > DELIVERY_CAPTURE_DIGIT_BUFFER_TTL_SECONDS:
        clear_pending_delivery_capture_inputs(state)
        return False
    try:
        duration_seconds = get_wav_duration_seconds(audio_path)
    except Exception:
        duration_seconds = 0.0
    return duration_seconds <= 1.15


def maybe_normalize_delivery_capture_spoken_digits(
    transcript: str,
    language: str,
    *,
    bridge_session: dict[str, Any] | None,
    stage_hint: str | None,
) -> str:
    if str(stage_hint or "").strip().lower() != "delivery_capture":
        return transcript
    if not _delivery_capture_context_expects_pickup_machine_digits(bridge_session):
        return transcript
    if re.search(r"\d", transcript or ""):
        return transcript
    parser_language = str(language or "").strip().lower()
    if parser_language not in {"uk", "ru"}:
        parser_language = "uk"
    numeric_value = parse_spoken_digit_sequence(transcript, parser_language)
    if numeric_value is None:
        return transcript
    return str(numeric_value)


def build_first_turn_buffer_paths(
    *,
    state: dict[str, Any],
    session_dir: Path,
    dumps_dir: Path,
    current_audio_input: Path,
) -> tuple[list[str], list[Path]]:
    pending_inputs = _load_pending_first_turn_inputs(state)
    current_input = _serialize_pending_first_turn_input(
        session_dir=session_dir,
        dumps_dir=dumps_dir,
        audio_path=current_audio_input,
    )
    ordered_inputs: list[str] = []
    for pending_input in pending_inputs + [current_input]:
        if pending_input not in ordered_inputs:
            ordered_inputs.append(pending_input)
    resolved_paths = [
        _resolve_pending_first_turn_input_path(
            session_dir=session_dir,
            dumps_dir=dumps_dir,
            pending_input=pending_input,
        )
        for pending_input in ordered_inputs
    ]
    resolved_paths = [path for path in resolved_paths if path.exists()]
    return ordered_inputs, resolved_paths


def should_extend_first_turn_buffer(
    *,
    state: dict[str, Any],
    use_first_turn_buffer: bool,
    buffered_paths: list[Path],
    allow_rebuffering: bool = True,
) -> bool:
    pending_names = _load_pending_first_turn_inputs(state)
    return (
        allow_rebuffering
        and
        use_first_turn_buffer
        and len(buffered_paths) < 3
        and (not int(state.get("first_turn_failure_count") or 0) or bool(pending_names))
        and not int(state.get("consecutive_input_failure_count") or 0)
    )


def should_force_first_turn_stage_fallback(
    state: dict[str, Any],
    buffered_paths: list[Path],
    *,
    detail: str,
) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    pending_names = _load_pending_first_turn_inputs(state)
    if not pending_names or len(buffered_paths) < 2:
        return False
    return not should_use_first_turn_grace(detail)


def save_worker_state(session_dir: Path, state: dict[str, Any]) -> Path:
    state_path = session_dir / "worker-state.json"
    temp_path = state_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(state_path)
    return state_path


def append_turn_log(session_dir: Path, payload: dict[str, Any]) -> Path:
    log_path = session_dir / "worker-turns.jsonl"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return log_path


def wait_for_playback_serialization(
    state: dict[str, Any],
    *,
    session_dir: Path | None = None,
    token: str | None = None,
    audio_dump: str | None = None,
    publish_source: str | None = None,
    turn_index: int | None = None,
) -> None:
    assistant_playback_until_ts = get_assistant_playback_until_ts(state)
    if assistant_playback_until_ts is None:
        return
    now = time.time()
    remaining = float(assistant_playback_until_ts) - now
    if remaining <= 0:
        return
    wait_started_at = now
    blocking_source_detail = str(state.get("assistant_playback_source") or "").strip()
    if not blocking_source_detail:
        blocking_source = "stale_carry_over"
    elif blocking_source_detail.startswith("reply"):
        blocking_source = "reply"
    elif blocking_source_detail.startswith("ack") or blocking_source_detail.startswith("processing_ack"):
        blocking_source = "ack"
    elif blocking_source_detail.startswith("opening") or blocking_source_detail.startswith("fallback"):
        blocking_source = "opening"
    else:
        blocking_source = blocking_source_detail
    if session_dir is not None:
        append_timeline_event(
            session_dir,
            "assistant_publish_serialization_wait_start",
            token=token,
            audio_dump=audio_dump,
            turn_index=turn_index,
            publish_source=publish_source,
            assistant_playback_until_ts=float(assistant_playback_until_ts),
            now=float(now),
            blocking_source=blocking_source,
            blocking_source_detail=blocking_source_detail,
            blocking_wav_path=str(state.get("assistant_playback_wav_path") or ""),
        )
    while True:
        now = time.time()
        remaining = float(assistant_playback_until_ts) - now
        if remaining <= 0:
            waited_seconds = float(now) - float(wait_started_at)
            if session_dir is not None and waited_seconds > 0:
                append_timeline_event(
                    session_dir,
                    "assistant_publish_serialization_wait_end",
                    token=token,
                    audio_dump=audio_dump,
                    turn_index=turn_index,
                    publish_source=publish_source,
                    assistant_playback_until_ts=float(assistant_playback_until_ts),
                    now=float(now),
                    waited_seconds=waited_seconds,
                    blocking_source=blocking_source,
                    blocking_source_detail=blocking_source_detail,
                    blocking_wav_path=str(state.get("assistant_playback_wav_path") or ""),
                )
            return
        time.sleep(min(0.2, remaining))


def _clear_assistant_playback_window(state: dict[str, Any]) -> None:
    state.pop("assistant_playback_until_ts", None)
    state.pop("assistant_playback_source", None)
    state.pop("assistant_playback_wav_path", None)
    state.pop("assistant_playback_set_at", None)


def _should_bypass_playback_serialization_for_reply(
    state: dict[str, Any],
    *,
    publish_source: str | None,
    turn_index: int | None,
) -> tuple[bool, dict[str, Any]]:
    if publish_source != "reply":
        return False, {}
    assistant_playback_until_ts = get_assistant_playback_until_ts(state)
    if assistant_playback_until_ts is None:
        return False, {}
    now = time.time()
    remaining = float(assistant_playback_until_ts) - now
    if remaining <= 0:
        return False, {}
    blocking_source_detail = str(state.get("assistant_playback_source") or "").strip()
    if not blocking_source_detail:
        blocking_source = "stale_carry_over"
    elif blocking_source_detail.startswith("reply"):
        blocking_source = "reply"
    elif blocking_source_detail.startswith("ack") or blocking_source_detail.startswith("processing_ack"):
        blocking_source = "ack"
    elif blocking_source_detail.startswith("opening") or blocking_source_detail.startswith("fallback"):
        blocking_source = "opening"
    else:
        blocking_source = blocking_source_detail
    playback_set_at = state.get("assistant_playback_set_at")
    try:
        playback_age_seconds = max(0.0, now - float(playback_set_at)) if playback_set_at is not None else None
    except (TypeError, ValueError):
        playback_age_seconds = None
    if blocking_source in {"opening", "stale_carry_over"}:
        return True, {
            "reason": "carry_over_block",
            "blocking_source": blocking_source,
            "blocking_source_detail": blocking_source_detail,
            "assistant_playback_until_ts": float(assistant_playback_until_ts),
            "playback_remaining_seconds": float(remaining),
            "playback_age_seconds": playback_age_seconds,
        }
    if blocking_source == "reply":
        if playback_age_seconds is not None and playback_age_seconds >= 6.0 and remaining >= 0.5:
            return True, {
                "reason": "stale_reply_playback_state",
                "blocking_source": blocking_source,
                "blocking_source_detail": blocking_source_detail,
                "assistant_playback_until_ts": float(assistant_playback_until_ts),
                "playback_remaining_seconds": float(remaining),
                "playback_age_seconds": playback_age_seconds,
            }
        return False, {}
    if turn_index is not None and int(turn_index) <= 2 and remaining >= 0.25:
        return True, {
            "reason": "early_reply_fast_path",
            "blocking_source": blocking_source,
            "blocking_source_detail": blocking_source_detail,
            "assistant_playback_until_ts": float(assistant_playback_until_ts),
            "playback_remaining_seconds": float(remaining),
            "playback_age_seconds": playback_age_seconds,
        }
    if playback_age_seconds is not None and playback_age_seconds >= 6.0 and remaining >= 0.5:
        return True, {
            "reason": "stale_playback_state",
            "blocking_source": blocking_source,
            "blocking_source_detail": blocking_source_detail,
            "assistant_playback_until_ts": float(assistant_playback_until_ts),
            "playback_remaining_seconds": float(remaining),
            "playback_age_seconds": playback_age_seconds,
        }
    return False, {}


def publish_latest_assistant_wav(
    source_wav_path: Path,
    latest_assistant_wav_path: Path,
    *,
    tail_seconds: float,
    state: dict[str, Any] | None = None,
    allow_barge_in: bool = False,
    session_dir: Path | None = None,
    token: str | None = None,
    audio_dump: str | None = None,
    publish_source: str | None = None,
    turn_index: int | None = None,
) -> None:
    if state is not None and not allow_barge_in:
        bypass, bypass_payload = _should_bypass_playback_serialization_for_reply(
            state,
            publish_source=publish_source,
            turn_index=turn_index,
        )
        if bypass:
            if session_dir is not None:
                append_timeline_event(
                    session_dir,
                    "assistant_publish_serialization_bypassed",
                    token=token,
                    audio_dump=audio_dump,
                    turn_index=turn_index,
                    publish_source=publish_source,
                    payload=bypass_payload,
                )
            _clear_assistant_playback_window(state)
        else:
            wait_for_playback_serialization(
                state,
                session_dir=session_dir,
                token=token,
                audio_dump=audio_dump,
                publish_source=publish_source,
                turn_index=turn_index,
            )
    latest_assistant_wav_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = latest_assistant_wav_path.with_suffix(".tmp.wav")
    append_silence_tail(source_wav_path, temp_path, tail_seconds=tail_seconds)
    temp_path.replace(latest_assistant_wav_path)


def update_assistant_playback_window(
    state: dict[str, Any],
    assistant_wav_path: Path,
    *,
    guard_seconds: float = 0.8,
    source: str | None = None,
) -> None:
    try:
        duration_seconds = max(get_wav_duration_seconds(assistant_wav_path), 0.0)
    except Exception:
        duration_seconds = 2.5
    state["assistant_playback_until_ts"] = time.time() + duration_seconds + guard_seconds
    if source is not None:
        state["assistant_playback_source"] = source
        state["assistant_playback_wav_path"] = str(assistant_wav_path)
        state["assistant_playback_set_at"] = time.time()


def load_bridge_session_payload(session_id: str) -> dict[str, Any] | None:
    session_path = PROJECT_ROOT / "data" / "binotel_sip_bridge_sessions" / f"{session_id}.json"
    if not session_path.exists():
        return None
    try:
        return json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def resolve_stage_hint(bridge_session: dict[str, Any] | None) -> str | None:
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        return None
    if bool(conversation_state.get("delivery_confirmation_pending")):
        return "delivery_confirmation"
    stage = str(conversation_state.get("stage") or "").strip().lower()
    if stage == "delivery" and str(conversation_state.get("delivery_method") or "").strip():
        return "delivery_capture"
    return stage or None


TURN0_HARD_STAGE_MODE = "order_confirmation_waiting_user"


def resolve_worker_stage_mode(state: dict[str, Any], bridge_session: dict[str, Any] | None) -> str | None:
    if bool(state.get("meaningful_user_turn_confirmed")):
        return resolve_stage_hint(bridge_session)
    conversation_state = bridge_session.get("conversation_state") if isinstance(bridge_session, dict) else None
    if not isinstance(conversation_state, dict):
        return TURN0_HARD_STAGE_MODE
    if bool(conversation_state.get("order_confirmed")):
        return resolve_stage_hint(bridge_session)
    stage = str(conversation_state.get("stage") or "").strip().lower()
    if not stage or stage in {"order_confirmation", "greeting"}:
        return TURN0_HARD_STAGE_MODE
    return resolve_stage_hint(bridge_session)


def resolve_stage_hint_for_transcribe(state: dict[str, Any], bridge_session: dict[str, Any] | None) -> str | None:
    mode = resolve_worker_stage_mode(state, bridge_session)
    if mode == TURN0_HARD_STAGE_MODE:
        return "order_confirmation"
    return resolve_stage_hint(bridge_session)


def build_stage_fallback_prompt(state: dict[str, Any], language: str) -> str | None:
    stage = str(state.get("stage") or "").strip().lower()
    order_confirmed = bool(state.get("order_confirmed"))
    delivery_confirmed = bool(state.get("delivery_confirmed"))

    if not order_confirmed or stage == "order_confirmation":
        if language == "ru":
            return "Не расслышала. Подскажите, пожалуйста, коротко: заказ ещё актуален, да или нет?"
        return "Не розчула. Підкажіть, будь ласка, коротко: замовлення ще актуальне, так чи ні?"
    if delivery_confirmed:
        if language == "ru":
            return "Не расслышала. Повторите, пожалуйста, ваш ответ одним коротким предложением."
        return "Не розчула. Повторіть, будь ласка, вашу відповідь одним коротким реченням."

    delivery_method = str(state.get("delivery_method") or "").strip()
    delivery_city = str(state.get("delivery_city") or "").strip()
    delivery_branch = str(state.get("delivery_branch") or "").strip()
    delivery_address = str(state.get("delivery_address") or "").strip()
    delivery_pending = bool(state.get("delivery_confirmation_pending"))

    if delivery_pending:
        if language == "ru":
            return "Не расслышала ответ. Если всё верно, скажите, пожалуйста: да, верно. Если нет, продиктуйте доставку ещё раз."
        return "Не розчула відповідь. Якщо все вірно, скажіть, будь ласка: так, вірно. Якщо ні, продиктуйте доставку ще раз."
    if not delivery_method:
        if language == "ru":
            return "Не расслышала. Повторите, пожалуйста: Новая почта или Укрпочта?"
        return "Не розчула. Повторіть, будь ласка: Нова пошта чи Укрпошта?"
    if delivery_method == "nova_poshta" and not (delivery_city and delivery_branch):
        if language == "ru":
            return "Не расслышала. Повторите, пожалуйста, город и номер отделения Новой почты одним коротким предложением."
        return "Не розчула. Повторіть, будь ласка, місто та номер відділення Нової пошти одним коротким реченням."
    if delivery_method == "ukrposhta" and not (delivery_address or (delivery_city and delivery_branch)):
        if language == "ru":
            return "Не расслышала. Повторите, пожалуйста, для Укрпочты город и отделение, или полный адрес одним коротким предложением."
        return "Не розчула. Повторіть, будь ласка, для Укрпошти місто та відділення, або повну адресу одним коротким реченням."
    if language == "ru":
        return "Не расслышала. Повторите, пожалуйста, ваш ответ одним коротким предложением."
    return "Не розчула. Повторіть, будь ласка, вашу відповідь одним коротким реченням."


def maybe_publish_stage_fallback(
    *,
    client: BackendAudioWorkerClient,
    session_id: str,
    language: str,
    voice_id: str | None,
    voice_profile: str | None,
    media_dir: Path,
    latest_assistant_wav_path: Path,
    state: dict[str, Any],
    metadata: dict[str, Any],
    reason: str,
) -> bool:
    bridge_session = load_bridge_session_payload(session_id)
    if not isinstance(bridge_session, dict):
        bridge_session = {}
    conversation_state = bridge_session.get("conversation_state")
    if not isinstance(conversation_state, dict):
        conversation_state = {}
    fallback_text = build_stage_fallback_prompt(conversation_state, language)
    if not fallback_text:
        if language == "ru":
            fallback_text = "Не расслышала. Повторите, пожалуйста, ваш ответ одним коротким предложением."
        else:
            fallback_text = "Не розчула. Повторіть, будь ласка, вашу відповідь одним коротким реченням."
    order_confirmed = bool(conversation_state.get("order_confirmed"))
    stage = str(conversation_state.get("stage") or "").strip().lower()
    first_turn_fallback_count = int(state.get("first_turn_fallback_count") or 0)
    if not order_confirmed and (not stage or stage == "order_confirmation") and first_turn_fallback_count >= 1:
        append_timeline_event(
            media_dir.parent,
            "stage_fallback_suppressed",
            reason="first_turn_fallback_locked",
            original_reason=reason,
            first_turn_fallback_count=first_turn_fallback_count,
        )
        return False
    last_fallback_reason = str(state.get("last_stage_fallback_reason") or "")
    last_fallback_published_at = 0.0
    try:
        last_fallback_published_at = float(state.get("last_stage_fallback_published_at") or 0.0)
    except (TypeError, ValueError):
        last_fallback_published_at = 0.0
    consecutive_failures = int(state.get("consecutive_input_failure_count") or 0)
    if last_fallback_reason == reason and state.get("turn_index"):
        now = time.time()
        min_interval = STAGE_FALLBACK_REPEAT_MIN_INTERVAL_SECONDS
        if consecutive_failures >= 2:
            min_interval = min(min_interval, 1.5)
        if (now - last_fallback_published_at) < min_interval:
            append_timeline_event(
                media_dir.parent,
                "stage_fallback_suppressed",
                reason=reason,
                now=float(now),
                last_stage_fallback_published_at=float(last_fallback_published_at),
                min_interval_seconds=float(min_interval),
                consecutive_failures=consecutive_failures,
            )
            return False

    next_turn_index = int(state.get("turn_index") or 0) + 1
    assistant_mp3_path = media_dir / f"assistant-turn-{next_turn_index:02d}.mp3"
    assistant_wav_path = media_dir / f"assistant-turn-{next_turn_index:02d}.wav"
    assistant_mp3_path.write_bytes(
        client.synthesize(
            text=fallback_text,
            language=language,
            voice_id=voice_id,
            voice_profile=voice_profile,
        )
    )
    convert_mp3_to_wav(assistant_mp3_path, assistant_wav_path)
    publish_latest_assistant_wav(
        assistant_wav_path,
        latest_assistant_wav_path,
        tail_seconds=resolve_turn_playback_tail_seconds(metadata),
        state=state,
        allow_barge_in=bool(state.get("allow_barge_in") or metadata.get("allow_barge_in")),
        session_dir=media_dir.parent,
        publish_source=f"fallback:{reason}",
        turn_index=next_turn_index,
    )
    update_assistant_playback_window(state, assistant_wav_path, source=f"fallback:{reason}")
    state["turn_index"] = next_turn_index
    state["last_stage_fallback_reason"] = reason
    state["last_stage_fallback_published_at"] = time.time()
    if not order_confirmed and (not stage or stage == "order_confirmation"):
        state["first_turn_fallback_count"] = int(state.get("first_turn_fallback_count") or 0) + 1
    append_turn_log(
        media_dir.parent,
        {
            "turn_index": next_turn_index,
            "fallback": True,
            "reason": reason,
            "assistant_reply": fallback_text,
            "assistant_mp3": str(assistant_mp3_path),
            "assistant_wav": str(assistant_wav_path),
        },
    )
    return True


def is_stable_file(path: Path, settle_seconds: float) -> bool:
    return path.exists() and time.time() - path.stat().st_mtime >= settle_seconds


def safe_file_stat(path: Path) -> dict[str, float | int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return {
        "size": stat.st_size,
        "mtime": stat.st_mtime,
        "ctime": stat.st_ctime,
    }


def _is_dialout_sip_live_runtime(metadata: dict[str, Any]) -> bool:
    bootstrap = metadata.get("bootstrap")
    if not isinstance(bootstrap, dict):
        return False
    if str(bootstrap.get("provider") or "") != "binotel-sip-bridge":
        return False
    bootstrap_metadata = bootstrap.get("metadata")
    if isinstance(bootstrap_metadata, dict):
        if str(bootstrap_metadata.get("source") or "") != "baresip-media-bridge":
            return False
        if str(bootstrap_metadata.get("runtime_channel") or "") != "sip_live":
            return False
    if not (metadata.get("hold_audio_source_path") or metadata.get("tx_audio_source_path")):
        return False
    return True


def _resolve_first_turn_preferred_direction(metadata: dict[str, Any], preferred_direction: str) -> str:
    if _is_dialout_sip_live_runtime(metadata):
        return "dec"
    return preferred_direction


def parse_baresip_dump_start_ts(dump_name: str) -> float | None:
    match = re.match(
        r"^dump-(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(?:enc|dec)\.wav$",
        str(dump_name or "").strip(),
    )
    if not match:
        return None
    try:
        year, month, day, hour, minute, second = (int(value) for value in match.groups())
    except ValueError:
        return None
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc).timestamp()


def write_wav_slice(
    input_path: Path,
    output_path: Path,
    *,
    start_seconds: float,
    duration_seconds: float,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    start_seconds = max(float(start_seconds), 0.0)
    duration_seconds = max(float(duration_seconds), 0.0)
    with wave.open(str(input_path), "rb") as wav_reader:
        params = wav_reader.getparams()
        frame_rate = wav_reader.getframerate()
        total_frames = wav_reader.getnframes()
        max_start_frame = max(int(total_frames) - 1, 0)
        start_frame = min(max(int(frame_rate * start_seconds), 0), max_start_frame)
        available_frames = max(int(total_frames) - int(start_frame), 1)
        slice_frames = min(max(int(frame_rate * duration_seconds), 1), available_frames)
        wav_reader.setpos(start_frame)
        frames = wav_reader.readframes(slice_frames)
    tmp_path = output_path.with_suffix(".tmp.wav")
    try:
        with wave.open(str(tmp_path), "wb") as wav_writer:
            wav_writer.setparams(params)
            wav_writer.writeframes(frames)
        with wave.open(str(tmp_path), "rb") as wav_probe:
            wav_probe.getparams()
        tmp_path.replace(output_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_accept_audio_after_ts(metadata: dict[str, Any]) -> float | None:
    value = metadata.get("accept_audio_after_ts")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _match_dump_direction(filename: str, direction: str) -> bool:
    name = str(filename or "").strip().lower()
    token = str(direction or "").strip().lower()
    if not name or not token:
        return False
    if token == "enc":
        return name.endswith("-enc.wav") or "-enc-" in name
    if token == "dec":
        return (
            name.endswith("-dec.wav")
            or "-dec-" in name
            or name.endswith("-decode.wav")
            or "-decode-" in name
            or "-decode." in name
        )
    if token == "decode":
        return name.endswith("-decode.wav") or "-decode." in name
    return token in name


def _load_first_turn_snapshot_state(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    payload = state.get("first_turn_snapshot_state")
    return payload if isinstance(payload, dict) else {}


def _store_first_turn_snapshot_state(state: dict[str, Any], dump_name: str, *, size: int, ts: float) -> None:
    snapshot_state = _load_first_turn_snapshot_state(state)
    snapshot_state[str(dump_name)] = {"size": int(size), "ts": float(ts)}
    state["first_turn_snapshot_state"] = snapshot_state


def _should_attempt_first_turn_growing_dump_snapshot(
    *,
    candidate: Path,
    metadata: dict[str, Any],
    state: dict[str, Any],
    now: float,
    preferred_direction: str,
) -> bool:
    if int(state.get("turn_index") or 0) != 0:
        return False
    try:
        cooldown_until = float(state.get("opening_echo_cooldown_until_ts") or 0.0)
    except (TypeError, ValueError):
        cooldown_until = 0.0
    if cooldown_until > 0 and now < cooldown_until:
        return False
    name = str(candidate.name or "")
    lowered = name.lower()
    if not _match_dump_direction(lowered, preferred_direction):
        return False
    if not lowered.startswith("dump-"):
        return False
    accept_audio_after_ts = _resolve_accept_audio_after_ts(metadata)
    if accept_audio_after_ts is None or now < accept_audio_after_ts:
        return False
    try:
        stat = candidate.stat()
    except OSError:
        return False
    snapshot_state = _load_first_turn_snapshot_state(state).get(name)
    if isinstance(snapshot_state, dict):
        try:
            last_size = int(snapshot_state.get("size") or 0)
            last_ts = float(snapshot_state.get("ts") or 0.0)
        except (TypeError, ValueError):
            last_size = 0
            last_ts = 0.0
        if (now - last_ts) < FIRST_TURN_GROWING_DUMP_MIN_SNAPSHOT_INTERVAL_SECONDS and (
            stat.st_size - last_size
        ) < FIRST_TURN_GROWING_DUMP_MIN_SNAPSHOT_DELTA_BYTES:
            return False
    return stat.st_size >= 1024


def _is_chunked_rtp_candidate(candidate: Path) -> bool:
    return str(candidate.name or "").strip().lower().startswith("rtp-")


def _order_first_turn_directional_candidates(candidates: list[Path]) -> list[Path]:
    if len(candidates) < 2:
        return candidates
    chunked_candidates = [candidate for candidate in candidates if _is_chunked_rtp_candidate(candidate)]
    if len(chunked_candidates) < 2:
        return candidates
    non_chunked_candidates = [candidate for candidate in candidates if candidate not in chunked_candidates]
    chunked_candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return non_chunked_candidates + chunked_candidates


def discover_audio_dump(
    dumps_dir: Path,
    *,
    session_dir: Path | None = None,
    metadata: dict[str, Any],
    processed_files: set[str],
    state: dict[str, Any],
    settle_seconds: float,
    preferred_direction: str = "enc",
    stage_hint: str | None = None,
) -> tuple[Path, str] | None:
    now = time.time()
    if _is_dialout_sip_live_runtime(metadata):
        preferred_direction = "dec"
    effective_direction = (
        _resolve_first_turn_preferred_direction(metadata, preferred_direction)
        if int(state.get("turn_index") or 0) == 0
        else str(preferred_direction or "").strip().lower()
    )
    normalized_stage_hint = str(stage_hint or "").strip().lower()
    sort_desc = int(state.get("turn_index") or 0) != 0 and normalized_stage_hint in FAST_LIVE_STAGE_STT_HINTS
    candidates = sorted(dumps_dir.glob("*.wav"), key=lambda item: item.stat().st_mtime, reverse=sort_desc)
    directional = [
        candidate
        for candidate in candidates
        if candidate.name not in processed_files and _match_dump_direction(candidate.name, effective_direction)
    ]
    fallback = [candidate for candidate in candidates if candidate.name not in processed_files and candidate not in directional]
    ordered_candidates = directional + fallback
    if int(state.get("turn_index") or 0) != 0 and ordered_candidates:
        playback_ready_candidates = [
            candidate
            for candidate in ordered_candidates
            if str((get_segment_buffer(state).get(candidate.name) or {}).get("buffer_reason") or "")
            == "assistant_playback_window"
            and should_release_assistant_playback_buffer(state, candidate.name, now=now)
        ]
        if playback_ready_candidates:
            freshest_non_buffered_mtime: float | None = None
            for candidate in ordered_candidates:
                if candidate in playback_ready_candidates:
                    continue
                buffer_reason = str((get_segment_buffer(state).get(candidate.name) or {}).get("buffer_reason") or "")
                if buffer_reason == "assistant_playback_window":
                    continue
                try:
                    mtime = float(candidate.stat().st_mtime)
                except OSError:
                    continue
                freshest_non_buffered_mtime = mtime if freshest_non_buffered_mtime is None else max(freshest_non_buffered_mtime, mtime)
            freshest_playback_ready_mtime: float | None = None
            for candidate in playback_ready_candidates:
                try:
                    mtime = float(candidate.stat().st_mtime)
                except OSError:
                    continue
                freshest_playback_ready_mtime = mtime if freshest_playback_ready_mtime is None else max(freshest_playback_ready_mtime, mtime)
            if freshest_non_buffered_mtime is None or freshest_playback_ready_mtime is None or freshest_non_buffered_mtime <= freshest_playback_ready_mtime:
                reverse = normalized_stage_hint not in {"delivery", "delivery_capture", "delivery_confirmation"}
                playback_ready_candidates.sort(key=lambda item: item.stat().st_mtime, reverse=reverse)
                ordered_candidates = playback_ready_candidates + [
                    candidate for candidate in ordered_candidates if candidate not in playback_ready_candidates
                ]
    if int(state.get("turn_index") or 0) == 0:
        buffered_before_accept = [
            candidate
            for candidate in ordered_candidates
            if str((get_segment_buffer(state).get(candidate.name) or {}).get("buffer_reason") or "") == "before_accept_window"
        ]
        remaining_candidates = [
            candidate
            for candidate in ordered_candidates
            if str((get_segment_buffer(state).get(candidate.name) or {}).get("buffer_reason") or "") != "before_accept_window"
        ]
        buffered_before_accept.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        post_answer_candidates = [
            candidate for candidate in remaining_candidates if is_post_answer_candidate(candidate, metadata)
        ]
        post_answer_directional = [c for c in post_answer_candidates if _match_dump_direction(c.name, effective_direction)]
        post_answer_directional = _order_first_turn_directional_candidates(post_answer_directional)
        post_answer_fallback = [c for c in post_answer_candidates if c not in post_answer_directional]
        
        pre_answer_or_unknown_candidates = [
            candidate for candidate in remaining_candidates if candidate not in post_answer_candidates
        ]
        pre_answer_directional = [
            c for c in pre_answer_or_unknown_candidates if _match_dump_direction(c.name, effective_direction)
        ]
        pre_answer_directional = _order_first_turn_directional_candidates(pre_answer_directional)
        pre_answer_fallback = [c for c in pre_answer_or_unknown_candidates if c not in pre_answer_directional]
        ordered_candidates = (
            post_answer_directional + post_answer_fallback + 
            buffered_before_accept + 
            pre_answer_directional + pre_answer_fallback
        )
    unique_candidates: list[Path] = []
    seen_candidates: set[Path] = set()
    for candidate in ordered_candidates:
        if candidate in seen_candidates:
            continue
        seen_candidates.add(candidate)
        unique_candidates.append(candidate)
    ordered_candidates = unique_candidates
    # #region debug-point B:discover-audio-dump
    if normalized_stage_hint in {"delivery", "delivery_capture", "delivery_confirmation"}:
        _dbg_report(
            "B",
            location="binotel_baresip_audio_worker.py:discover_audio_dump",
            msg="[DEBUG] discover_audio_dump candidates prepared",
            data={
                "turn_index": int(state.get("turn_index") or 0),
                "stage_hint": normalized_stage_hint,
                "preferred_direction": str(preferred_direction or ""),
                "effective_direction": effective_direction,
                "sort_desc": bool(sort_desc),
                "settle_seconds": float(settle_seconds),
                "candidates_count": len(ordered_candidates),
                "head": [
                    {
                        "name": c.name,
                        "mtime": float(safe_file_stat(c).get("mtime") or 0.0) if safe_file_stat(c) else None,
                        "size": int(safe_file_stat(c).get("size") or 0) if safe_file_stat(c) else None,
                        "buffer_reason": str((get_segment_buffer(state).get(c.name) or {}).get("buffer_reason") or "") or None,
                    }
                    for c in ordered_candidates[:6]
                ],
            },
        )
    # #endregion
    for candidate in ordered_candidates:
        buffer_reason = str((get_segment_buffer(state).get(candidate.name) or {}).get("buffer_reason") or "")
        if buffer_reason == "before_accept_window" and get_accept_audio_after_ts(metadata) is None:
            if not should_release_before_accept_window_buffer(state, metadata, candidate.name, now=now):
                continue
        retry_after = get_buffered_segment_retry_after(state, candidate.name)
        if (
            retry_after is not None
            and now < retry_after
            and not should_release_before_accept_window_buffer(state, metadata, candidate.name, now=now)
            and not should_release_assistant_playback_buffer(state, candidate.name, now=now)
        ):
            continue
        min_size_bytes = 1024
        is_rtp_chunk = _is_chunked_rtp_candidate(candidate)
        if is_rtp_chunk:
            min_size_bytes = RTP_CHUNK_MIN_SIZE_BYTES
        if is_stable_file(candidate, settle_seconds):
            try:
                candidate_stat = candidate.stat()
            except OSError:
                continue
            if candidate_stat.st_size >= min_size_bytes:
                # #region debug-point B:discover-selected
                if normalized_stage_hint in {"delivery", "delivery_capture", "delivery_confirmation"}:
                    _dbg_report(
                        "B",
                        location="binotel_baresip_audio_worker.py:discover_audio_dump:selected",
                        msg="[DEBUG] discover_audio_dump selected stable candidate",
                        data={
                            "turn_index": int(state.get("turn_index") or 0),
                            "stage_hint": normalized_stage_hint,
                            "selected": candidate.name,
                            "selected_stat": safe_file_stat(candidate),
                            "min_size_bytes": int(min_size_bytes),
                            "buffer_reason": str((get_segment_buffer(state).get(candidate.name) or {}).get("buffer_reason") or "")
                            or None,
                            "effective_direction": effective_direction,
                        },
                    )
                # #endregion
                return candidate, candidate.name
            if session_dir is not None and int(state.get("turn_index") or 0) == 0 and is_rtp_chunk:
                append_timeline_event(
                    session_dir,
                    "first_turn_rtp_candidate_too_small",
                    audio_dump=candidate.name,
                    token=candidate.name,
                    settle_seconds=settle_seconds,
                    min_size_bytes=min_size_bytes,
                    file_stat=safe_file_stat(candidate),
                    buffer_reason=buffer_reason or None,
                )
        if (
            _should_attempt_first_turn_growing_dump_snapshot(
                candidate=candidate,
                metadata=metadata,
                state=state,
                now=now,
                preferred_direction=effective_direction,
            )
            and not is_stable_file(candidate, settle_seconds)
        ):
            stat = safe_file_stat(candidate) or {}
            size = int(stat.get("size") or 0)
            token = f"{candidate.name}:growing:{size}"
            if token in processed_files:
                continue
            _store_first_turn_snapshot_state(state, candidate.name, size=size, ts=now)
            # #region debug-point A:growing-snapshot
            _dbg_report(
                "A",
                location="binotel_baresip_audio_worker.py:discover_audio_dump:growing",
                msg="[DEBUG] discover_audio_dump returns growing snapshot token",
                data={
                    "turn_index": int(state.get("turn_index") or 0),
                    "stage_hint": normalized_stage_hint,
                    "selected": candidate.name,
                    "token": token,
                    "selected_stat": stat,
                },
            )
            # #endregion
            return candidate, token
    return None


def discover_speaker_capture(
    speaker_capture_path: Path,
    *,
    processed_files: set[str],
    state: dict[str, Any],
    settle_seconds: float,
) -> tuple[Path, str] | None:
    if not is_stable_file(speaker_capture_path, settle_seconds):
        return None
    stat = speaker_capture_path.stat()
    if stat.st_size < 1024:
        return None
    token = f"{speaker_capture_path.name}:{stat.st_size}"
    if token in processed_files:
        return None
    retry_after = get_buffered_segment_retry_after(state, token)
    if retry_after is not None and time.time() < retry_after:
        return None
    return speaker_capture_path, token


def process_audio_dump(
    *,
    base_url: str,
    session_dir: Path,
    settle_seconds: float = 1.0,
    preferred_direction: str = "enc",
    forced_audio_dump: Path | None = None,
    force_release_pending_first_turn: bool = False,
) -> AudioWorkerArtifacts | None:
    metadata = load_session_metadata(session_dir)
    bootstrap = metadata["bootstrap"]
    session_id = bootstrap["session_id"]
    language = bootstrap.get("language") or "uk"
    stt_provider = (bootstrap.get("speech_config") or {}).get("stt_provider") or "deepgram"
    voice_id = (bootstrap.get("speech_config") or {}).get("tts_default_voice_id")
    voice_profile = (bootstrap.get("speech_config") or {}).get("tts_voice_profile")
    media_dir = session_dir / "media"
    playback_spool_dir = Path(metadata.get("playback_spool_dir") or (media_dir / "playback-spool"))
    latest_assistant_wav_path = Path(
        metadata.get("latest_assistant_wav") or (playback_spool_dir / "latest-assistant.wav")
    )
    dumps_dir = Path(metadata.get("baresip_dumps_dir") or (session_dir / "baresip-dumps"))
    speaker_capture_path = Path(metadata.get("speaker_capture_wav") or (session_dir / "speaker.wav"))
    media_dir.mkdir(parents=True, exist_ok=True)
    playback_spool_dir.mkdir(parents=True, exist_ok=True)

    state = load_worker_state(session_dir)
    if forced_audio_dump is None and _is_call_closed(session_dir):
        append_timeline_event(
            session_dir,
            "call_closed_skip_processing",
            call_closed_at=_load_call_closed_at(session_dir),
            turn_index=int(state.get("turn_index") or 0),
        )
        save_worker_state(session_dir, state)
        return None
    processed_files = expire_buffered_segments(
        session_dir=session_dir,
        state=state,
        metadata=metadata,
        processed_files={str(name) for name in state.get("processed_files") or []},
    )
    state["processed_files"] = sorted(processed_files)
    bridge_session = load_bridge_session_payload(session_id)
    stage_mode = resolve_worker_stage_mode(state, bridge_session)
    if stage_mode:
        state["stage_mode"] = stage_mode
    stage_hint = resolve_stage_hint_for_transcribe(state, bridge_session)
    processed_files = suppress_stale_playback_buffer_after_upsell_close(
        session_dir,
        state=state,
        processed_files=processed_files,
    )
    state["processed_files"] = sorted(processed_files)
    is_first_turn = int(state.get("turn_index") or 0) == 0
    first_turn_caller_side_direction = (
        _resolve_first_turn_preferred_direction(metadata, preferred_direction) if is_first_turn else ""
    )
    effective_settle_seconds = settle_seconds
    effective_preferred_direction = _resolve_first_turn_preferred_direction(metadata, preferred_direction)
    if effective_preferred_direction != preferred_direction:
        append_timeline_event(
            session_dir,
            "direction_override",
            from_direction=preferred_direction,
            to_direction=effective_preferred_direction,
            turn_index=int(state.get("turn_index") or 0),
            reason="dialout_sip_live_runtime",
        )
    selected_audio: tuple[Path, str] | None = None
    if forced_audio_dump is not None:
        selected_audio = (forced_audio_dump, forced_audio_dump.name)
    else:
        selected_audio = discover_audio_dump(
            dumps_dir,
            session_dir=session_dir,
            metadata=metadata,
            processed_files=processed_files,
            state=state,
            settle_seconds=effective_settle_seconds,
            preferred_direction=effective_preferred_direction,
            stage_hint=stage_hint,
        )
        if selected_audio is None:
            selected_audio = discover_speaker_capture(
                speaker_capture_path,
                processed_files=processed_files,
                state=state,
                settle_seconds=effective_settle_seconds,
            )
    if selected_audio is None:
        save_worker_state(session_dir, state)
        return None
    audio_dump, processed_token = selected_audio
    buffer_token = (
        audio_dump.name
        if processed_token.startswith(f"{audio_dump.name}:growing:")
        else processed_token
    )
    selected_stat_payload = safe_file_stat(audio_dump)
    selected_buffer_payload = get_segment_buffer(state).get(buffer_token) if buffer_token else None
    selected_buffer_reason = (
        str((selected_buffer_payload or {}).get("buffer_reason") or "") if isinstance(selected_buffer_payload, dict) else ""
    )
    append_timeline_event(
        session_dir,
        "snapshot_pickup",
        token=processed_token,
        audio_dump=audio_dump.name,
        forced=forced_audio_dump is not None,
        force_release_pending_first_turn=force_release_pending_first_turn,
        settle_seconds=settle_seconds,
        effective_settle_seconds=effective_settle_seconds,
        preferred_direction=preferred_direction,
        effective_preferred_direction=effective_preferred_direction,
        turn_index=int(state.get("turn_index") or 0),
        pending_first_turn_inputs=_load_pending_first_turn_inputs(state),
        file_stat=selected_stat_payload,
    )
    mark_segment_seen(session_dir=session_dir, state=state, token=processed_token, audio_dump=audio_dump)
    accept_audio_after_ts = get_accept_audio_after_ts(metadata)
    just_opened_provisional_window = False
    if metadata.get("await_call_established_for_audio") and accept_audio_after_ts is None:
        new_accept_ts = maybe_open_provisional_accept_window(
            session_dir=session_dir,
            metadata=metadata,
            audio_dump=audio_dump,
        )
        if new_accept_ts is not None:
            accept_audio_after_ts = new_accept_ts
            just_opened_provisional_window = True
    append_timeline_event(
        session_dir,
        "transcribe_dispatch_start",
        token=buffer_token,
        audio_dump=audio_dump.name,
        forced=forced_audio_dump is not None,
        force_release_pending_first_turn=force_release_pending_first_turn,
        turn_index=int(state.get("turn_index") or 0),
        accept_audio_after_ts=accept_audio_after_ts,
        just_opened_provisional_window=just_opened_provisional_window,
        assistant_playback_until_ts=get_assistant_playback_until_ts(state),
        file_stat=selected_stat_payload,
        buffer_reason=selected_buffer_reason or None,
        buffer_retry_after_ts=get_buffered_segment_retry_after(state, buffer_token) if buffer_token else None,
        buffer_expires_at=get_buffered_segment_expires_at(state, buffer_token) if buffer_token else None,
    )
    buffered_before_accept_window_ready = should_release_before_accept_window_buffer(
        state,
        metadata,
        buffer_token,
    )
    buffered_after_playback_window_ready = should_release_assistant_playback_buffer(state, buffer_token)
    is_first_turn = int(state.get("turn_index") or 0) == 0
    if (
        (
            metadata.get("await_call_established_for_audio")
            and accept_audio_after_ts is None
        )
        or (
            accept_audio_after_ts is not None
            and audio_dump.stat().st_mtime < accept_audio_after_ts
            and not (_is_dialout_sip_live_runtime(metadata) and is_first_turn and audio_dump.name.lower().startswith("dump-"))
            and not is_within_late_open_accept_margin(audio_dump, metadata)
            and not buffered_before_accept_window_ready
        )
    ):
        buffer_segment_for_retry(
            session_dir=session_dir,
            state=state,
            token=buffer_token,
            audio_dump=audio_dump,
            reason="before_accept_window",
            retry_after_ts=accept_audio_after_ts,
        )
        save_worker_state(session_dir, state)
        append_timeline_event(
            session_dir,
            "transcribe_dispatch_skipped",
            token=buffer_token,
            audio_dump=audio_dump.name,
            reason="before_accept_window",
            accept_audio_after_ts=accept_audio_after_ts,
            audio_mtime=audio_dump.stat().st_mtime,
            buffered_before_accept_window_ready=buffered_before_accept_window_ready,
            is_first_turn=is_first_turn,
        )
        append_timeline_event(
            session_dir,
            "dispatch_returned_without_stt",
            token=buffer_token,
            audio_dump=audio_dump.name,
            reason="before_accept_window",
        )
        append_turn_log(
            session_dir,
            {
                "audio_dump": audio_dump.name,
                "skipped": True,
                "stage": "before_accept_window",
            },
        )
        return None
    assistant_playback_until_ts = get_assistant_playback_until_ts(state)
    if (
        assistant_playback_until_ts is not None
        and assistant_playback_until_ts > time.time()
        and audio_dump.stat().st_mtime <= assistant_playback_until_ts
        and not buffered_after_playback_window_ready
    ):
        # #region debug-point A:playback-window-buffer
        _dbg_report(
            "A",
            location="binotel_baresip_audio_worker.py:playback-window-buffer",
            msg="[DEBUG] buffered segment in assistant_playback_window",
            data={
                "token": buffer_token,
                "audio_dump": audio_dump.name,
                "audio_mtime": float(audio_dump.stat().st_mtime),
                "audio_stat": safe_file_stat(audio_dump),
                "assistant_playback_until_ts": float(assistant_playback_until_ts),
                "turn_index": int(state.get('turn_index') or 0),
            },
        )
        # #endregion
        buffer_segment_for_retry(
            session_dir=session_dir,
            state=state,
            token=buffer_token,
            audio_dump=audio_dump,
            reason="assistant_playback_window",
            retry_after_ts=assistant_playback_until_ts,
        )
        save_worker_state(session_dir, state)
        append_timeline_event(
            session_dir,
            "transcribe_dispatch_skipped",
            token=buffer_token,
            audio_dump=audio_dump.name,
            reason="assistant_playback_window",
            assistant_playback_until_ts=assistant_playback_until_ts,
            audio_mtime=audio_dump.stat().st_mtime,
            buffered_after_playback_window_ready=buffered_after_playback_window_ready,
        )
        append_timeline_event(
            session_dir,
            "dispatch_returned_without_stt",
            token=buffer_token,
            audio_dump=audio_dump.name,
            reason="assistant_playback_window",
        )
        append_turn_log(
            session_dir,
            {
                "audio_dump": audio_dump.name,
                "skipped": True,
                "stage": "assistant_playback_window",
            },
        )
        return None
    current_buffer_payload = get_segment_buffer(state).get(buffer_token) if buffer_token else None
    allow_short_retry_buffering = not isinstance(current_buffer_payload, dict) or str(
        current_buffer_payload.get("buffer_reason") or ""
    ) in {"short_utterance_waiting", ""}
    allow_first_turn_failure_rebuffering = not isinstance(current_buffer_payload, dict) or str(
        current_buffer_payload.get("buffer_reason") or ""
    ) != "before_accept_window"
    release_segment_from_buffer(state, buffer_token)

    latency_instrumentation = latency_instrumentation_enabled()
    pending_turn_index = int(state.get("turn_index") or 0) + 1

    with httpx.Client(base_url=base_url, timeout=90.0) as api_client:
        client = BackendAudioWorkerClient(api_client)
        use_first_turn_buffer = should_buffer_first_turn_audio(state, bridge_session)
        default_stt_provider = normalize_stt_provider(stt_provider)
        primary_stt_provider = resolve_primary_stt_provider(
            bootstrap=bootstrap,
            state=state,
            bridge_session=bridge_session,
            stage_hint=stage_hint,
            default_provider=default_stt_provider,
        )
        fallback_stt_provider = resolve_stt_fallback_provider(
            requested_provider=primary_stt_provider,
            default_provider=default_stt_provider,
        )
        snapshot_audio_path: Path | None = None
        prefer_raw_rx_slice = (
            is_first_turn
            and first_turn_caller_side_direction == "dec"
            and _is_dialout_sip_live_runtime(metadata)
        )
        should_slice_first_turn_dump = (
            is_first_turn
            and accept_audio_after_ts is not None
            and _match_dump_direction(audio_dump.name, first_turn_caller_side_direction)
            and audio_dump.name.lower().startswith("dump-")
            and (
                prefer_raw_rx_slice
                or
                processed_token.startswith(f"{audio_dump.name}:growing:")
                or force_release_pending_first_turn
            )
        )
        if should_slice_first_turn_dump:
            dump_start_ts = parse_baresip_dump_start_ts(audio_dump.name)
            if dump_start_ts is not None:
                raw_start_seconds = (
                    float(accept_audio_after_ts)
                    - float(dump_start_ts)
                    - float(FIRST_TURN_GROWING_DUMP_SLICE_PRE_ROLL_SECONDS)
                )
                start_seconds = (
                    0.0
                    if raw_start_seconds < 0.0 or raw_start_seconds > 30.0
                    else max(0.0, raw_start_seconds)
                )
            else:
                start_seconds = 0.0
            snapshot_dir = media_dir / "first-turn-snapshots"
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            snapshot_audio_path = snapshot_dir / f"{audio_dump.stem}-slice-{int(time.time() * 1000)}.wav"
            temp_copy = snapshot_audio_path.with_suffix(".source.wav")
            try:
                shutil.copyfile(audio_dump, temp_copy)
                write_wav_slice(
                    temp_copy,
                    snapshot_audio_path,
                    start_seconds=start_seconds,
                    duration_seconds=FIRST_TURN_GROWING_DUMP_SLICE_DURATION_SECONDS,
                )
                try:
                    snapshot_duration_seconds = get_wav_duration_seconds(snapshot_audio_path)
                except Exception:
                    snapshot_duration_seconds = None
                append_timeline_event(
                    session_dir,
                    "first_turn_growing_dump_snapshot",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    snapshot_wav=str(snapshot_audio_path),
                    snapshot_stat=safe_file_stat(snapshot_audio_path),
                    snapshot_duration_seconds=snapshot_duration_seconds,
                    start_seconds=start_seconds,
                    duration_seconds=FIRST_TURN_GROWING_DUMP_SLICE_DURATION_SECONDS,
                    accept_audio_after_ts=float(accept_audio_after_ts),
                    dump_start_ts=dump_start_ts,
                    file_stat=safe_file_stat(audio_dump),
                )
                if not snapshot_audio_path.exists():
                    snapshot_audio_path = None
            except Exception as exc:
                append_timeline_event(
                    session_dir,
                    "first_turn_growing_dump_snapshot_failed",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    snapshot_wav=str(snapshot_audio_path),
                    start_seconds=start_seconds,
                    duration_seconds=FIRST_TURN_GROWING_DUMP_SLICE_DURATION_SECONDS,
                    accept_audio_after_ts=float(accept_audio_after_ts),
                    dump_start_ts=dump_start_ts,
                    file_stat=safe_file_stat(audio_dump),
                    error=str(exc),
                )
                snapshot_audio_path = None
            finally:
                try:
                    temp_copy.unlink(missing_ok=True)
                except OSError:
                    pass
        if should_slice_first_turn_dump and snapshot_audio_path is None and not prefer_raw_rx_slice:
            if force_release_pending_first_turn:
                append_timeline_event(
                    session_dir,
                    "transcribe_dispatch_skipped",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_snapshot_failed_pending_replay",
                    force_release_pending_first_turn=force_release_pending_first_turn,
                    accept_audio_after_ts=accept_audio_after_ts,
                    file_stat=safe_file_stat(audio_dump),
                )
                append_timeline_event(
                    session_dir,
                    "dispatch_returned_without_stt",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_snapshot_failed_pending_replay",
                )
                return None
            buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=buffer_token,
                audio_dump=audio_dump,
                reason="first_turn_snapshot_failed",
                retry_after_ts=time.time() + 0.75,
            )
            save_worker_state(session_dir, state)
            append_timeline_event(
                session_dir,
                "transcribe_dispatch_skipped",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="first_turn_snapshot_failed",
                force_release_pending_first_turn=force_release_pending_first_turn,
                accept_audio_after_ts=accept_audio_after_ts,
                file_stat=safe_file_stat(audio_dump),
            )
            append_timeline_event(
                session_dir,
                "dispatch_returned_without_stt",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="first_turn_snapshot_failed",
            )
            return None
        if should_slice_first_turn_dump and snapshot_audio_path is None and prefer_raw_rx_slice:
            if force_release_pending_first_turn:
                append_timeline_event(
                    session_dir,
                    "transcribe_dispatch_skipped",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_raw_rx_slice_failed_pending_replay",
                    force_release_pending_first_turn=force_release_pending_first_turn,
                    accept_audio_after_ts=accept_audio_after_ts,
                    file_stat=safe_file_stat(audio_dump),
                )
                append_timeline_event(
                    session_dir,
                    "dispatch_returned_without_stt",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_raw_rx_slice_failed_pending_replay",
                )
                return None
            append_timeline_event(
                session_dir,
                "first_turn_raw_rx_slice_fallback",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="slice_failed_using_full_dump",
                accept_audio_after_ts=accept_audio_after_ts,
                file_stat=safe_file_stat(audio_dump),
            )
        prepared_audio_input = snapshot_audio_path or audio_dump
        buffered_inputs, buffered_paths = build_first_turn_buffer_paths(
            state=state,
            session_dir=session_dir,
            dumps_dir=dumps_dir,
            current_audio_input=prepared_audio_input,
        )
        fast_confirmation_transcript = None
        if use_first_turn_buffer and len(buffered_paths) == 1:
            fast_confirmation_transcript = maybe_fast_accept_first_turn_confirmation_yes(
                client=client,
                session_dir=session_dir,
                token=processed_token,
                audio_dump=audio_dump,
                audio_path=prepared_audio_input,
                language=language,
                stage_hint=stage_hint,
                provider=build_transcribe_provider_override(primary_stt_provider),
            )
        should_hold_short_turn, total_buffered_seconds = should_buffer_short_first_turn_audio(
            state=state,
            buffered_paths=buffered_paths,
            stage_hint=stage_hint,
            allow_retry_buffering=allow_short_retry_buffering,
            primary_stt_provider=primary_stt_provider,
        )
        if force_release_pending_first_turn:
            should_hold_short_turn = False
        if use_first_turn_buffer and should_hold_short_turn and not fast_confirmation_transcript:
            state["processed_files"] = sorted(processed_files | {processed_token})
            state["pending_first_turn_inputs"] = buffered_inputs
            state.pop("pending_first_turn_files", None)
            save_worker_state(session_dir, state)
            append_timeline_event(
                session_dir,
                "first_turn_pending_added",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="short_utterance_waiting",
                pending_first_turn_inputs=buffered_inputs,
                total_buffered_seconds=total_buffered_seconds,
                buffered_count=len(buffered_paths),
                stage_hint=stage_hint or "",
                effective_settle_seconds=effective_settle_seconds,
                file_stat=safe_file_stat(audio_dump),
            )
            append_timeline_event(
                session_dir,
                "transcribe_dispatch_skipped",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="short_utterance_waiting",
                total_buffered_seconds=total_buffered_seconds,
                buffered_count=len(buffered_paths),
                stage_hint=stage_hint or "",
            )
            append_timeline_event(
                session_dir,
                "dispatch_returned_without_stt",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="short_utterance_waiting",
            )
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="buffered",
                reason="short_utterance_waiting",
                audio_mtime=audio_dump.stat().st_mtime,
                reached_stt=False,
                total_buffered_seconds=total_buffered_seconds,
                buffered_count=len(buffered_paths),
            )
            append_timeline_event(
                session_dir,
                "segment_buffered",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="short_utterance_waiting",
                total_buffered_seconds=total_buffered_seconds,
                buffered_count=len(buffered_paths),
            )
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "first_turn_short_utterance_buffered",
                    "total_buffered_seconds": total_buffered_seconds,
                    "buffered_count": len(buffered_paths),
                },
            )
            published_prompt = maybe_publish_stage_fallback(
                client=client,
                session_id=session_id,
                language=language,
                voice_id=voice_id,
                voice_profile=voice_profile,
                media_dir=media_dir,
                latest_assistant_wav_path=latest_assistant_wav_path,
                state=state,
                metadata=metadata,
                reason="short_utterance_waiting",
            )
            if not published_prompt:
                fallback_text = (
                    "Не расслышала. Повторите, пожалуйста, ещё раз одним коротким предложением."
                    if language == "ru"
                    else "Не розчула. Повторіть, будь ласка, ще раз одним коротким реченням."
                )
                next_turn_index = int(state.get("turn_index") or 0) + 1
                assistant_mp3_path = media_dir / f"assistant-turn-{next_turn_index:02d}.mp3"
                assistant_wav_path = media_dir / f"assistant-turn-{next_turn_index:02d}.wav"
                assistant_mp3_path.write_bytes(
                    client.synthesize(
                        text=fallback_text,
                        language=language,
                        voice_id=voice_id,
                        voice_profile=voice_profile,
                    )
                )
                convert_mp3_to_wav(assistant_mp3_path, assistant_wav_path)
                publish_latest_assistant_wav(
                    assistant_wav_path,
                    latest_assistant_wav_path,
                    tail_seconds=resolve_turn_playback_tail_seconds(metadata),
                    state=state,
                    allow_barge_in=bool(state.get("allow_barge_in") or metadata.get("allow_barge_in")),
                    session_dir=session_dir,
                    publish_source="fallback:short_utterance_waiting",
                    turn_index=next_turn_index,
                )
                update_assistant_playback_window(state, assistant_wav_path, source="fallback:short_utterance_waiting")
                state["turn_index"] = next_turn_index
                state["last_stage_fallback_reason"] = "short_utterance_waiting"
                state["last_stage_fallback_published_at"] = time.time()
                append_turn_log(
                    session_dir,
                    {
                        "turn_index": next_turn_index,
                        "fallback": True,
                        "reason": "short_utterance_waiting",
                        "assistant_reply": fallback_text,
                        "assistant_mp3": str(assistant_mp3_path),
                        "assistant_wav": str(assistant_wav_path),
                    },
                )
            if int(state.get("turn_index") or 0) == 0:
                state["turn_index"] = 1
            save_worker_state(session_dir, state)
            return None
        transcription_audio_path = prepared_audio_input
        selected_raw_rx_dump: Path | None = None
        if (
            is_first_turn
            and use_first_turn_buffer
            and len(buffered_paths) >= 2
            and snapshot_audio_path is None
            and first_turn_caller_side_direction == "dec"
            and _is_dialout_sip_live_runtime(metadata)
        ):
            raw_rx_candidates = [
                path
                for path in buffered_paths
                if _match_dump_direction(path.name, "dec") and path.name.lower().startswith("dump-")
            ]
            if raw_rx_candidates:
                selected_raw_rx_dump = max(raw_rx_candidates, key=lambda p: p.stat().st_mtime)
                transcription_audio_path = selected_raw_rx_dump
                append_timeline_event(
                    session_dir,
                    "first_turn_raw_rx_dump_selected",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    audio_path=str(transcription_audio_path),
                    audio_path_stat=safe_file_stat(transcription_audio_path),
                    buffered_first_turn_inputs=buffered_inputs,
                    buffered_count=len(buffered_paths),
                    reason="bypass_aggregated_first_turn_buffer",
                )
        if (
            use_first_turn_buffer
            and len(buffered_paths) >= 2
            and snapshot_audio_path is None
            and selected_raw_rx_dump is None
            and not (prefer_raw_rx_slice and snapshot_audio_path is not None)
        ):
            transcription_audio_path = media_dir / "first-turn-buffer.wav"
            buffer_artifact = combine_wav_segments(
                buffered_paths,
                transcription_audio_path,
                min_required_segments=2,
            )
            if not bool(buffer_artifact.get("succeeded")):
                state["processed_files"] = sorted(processed_files | {processed_token})
                state["pending_first_turn_inputs"] = buffered_inputs
                state.pop("pending_first_turn_files", None)
                save_worker_state(session_dir, state)
                append_timeline_event(
                    session_dir,
                    "first_turn_buffer_assembly_deferred",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason=str(buffer_artifact.get("reason") or "unknown"),
                    buffer_artifact=buffer_artifact,
                    buffered_first_turn_inputs=buffered_inputs,
                    buffered_count=len(buffered_paths),
                    stage_hint=stage_hint or "",
                )
                append_timeline_event(
                    session_dir,
                    "transcribe_dispatch_skipped",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_buffer_assembly_deferred",
                    buffered_first_turn_inputs=buffered_inputs,
                    buffered_count=len(buffered_paths),
                    stage_hint=stage_hint or "",
                )
                append_timeline_event(
                    session_dir,
                    "dispatch_returned_without_stt",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_buffer_assembly_deferred",
                )
                append_segment_event(
                    session_dir,
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    status="buffered",
                    reason="first_turn_buffer_assembly_deferred",
                    audio_mtime=audio_dump.stat().st_mtime,
                    reached_stt=False,
                    buffered_count=len(buffered_paths),
                )
                return None
            append_timeline_event(
                session_dir,
                "first_turn_buffer_assembled",
                token=processed_token,
                audio_dump=audio_dump.name,
                audio_path=str(transcription_audio_path),
                audio_path_stat=safe_file_stat(transcription_audio_path),
                buffer_artifact=buffer_artifact,
                buffered_first_turn_inputs=buffered_inputs,
                buffered_count=len(buffered_paths),
                stage_hint=stage_hint or "",
            )
        if use_first_turn_buffer and len(buffered_paths) >= 2 and prefer_raw_rx_slice and snapshot_audio_path is not None:
            append_timeline_event(
                session_dir,
                "first_turn_raw_rx_slice_selected",
                token=processed_token,
                audio_dump=audio_dump.name,
                audio_path=str(transcription_audio_path),
                audio_path_stat=safe_file_stat(transcription_audio_path),
                buffered_first_turn_inputs=buffered_inputs,
                buffered_count=len(buffered_paths),
            )

        pending_delivery_inputs = _load_pending_delivery_capture_inputs(state)
        if (
            pending_delivery_inputs
            and not is_first_turn
            and str(stage_hint or "").strip().lower() == "delivery_capture"
            and _delivery_capture_context_expects_pickup_machine_digits(bridge_session)
        ):
            started_at = 0.0
            try:
                started_at = float(state.get("pending_delivery_capture_started_at") or 0.0)
            except (TypeError, ValueError):
                started_at = 0.0
            if started_at > 0 and (time.time() - started_at) > DELIVERY_CAPTURE_DIGIT_BUFFER_TTL_SECONDS:
                clear_pending_delivery_capture_inputs(state)
            else:
                delivery_inputs, delivery_paths = build_delivery_capture_buffer_paths(
                    state=state,
                    session_dir=session_dir,
                    dumps_dir=dumps_dir,
                    current_audio_input=prepared_audio_input,
                )
                delivery_paths = delivery_paths[-DELIVERY_CAPTURE_DIGIT_BUFFER_MAX_FILES:]
                if len(delivery_paths) >= 2:
                    buffered_audio_path = media_dir / "delivery-capture-buffer.wav"
                    buffer_artifact = combine_wav_segments(
                        delivery_paths,
                        buffered_audio_path,
                        min_required_segments=2,
                    )
                    if bool(buffer_artifact.get("succeeded")):
                        transcription_audio_path = buffered_audio_path
                        append_timeline_event(
                            session_dir,
                            "delivery_capture_buffer_used",
                            token=processed_token,
                            audio_dump=audio_dump.name,
                            buffered_delivery_inputs=delivery_inputs,
                            buffered_count=len(delivery_paths),
                            audio_path=str(transcription_audio_path),
                            stage_hint=stage_hint or "",
                        )
        transcript: str | None = fast_confirmation_transcript
        effective_stt_provider = primary_stt_provider
        stt_provider_fallback_from: str | None = None
        if transcript is not None:
            append_timeline_event(
                session_dir,
                "about_to_call_fast_path",
                token=processed_token,
                audio_dump=audio_dump.name,
                stage_hint=stage_hint or "",
                fast_path="short_confirmation_best_effort",
                transcript=transcript,
            )
            first_partial_at = time.time()
            if latency_instrumentation:
                record_runtime_audio_timing(
                    session_dir,
                    event_type="first_partial",
                    ts=first_partial_at,
                    turn_index=pending_turn_index,
                    audio_dump=audio_dump.name,
                    token=processed_token,
                    transcript=transcript,
                    stage_hint=stage_hint or "",
                )
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="transcribed",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=True,
            )
            append_timeline_event(
                session_dir,
                "segment_transcribed",
                token=processed_token,
                audio_dump=audio_dump.name,
                transcript=transcript,
                fast_path="short_confirmation_best_effort",
            )
            append_timeline_event(
                session_dir,
                "transcribe_dispatch_end",
                token=processed_token,
                audio_dump=audio_dump.name,
                dispatched=False,
                reason="fast_confirmation_transcript",
                stage_hint=stage_hint or "",
            )
            append_timeline_event(
                session_dir,
                "dispatch_returned_without_stt",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason="fast_confirmation_transcript",
            )
        else:
            try:
                append_timeline_event(
                    session_dir,
                    "about_to_call_transcribe_with_provider_failover",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    stage_hint=stage_hint or "",
                    requested_provider=primary_stt_provider,
                    fallback_provider=fallback_stt_provider,
                    audio_path=str(transcription_audio_path),
                    audio_path_stat=safe_file_stat(transcription_audio_path),
                )
                transcription, effective_stt_provider, stt_provider_fallback_from = transcribe_with_provider_failover(
                    client=client,
                    session_dir=session_dir,
                    token=processed_token,
                    audio_dump=audio_dump,
                    audio_path=transcription_audio_path,
                    language=language,
                    stage_hint=stage_hint,
                    requested_provider=primary_stt_provider,
                    fallback_provider=fallback_stt_provider,
                )
                append_timeline_event(
                    session_dir,
                    "transcribe_dispatch_end",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    dispatched=True,
                    requested_provider=primary_stt_provider,
                    fallback_provider=fallback_stt_provider,
                    effective_provider=effective_stt_provider,
                    fallback_from=stt_provider_fallback_from,
                    audio_path=str(transcription_audio_path),
                    audio_path_stat=safe_file_stat(transcription_audio_path),
                    stage_hint=stage_hint or "",
                )
                transcript = str(transcription["transcript"]).strip()
                if transcript and str(stage_hint or "").strip().lower() == "delivery_capture":
                    if _load_pending_delivery_capture_inputs(state):
                        clear_pending_delivery_capture_inputs(state)
                first_partial_at = time.time()
                if latency_instrumentation:
                    record_runtime_audio_timing(
                        session_dir,
                        event_type="first_partial",
                        ts=first_partial_at,
                        turn_index=pending_turn_index,
                        audio_dump=audio_dump.name,
                        token=processed_token,
                        transcript=transcript,
                        stage_hint=stage_hint or "",
                    )
                latest_confirmation_audio_path = buffered_paths[-1] if buffered_paths else audio_dump
                rescued_transcript = maybe_rescue_first_turn_confirmation_ambiguity(
                    client=client,
                    primary_transcript=transcript,
                    latest_audio_path=latest_confirmation_audio_path,
                    language=language,
                    stage_hint=stage_hint,
                    media_dir=media_dir,
                    provider=build_transcribe_provider_override(effective_stt_provider),
                )
                if rescued_transcript != transcript:
                    append_timeline_event(
                        session_dir,
                        "segment_transcript_rescued",
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        original_transcript=transcript,
                        rescued_transcript=rescued_transcript,
                    )
                    transcript = rescued_transcript
                    if latency_instrumentation:
                        record_runtime_audio_timing(
                            session_dir,
                            event_type="first_partial",
                            ts=time.time(),
                            turn_index=pending_turn_index,
                            audio_dump=audio_dump.name,
                            token=processed_token,
                            transcript=transcript,
                            stage_hint=stage_hint or "",
                            source="rescue_update",
                        )
                append_segment_event(
                    session_dir,
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    status="transcribed",
                    audio_mtime=audio_dump.stat().st_mtime,
                    transcript=transcript,
                    reached_stt=True,
                    stt_provider=str(transcription.get("provider") or effective_stt_provider),
                    stt_provider_requested=primary_stt_provider,
                    stt_provider_fallback_from=stt_provider_fallback_from,
                    first_partial_latency_ms=transcription.get("first_partial_latency_ms"),
                    first_committed_latency_ms=transcription.get("first_committed_latency_ms"),
                    final_transcript_latency_ms=transcription.get("final_transcript_latency_ms"),
                )
                append_timeline_event(
                    session_dir,
                    "segment_transcribed",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    transcript=transcript,
                    stt_provider=str(transcription.get("provider") or effective_stt_provider),
                    stt_provider_requested=primary_stt_provider,
                    stt_provider_fallback_from=stt_provider_fallback_from,
                    first_partial_latency_ms=transcription.get("first_partial_latency_ms"),
                    first_committed_latency_ms=transcription.get("first_committed_latency_ms"),
                    final_transcript_latency_ms=transcription.get("final_transcript_latency_ms"),
                )
            except Exception as exc:
                status_code, detail = _extract_http_error(exc)
                append_timeline_event(
                    session_dir,
                    "transcribe_dispatch_end",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    dispatched=False,
                    requested_provider=primary_stt_provider,
                    fallback_provider=fallback_stt_provider,
                    status_code=status_code,
                    error=detail,
                    audio_path=str(transcription_audio_path),
                    audio_path_stat=safe_file_stat(transcription_audio_path),
                    stage_hint=stage_hint or "",
                )
                if status_code != 422:
                    raise
                rescued_transcript = maybe_rescue_first_turn_confirmation_transcribe_failure(
                    client=client,
                    audio_path=transcription_audio_path,
                    language=language,
                    stage_hint=stage_hint,
                    detail=detail,
                    media_dir=media_dir,
                    provider=resolve_first_turn_failure_rescue_provider(
                        primary_provider=primary_stt_provider,
                        fallback_provider=fallback_stt_provider,
                    ),
                )
                rescued_provider = fallback_stt_provider or primary_stt_provider
                rescued_fallback_from = None
                if not rescued_transcript:
                    rescued_transcript = maybe_rescue_followup_short_confirmation_transcribe_failure(
                        client=client,
                        audio_path=transcription_audio_path,
                        language=language,
                        stage_hint=stage_hint,
                        detail=detail,
                        media_dir=media_dir,
                        provider=build_transcribe_provider_override(primary_stt_provider),
                    )
                    if rescued_transcript:
                        rescued_provider = primary_stt_provider
                        rescued_fallback_from = None
                if not rescued_transcript:
                    rescued_transcript, rescued_provider, rescued_fallback_from = maybe_rescue_delivery_capture_transcribe_failure(
                        client=client,
                        session_dir=session_dir,
                        token=processed_token,
                        audio_dump=audio_dump,
                        audio_path=transcription_audio_path,
                        language=language,
                        stage_hint=stage_hint,
                        detail=detail,
                        requested_provider=primary_stt_provider,
                        fallback_provider=fallback_stt_provider,
                    )
                if rescued_transcript:
                    transcript = rescued_transcript
                    effective_stt_provider = normalize_stt_provider(rescued_provider or effective_stt_provider)
                    stt_provider_fallback_from = rescued_fallback_from
                    first_partial_at = time.time()
                    if latency_instrumentation:
                        record_runtime_audio_timing(
                            session_dir,
                            event_type="first_partial",
                            ts=first_partial_at,
                            turn_index=pending_turn_index,
                            audio_dump=audio_dump.name,
                            token=processed_token,
                            transcript=transcript,
                            stage_hint=stage_hint or "",
                            source="transcribe_rescue",
                        )
                    append_segment_event(
                        session_dir,
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        status="transcribed",
                        audio_mtime=audio_dump.stat().st_mtime,
                        transcript=transcript,
                        reached_stt=True,
                        accepted_by_policy=True,
                        stt_provider=effective_stt_provider,
                        stt_provider_requested=primary_stt_provider,
                        stt_provider_fallback_from=stt_provider_fallback_from,
                    )
                    append_timeline_event(
                        session_dir,
                        "segment_transcribe_rescued",
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        reason=detail,
                        rescued_transcript=transcript,
                        stt_provider=effective_stt_provider,
                        stt_provider_requested=primary_stt_provider,
                        stt_provider_fallback_from=stt_provider_fallback_from,
                    )
                else:
                    state["processed_files"] = sorted(processed_files | {processed_token})
                    release_segment_tokens(state, {processed_token})
                    if should_buffer_delivery_capture_digit_chunk(
                        state=state,
                        bridge_session=bridge_session,
                        stage_hint=stage_hint,
                        detail=detail,
                        audio_path=transcription_audio_path,
                    ):
                        delivery_inputs, _ = build_delivery_capture_buffer_paths(
                            state=state,
                            session_dir=session_dir,
                            dumps_dir=dumps_dir,
                            current_audio_input=prepared_audio_input,
                        )
                        delivery_inputs = delivery_inputs[-DELIVERY_CAPTURE_DIGIT_BUFFER_MAX_FILES:]
                        state["pending_delivery_capture_inputs"] = delivery_inputs
                        if not state.get("pending_delivery_capture_started_at"):
                            state["pending_delivery_capture_started_at"] = time.time()
                        save_worker_state(session_dir, state)
                        append_timeline_event(
                            session_dir,
                            "delivery_capture_digit_buffered",
                            token=processed_token,
                            audio_dump=audio_dump.name,
                            pending_delivery_capture_inputs=delivery_inputs,
                            buffered_count=len(delivery_inputs),
                            stage_hint=stage_hint or "",
                            error=detail,
                        )
                        append_segment_event(
                            session_dir,
                            token=processed_token,
                            audio_dump=audio_dump.name,
                            status="buffered",
                            reason="delivery_capture_digit_buffering",
                            audio_mtime=audio_dump.stat().st_mtime,
                            reached_stt=True,
                            stt_provider=primary_stt_provider,
                            stt_provider_fallback=fallback_stt_provider,
                        )
                        append_turn_log(
                            session_dir,
                            {
                                "audio_dump": audio_dump.name,
                                "skipped": True,
                                "stage": "delivery_capture_digit_buffered",
                                "error": detail,
                                "buffered_count": len(delivery_inputs),
                            },
                        )
                        return None
                    force_first_turn_fallback = should_force_first_turn_stage_fallback(
                        state,
                        buffered_paths,
                        detail=detail,
                    )
                    append_segment_event(
                        session_dir,
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        status="transcribe_failed",
                        reason=detail,
                        audio_mtime=audio_dump.stat().st_mtime,
                        reached_stt=False,
                        stt_provider=primary_stt_provider,
                        stt_provider_fallback=fallback_stt_provider,
                    )
                    append_timeline_event(
                        session_dir,
                        "segment_transcribe_failed",
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        reason=detail,
                        stt_provider=primary_stt_provider,
                        stt_provider_fallback=fallback_stt_provider,
                    )
                    allow_released_before_accept_rebuffering = should_rebuffer_released_before_accept_first_turn_failure(
                        state=state,
                        current_buffer_payload=current_buffer_payload,
                        stage_hint=stage_hint,
                        detail=detail,
                    )
                    if allow_released_before_accept_rebuffering:
                        other_unprocessed_dumps = [
                            candidate
                            for candidate in dumps_dir.glob("*.wav")
                            if candidate.name not in processed_files and candidate.name != audio_dump.name
                        ]
                        if not other_unprocessed_dumps:
                            allow_released_before_accept_rebuffering = False
                    allow_first_turn_failure_rebuffering_now = (
                        allow_first_turn_failure_rebuffering or allow_released_before_accept_rebuffering
                    )
                    if should_ignore_released_before_accept_first_turn_failure(
                        state=state,
                        current_buffer_payload=current_buffer_payload,
                        stage_hint=stage_hint,
                        detail=detail,
                    ):
                        state.pop("first_turn_failure_count", None)
                        state.pop("consecutive_input_failure_count", None)
                        clear_pending_first_turn_inputs(state)
                        save_worker_state(session_dir, state)
                        append_turn_log(
                            session_dir,
                            {
                                "audio_dump": audio_dump.name,
                                "skipped": True,
                                "stage": "first_turn_noise_ignored",
                                "error": detail,
                            },
                        )
                        return None
                    if not force_first_turn_fallback and should_extend_first_turn_buffer(
                        state=state,
                        use_first_turn_buffer=use_first_turn_buffer,
                        buffered_paths=buffered_paths,
                        allow_rebuffering=allow_first_turn_failure_rebuffering_now,
                    ):
                        state["pending_first_turn_inputs"] = buffered_inputs
                        state.pop("pending_first_turn_files", None)
                        state["first_turn_failure_count"] = int(state.get("first_turn_failure_count") or 0) + 1
                        log_stage = "first_turn_buffered"
                        if (
                            allow_first_turn_failure_rebuffering_now
                            and is_within_first_turn_grace_window(state, metadata, audio_dump)
                            and should_use_first_turn_grace(detail)
                        ):
                            log_stage = "first_turn_grace_buffered"
                        save_worker_state(session_dir, state)
                        append_timeline_event(
                            session_dir,
                            "first_turn_pending_added",
                            token=processed_token,
                            audio_dump=audio_dump.name,
                            reason="transcribe_failed",
                            pending_first_turn_inputs=buffered_inputs,
                            error=detail,
                            log_stage=log_stage,
                            first_turn_failure_count=state.get("first_turn_failure_count"),
                            stage_hint=stage_hint or "",
                            file_stat=safe_file_stat(audio_dump),
                        )
                        append_turn_log(
                            session_dir,
                            {
                                "audio_dump": audio_dump.name,
                                "skipped": True,
                                "stage": log_stage,
                                "error": detail,
                            },
                        )
                        return None
                    if (
                        allow_first_turn_failure_rebuffering_now
                        and is_within_first_turn_grace_window(state, metadata, audio_dump)
                        and should_use_first_turn_grace(detail)
                    ):
                        state["first_turn_failure_count"] = int(state.get("first_turn_failure_count") or 0) + 1
                        save_worker_state(session_dir, state)
                        append_turn_log(
                            session_dir,
                            {
                                "audio_dump": audio_dump.name,
                                "skipped": True,
                                "stage": "first_turn_grace_window",
                                "error": detail,
                            },
                        )
                        return None
                    if (
                        allow_first_turn_failure_rebuffering_now
                        and not force_first_turn_fallback
                        and should_defer_first_turn_fallback(state, bridge_session)
                    ):
                        save_worker_state(session_dir, state)
                        append_turn_log(
                            session_dir,
                            {
                                "audio_dump": audio_dump.name,
                                "skipped": True,
                                "stage": "first_turn_transcribe_deferred",
                                "error": detail,
                            },
                        )
                        return None
                    if should_defer_generic_fallback(state, bridge_session):
                        save_worker_state(session_dir, state)
                        append_turn_log(
                            session_dir,
                            {
                                "audio_dump": audio_dump.name,
                                "skipped": True,
                                "stage": "input_failure_deferred",
                                "error": detail,
                            },
                        )
                        return None
                    maybe_publish_stage_fallback(
                        client=client,
                        session_id=session_id,
                        language=language,
                        voice_id=voice_id,
                        voice_profile=voice_profile,
                        media_dir=media_dir,
                        latest_assistant_wav_path=latest_assistant_wav_path,
                        state=state,
                        metadata=metadata,
                        reason=f"transcribe:{detail}",
                    )
                    state.pop("first_turn_failure_count", None)
                    state.pop("consecutive_input_failure_count", None)
                    clear_pending_first_turn_inputs(state)
                    save_worker_state(session_dir, state)
                    append_turn_log(
                        session_dir,
                        {
                            "audio_dump": audio_dump.name,
                            "skipped": True,
                            "stage": "transcribe",
                            "error": detail,
                        },
                    )
                    return None
        assert transcript is not None
        transcript = normalize_transcript_text(transcript, language)
        transcript = maybe_normalize_delivery_capture_spoken_digits(
            transcript,
            language,
            bridge_session=bridge_session,
            stage_hint=stage_hint,
        )
        maybe_update_first_turn_best_transcript(
            state=state,
            transcript=transcript,
            stage_hint=stage_hint,
            audio_dump_name=audio_dump.name,
            session_dir=session_dir,
            token=processed_token,
        )
        if looks_like_opening_echo(transcript, metadata, state):
            now = time.time()
            cooldown_seconds = 0.75
            state["opening_echo_cooldown_until_ts"] = max(
                float(state.get("opening_echo_cooldown_until_ts") or 0.0),
                now + cooldown_seconds,
            )
            stat_payload = safe_file_stat(audio_dump) or {}
            _store_first_turn_snapshot_state(
                state,
                audio_dump.name,
                size=int(stat_payload.get("size") or 0),
                ts=now,
            )
            state["processed_files"] = sorted(processed_files | {processed_token})
            clear_pending_first_turn_inputs(state)
            save_worker_state(session_dir, state)
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="ignored",
                reason="opening_echo",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
            )
            append_timeline_event(
                session_dir,
                "opening_echo_ignored",
                token=processed_token,
                audio_dump=audio_dump.name,
                transcript=transcript,
                cooldown_seconds=cooldown_seconds,
                cooldown_until_ts=state.get("opening_echo_cooldown_until_ts"),
                file_stat=stat_payload,
            )
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "assistant_echo",
                    "transcript": transcript,
                },
            )
            return None
        final_transcript_at = time.time()
        if latency_instrumentation:
            record_runtime_audio_timing(
                session_dir,
                event_type="final_transcript",
                ts=final_transcript_at,
                turn_index=pending_turn_index,
                audio_dump=audio_dump.name,
                token=processed_token,
                transcript=transcript,
                stage_hint=stage_hint or "",
            )
        if forced_audio_dump is None and _is_call_closed(session_dir, now=final_transcript_at):
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="ignored",
                reason="after_call_closed",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
            )
            append_timeline_event(
                session_dir,
                "segment_ignored_after_call_closed",
                token=processed_token,
                audio_dump=audio_dump.name,
                call_closed_at=_load_call_closed_at(session_dir),
                ts=final_transcript_at,
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "after_call_closed",
                    "transcript": transcript,
                },
            )
            return None
        transcript_validation_error = validate_transcript_text(
            transcript,
            language,
            stage_hint=stage_hint,
        )
        if not transcript_validation_error and is_unsafe_first_turn_greeting_or_listening_ack(
            transcript=transcript,
            stage_hint=stage_hint,
            provider=effective_stt_provider,
            state=state,
        ):
            transcript_validation_error = FIRST_TURN_ACK_ONLY_VALIDATION_ERROR
            append_timeline_event(
                session_dir,
                "first_turn_unsafe_ack_detected",
                token=processed_token,
                audio_dump=audio_dump.name,
                transcript=transcript,
                stage_hint=stage_hint or "",
                provider=effective_stt_provider,
            )
        if (
            not transcript_validation_error
            and str(stage_hint or "").strip().lower() == "order_confirmation"
            and normalize_stt_provider(effective_stt_provider) == "elevenlabs_realtime"
            and normalize_stt_provider(fallback_stt_provider) == "deepgram"
        ):
            cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", (transcript or "").lower())
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
            if cleaned and ("слушаю" in cleaned or "слухаю" in cleaned):
                if re.match(r"^(?:так|да|угу|ага)\b", cleaned) and not TRANSCRIPT_HELPER._looks_like_explicit_order_yes(cleaned):
                    transcript_validation_error = "Transcript looks like a mixed listening ack."
        if transcript_validation_error == FIRST_TURN_ACK_ONLY_VALIDATION_ERROR:
            rescued_ack_tail = maybe_rescue_first_turn_confirmation_ack_tail(
                client=client,
                audio_path=transcription_audio_path,
                language=language,
                stage_hint=stage_hint,
                media_dir=media_dir,
                provider=build_transcribe_provider_override(effective_stt_provider),
            )
            if rescued_ack_tail:
                transcript = rescued_ack_tail
                transcript_validation_error = None
                if latency_instrumentation:
                    record_runtime_audio_timing(
                        session_dir,
                        event_type="final_transcript",
                        ts=time.time(),
                        turn_index=pending_turn_index,
                        audio_dump=audio_dump.name,
                        token=processed_token,
                        transcript=transcript,
                        stage_hint=stage_hint or "",
                        source="ack_tail_rescue",
                    )
                append_timeline_event(
                    session_dir,
                    "segment_ack_tail_rescued",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    rescued_transcript=transcript,
                    stt_provider=effective_stt_provider,
                )
        if (
            (not transcript_validation_error or transcript_validation_error == FIRST_TURN_ACK_ONLY_VALIDATION_ERROR)
            and str(stage_hint or "").strip().lower() == "order_confirmation"
            and normalize_stt_provider(effective_stt_provider) == "elevenlabs_realtime"
            and _looks_like_mixed_weak_yes_and_listening_ack(transcript)
        ):
            transcript_validation_error = "mixed_ack_requires_validation_fallback"
        if (
            transcript_validation_error
            and fallback_stt_provider
            and effective_stt_provider != fallback_stt_provider
            and not (
                transcript_validation_error == FIRST_TURN_ACK_ONLY_VALIDATION_ERROR
                and normalize_stt_provider(effective_stt_provider) == "elevenlabs_realtime"
                and normalize_stt_provider(fallback_stt_provider) == "deepgram"
                and str(stage_hint or "").strip().lower() == "order_confirmation"
            )
        ):
            validation_requested_provider = effective_stt_provider
            append_timeline_event(
                session_dir,
                "segment_validation_provider_fallback_requested",
                token=processed_token,
                audio_dump=audio_dump.name,
                requested_provider=validation_requested_provider,
                fallback_provider=fallback_stt_provider,
                reason=transcript_validation_error,
                transcript=transcript,
            )
            try:
                fallback_transcription, fallback_effective_provider, validation_fallback_from = transcribe_with_provider_failover(
                    client=client,
                    session_dir=session_dir,
                    token=processed_token,
                    audio_dump=audio_dump,
                    audio_path=transcription_audio_path,
                    language=language,
                    stage_hint=stage_hint,
                    requested_provider=fallback_stt_provider,
                    fallback_provider=None,
                )
                fallback_transcript = str(fallback_transcription["transcript"]).strip()
                latest_confirmation_audio_path = buffered_paths[-1] if buffered_paths else audio_dump
                fallback_transcript = maybe_rescue_first_turn_confirmation_ambiguity(
                    client=client,
                    primary_transcript=fallback_transcript,
                    latest_audio_path=latest_confirmation_audio_path,
                    language=language,
                    stage_hint=stage_hint,
                    media_dir=media_dir,
                    provider=build_transcribe_provider_override(fallback_effective_provider),
                )
                fallback_transcript = normalize_transcript_text(fallback_transcript, language)
                fallback_transcript = maybe_normalize_delivery_capture_spoken_digits(
                    fallback_transcript,
                    language,
                    bridge_session=bridge_session,
                    stage_hint=stage_hint,
                )
                fallback_validation_error = validate_transcript_text(
                    fallback_transcript,
                    language,
                    stage_hint=stage_hint,
                )
                if not fallback_validation_error and is_unsafe_first_turn_greeting_or_listening_ack(
                    transcript=fallback_transcript,
                    stage_hint=stage_hint,
                    provider=fallback_effective_provider,
                    state=state,
                ):
                    fallback_validation_error = FIRST_TURN_ACK_ONLY_VALIDATION_ERROR
                if not fallback_validation_error:
                    transcript = fallback_transcript
                    transcription = fallback_transcription
                    effective_stt_provider = fallback_effective_provider
                    stt_provider_fallback_from = validation_fallback_from or validation_requested_provider
                    transcript_validation_error = None
                    if latency_instrumentation:
                        record_runtime_audio_timing(
                            session_dir,
                            event_type="final_transcript",
                            ts=time.time(),
                            turn_index=pending_turn_index,
                            audio_dump=audio_dump.name,
                            token=processed_token,
                            transcript=transcript,
                            stage_hint=stage_hint or "",
                            source="validation_fallback",
                        )
                    append_timeline_event(
                        session_dir,
                        "segment_validation_provider_fallback_succeeded",
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        requested_provider=validation_requested_provider,
                        fallback_provider=fallback_effective_provider,
                        transcript=transcript,
                    )
                else:
                    append_timeline_event(
                        session_dir,
                        "segment_validation_provider_fallback_rejected",
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        requested_provider=validation_requested_provider,
                        fallback_provider=fallback_effective_provider,
                        transcript=fallback_transcript,
                        reason=fallback_validation_error,
                    )
            except Exception as fallback_exc:
                fallback_status_code, fallback_detail = _extract_http_error(fallback_exc)
                append_timeline_event(
                    session_dir,
                    "segment_validation_provider_fallback_failed",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    requested_provider=validation_requested_provider,
                    fallback_provider=fallback_stt_provider,
                    status_code=fallback_status_code,
                    reason=fallback_detail,
                )
        if transcript_validation_error:
            if transcript_validation_error == FIRST_TURN_ACK_ONLY_VALIDATION_ERROR and should_soft_retry_first_turn_greeting_ack(
                transcript=transcript,
                stage_hint=stage_hint,
                provider=effective_stt_provider,
                state=state,
                audio_path=transcription_audio_path,
            ):
                maybe_update_first_turn_best_transcript(
                    state=state,
                    transcript=transcript,
                    stage_hint=stage_hint,
                    audio_dump_name=audio_dump.name,
                    session_dir=session_dir,
                    token=processed_token,
                )
                greeting_retry_count = int(state.get("first_turn_greeting_soft_retry_count") or 0)
                if greeting_retry_count >= 1:
                    state["processed_files"] = sorted(processed_files | {processed_token})
                    save_worker_state(session_dir, state)
                    append_segment_event(
                        session_dir,
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        status="ignored",
                        reason="first_turn_greeting_soft_retry_exhausted",
                        audio_mtime=audio_dump.stat().st_mtime,
                        transcript=transcript,
                        reached_stt=True,
                    )
                    append_timeline_event(
                        session_dir,
                        "segment_ignored_first_turn_greeting_soft_retry_exhausted",
                        token=processed_token,
                        audio_dump=audio_dump.name,
                        transcript=transcript,
                        retry_count=greeting_retry_count,
                        stage_hint=stage_hint or "",
                        file_stat=safe_file_stat(audio_dump),
                    )
                    append_turn_log(
                        session_dir,
                        {
                            "audio_dump": audio_dump.name,
                            "skipped": True,
                            "stage": "first_turn_greeting_soft_retry_exhausted",
                            "transcript": transcript,
                        },
                    )
                    return None
                state["processed_files"] = sorted(processed_files | {processed_token})
                state["first_turn_greeting_soft_retry_count"] = greeting_retry_count + 1
                save_worker_state(session_dir, state)
                append_segment_event(
                    session_dir,
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    status="ignored",
                    reason="first_turn_greeting_soft_retry",
                    audio_mtime=audio_dump.stat().st_mtime,
                    transcript=transcript,
                    reached_stt=True,
                )
                append_timeline_event(
                    session_dir,
                    "first_turn_pending_added",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason="first_turn_greeting_soft_retry",
                    pending_first_turn_inputs=buffered_inputs,
                    error=transcript_validation_error,
                    log_stage="first_turn_buffered",
                    greeting_retry_count=state.get("first_turn_greeting_soft_retry_count"),
                    stage_hint=stage_hint or "",
                    file_stat=safe_file_stat(audio_dump),
                )
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "first_turn_greeting_soft_retry",
                        "transcript": transcript,
                    },
                )
                return None
            if transcript_validation_error == FIRST_TURN_ACK_ONLY_VALIDATION_ERROR:
                append_timeline_event(
                    session_dir,
                    "first_turn_unsafe_ack_rejected",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    transcript=transcript,
                    stage_hint=stage_hint or "",
                    provider=effective_stt_provider,
                    first_turn_failure_count=int(state.get("first_turn_failure_count") or 0),
                    greeting_soft_retry_count=int(state.get("first_turn_greeting_soft_retry_count") or 0),
                )
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            force_first_turn_fallback = should_force_first_turn_stage_fallback(
                state,
                buffered_paths,
                detail=transcript_validation_error,
            )
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="validation_failed",
                reason=transcript_validation_error,
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
            )
            append_timeline_event(
                session_dir,
                "segment_validation_failed",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason=transcript_validation_error,
                transcript=transcript,
                file_stat=safe_file_stat(audio_dump),
                audio_duration_seconds=get_wav_duration_seconds(audio_dump),
                buffer_reason=str((current_buffer_payload or {}).get("buffer_reason") or "") or None,
                is_rtp_chunk=audio_dump.name.lower().startswith("rtp-"),
            )
            if should_ignore_released_before_accept_first_turn_failure(
                state=state,
                current_buffer_payload=current_buffer_payload,
                stage_hint=stage_hint,
                detail=transcript_validation_error,
            ):
                append_timeline_event(
                    session_dir,
                    "first_turn_noise_ignored",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason=transcript_validation_error,
                    stage_hint=stage_hint or "",
                    accept_audio_after_ts=get_accept_audio_after_ts(metadata),
                    file_stat=safe_file_stat(audio_dump),
                    audio_duration_seconds=get_wav_duration_seconds(audio_dump),
                    buffer_reason=str((current_buffer_payload or {}).get("buffer_reason") or "") or None,
                )
                state.pop("first_turn_failure_count", None)
                state.pop("consecutive_input_failure_count", None)
                clear_pending_first_turn_inputs(state)
                save_worker_state(session_dir, state)
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "first_turn_noise_ignored",
                        "error": transcript_validation_error,
                    },
                )
                return None
            if not force_first_turn_fallback and should_extend_first_turn_buffer(
                state=state,
                use_first_turn_buffer=use_first_turn_buffer,
                buffered_paths=buffered_paths,
                allow_rebuffering=allow_first_turn_failure_rebuffering,
            ):
                state["pending_first_turn_inputs"] = buffered_inputs
                state.pop("pending_first_turn_files", None)
                state["first_turn_failure_count"] = int(state.get("first_turn_failure_count") or 0) + 1
                log_stage = "first_turn_buffered"
                if (
                    allow_first_turn_failure_rebuffering
                    and is_within_first_turn_grace_window(state, metadata, audio_dump)
                    and should_use_first_turn_grace(transcript_validation_error)
                ):
                    log_stage = "first_turn_grace_buffered"
                save_worker_state(session_dir, state)
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": log_stage,
                        "error": transcript_validation_error,
                        "transcript": transcript,
                    },
                )
                return None
            if is_within_first_turn_grace_window(state, metadata, audio_dump) and should_use_first_turn_grace(
                transcript_validation_error
            ):
                state["first_turn_failure_count"] = int(state.get("first_turn_failure_count") or 0) + 1
                save_worker_state(session_dir, state)
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "first_turn_grace_window",
                        "error": transcript_validation_error,
                        "transcript": transcript,
                    },
                )
                return None
            if not force_first_turn_fallback and should_defer_first_turn_fallback(state, bridge_session):
                save_worker_state(session_dir, state)
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "first_turn_validation_deferred",
                        "error": transcript_validation_error,
                        "transcript": transcript,
                    },
                )
                return None
            if should_defer_generic_fallback(state, bridge_session):
                save_worker_state(session_dir, state)
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "input_failure_deferred",
                        "error": transcript_validation_error,
                        "transcript": transcript,
                    },
                )
                return None
            maybe_publish_stage_fallback(
                client=client,
                session_id=session_id,
                language=language,
                voice_id=voice_id,
                voice_profile=voice_profile,
                media_dir=media_dir,
                latest_assistant_wav_path=latest_assistant_wav_path,
                state=state,
                metadata=metadata,
                reason=f"validation:{transcript_validation_error}",
            )
            state.pop("first_turn_failure_count", None)
            state.pop("consecutive_input_failure_count", None)
            clear_pending_first_turn_inputs(state)
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "transcript_validation",
                    "error": transcript_validation_error,
                    "transcript": transcript,
                },
            )
            return None
        if looks_like_opening_echo(transcript, metadata, state):
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="discarded_echo",
                reason="opening_echo",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
            )
            append_timeline_event(
                session_dir,
                "segment_discarded_echo",
                token=processed_token,
                audio_dump=audio_dump.name,
                transcript=transcript,
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "assistant_echo",
                    "transcript": transcript,
                },
            )
            return None
        suppress_carry_over, suppress_carry_over_payload = _looks_like_order_confirmation_carry_over_tail(
            transcript,
            bridge_session=bridge_session,
            stage_hint=stage_hint,
        )
        if suppress_carry_over:
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="ignored",
                reason="order_confirm_carry_over_tail",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
            )
            append_timeline_event(
                session_dir,
                "segment_ignored_order_confirm_carry_over_tail",
                token=processed_token,
                audio_dump=audio_dump.name,
                transcript=transcript,
                payload=suppress_carry_over_payload,
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "order_confirm_carry_over_tail",
                    "transcript": transcript,
                },
            )
            return None
        committed_at = time.time()
        if latency_instrumentation:
            record_runtime_audio_timing(
                session_dir,
                event_type="committed",
                ts=committed_at,
                turn_index=pending_turn_index,
                audio_dump=audio_dump.name,
                token=processed_token,
                transcript=transcript,
                stage_hint=stage_hint or "",
            )
        if forced_audio_dump is None and _is_call_closed(session_dir, now=committed_at):
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="ignored",
                reason="after_call_closed",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
            )
            append_timeline_event(
                session_dir,
                "segment_ignored_after_call_closed",
                token=processed_token,
                audio_dump=audio_dump.name,
                call_closed_at=_load_call_closed_at(session_dir),
                ts=committed_at,
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "after_call_closed",
                    "transcript": transcript,
                },
            )
            return None
        policy_accepted_at = committed_at
        maybe_update_first_turn_best_transcript(
            state=state,
            transcript=transcript,
            stage_hint=stage_hint,
            audio_dump_name=audio_dump.name,
            session_dir=session_dir,
            token=processed_token,
        )
        transcript = maybe_override_first_turn_transcript_with_best(
            state=state,
            transcript=transcript,
            stage_hint=stage_hint,
            session_dir=session_dir,
            token=processed_token,
            audio_dump_name=audio_dump.name,
        )
        if is_neutral_listening_ack_transcript(transcript=transcript, stage_hint=stage_hint):
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="ignored",
                reason="neutral_listening_ack",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
            )
            append_timeline_event(
                session_dir,
                "neutral_listening_ack_ignored",
                token=processed_token,
                audio_dump=audio_dump.name,
                transcript=transcript,
                stage_hint=stage_hint or "",
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "neutral_listening_ack",
                    "transcript": transcript,
                },
            )
            return None
        if not state.get("meaningful_user_turn_confirmed"):
            state["meaningful_user_turn_confirmed"] = True
            state["meaningful_user_turn_confirmed_at"] = time.time()
        session_reply_start_ts = time.time()
        append_timeline_event(
            session_dir,
            "session_reply_start",
            token=processed_token,
            audio_dump=audio_dump.name,
            ts=session_reply_start_ts,
        )
        try:
            # #region debug-point C:session-reply-call
            _dbg_report(
                "C",
                location="binotel_baresip_audio_worker.py:process_audio_dump:session_reply",
                msg="[DEBUG] session_reply call",
                data={
                    "token": processed_token,
                    "audio_dump": audio_dump.name,
                    "turn_index": pending_turn_index,
                    "stage_hint": str(stage_hint or ""),
                    "buffer_reason": str((current_buffer_payload or {}).get("buffer_reason") or "")
                    if isinstance(current_buffer_payload, dict)
                    else None,
                    "transcript_len": len(str(transcript or "")),
                    "transcript_head": str(transcript or "")[:160],
                },
            )
            # #endregion
            reply_payload = client.session_reply(session_id=session_id, user_message=transcript)
            assistant_reply = str(reply_payload["reply"]).strip()
            suggested_action = str(reply_payload.get("suggested_action") or "").strip()
            bounded_llm_fallback_audit = reply_payload.get("bounded_llm_fallback_audit")
            suppress_duplicate_step, suppress_payload = _should_suppress_duplicate_step_replay(
                state,
                stage_hint=stage_hint,
                suggested_action=suggested_action,
                transcript=transcript,
                current_buffer_payload=current_buffer_payload if isinstance(current_buffer_payload, dict) else None,
            )
            if suppress_duplicate_step:
                state["processed_files"] = sorted(processed_files | {processed_token})
                release_segment_tokens(state, {processed_token})
                append_segment_event(
                    session_dir,
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    status="suppressed_duplicate",
                    reason="duplicate_step_replay",
                    audio_mtime=audio_dump.stat().st_mtime,
                    transcript=transcript,
                    reached_stt=True,
                    accepted_by_policy=False,
                    suggested_action=suggested_action,
                )
                append_timeline_event(
                    session_dir,
                    "duplicate_step_replay_suppressed",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    transcript=transcript,
                    suggested_action=suggested_action,
                    payload=suppress_payload,
                )
                save_worker_state(session_dir, state)
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "duplicate_step_replay",
                        "transcript": transcript,
                        "suggested_action": suggested_action,
                    },
                )
                return None
            session_reply_end_ts = time.time()
            append_timeline_event(
                session_dir,
                "session_reply_end",
                token=processed_token,
                audio_dump=audio_dump.name,
                ts=session_reply_end_ts,
            )
            # #region debug-point C:session-reply-result
            _dbg_report(
                "C",
                location="binotel_baresip_audio_worker.py:process_audio_dump:session_reply:result",
                msg="[DEBUG] session_reply result",
                data={
                    "token": processed_token,
                    "audio_dump": audio_dump.name,
                    "turn_index": pending_turn_index,
                    "suggested_action": suggested_action,
                    "assistant_reply_head": str(assistant_reply or "")[:180],
                    "has_bounded_fallback_audit": bool(bounded_llm_fallback_audit),
                },
            )
            # #endregion
        except Exception as exc:
            status_code, detail = _extract_http_error(exc)
            # #region debug-point C:session-reply-exc
            _dbg_report(
                "C",
                location="binotel_baresip_audio_worker.py:process_audio_dump:session_reply:exc",
                msg="[DEBUG] session_reply exception",
                data={
                    "token": processed_token,
                    "audio_dump": audio_dump.name,
                    "turn_index": pending_turn_index,
                    "status_code": status_code,
                    "detail": str(detail or "")[:240],
                    "error_class": type(exc).__name__,
                },
            )
            # #endregion
            if status_code != 422:
                error_text = str(exc)
                if len(error_text) > 500:
                    error_text = error_text[:500] + "..."
                append_segment_event(
                    session_dir,
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    status="session_reply_exception",
                    reason=str(detail or "non_422_exception"),
                    audio_mtime=audio_dump.stat().st_mtime,
                    transcript=transcript,
                    reached_stt=True,
                    accepted_by_policy=False,
                    error_class=type(exc).__name__,
                    error=error_text,
                    status_code=status_code,
                )
                append_timeline_event(
                    session_dir,
                    "segment_session_reply_exception",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    reason=str(detail or "non_422_exception"),
                    transcript=transcript,
                    error_class=type(exc).__name__,
                    error=error_text,
                    status_code=status_code,
                )
                append_turn_log(
                    session_dir,
                    {
                        "audio_dump": audio_dump.name,
                        "skipped": True,
                        "stage": "session_reply_exception",
                        "error": str(detail or "non_422_exception"),
                        "error_class": type(exc).__name__,
                        "status_code": status_code,
                        "transcript": transcript,
                    },
                )
                raise
            state["processed_files"] = sorted(processed_files | {processed_token})
            release_segment_tokens(state, {processed_token})
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="validation_failed",
                reason=f"session_reply:{detail}",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
            )
            append_timeline_event(
                session_dir,
                "segment_session_reply_failed",
                token=processed_token,
                audio_dump=audio_dump.name,
                reason=detail,
                transcript=transcript,
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "session_reply",
                    "error": detail,
                    "transcript": transcript,
                },
            )
            return None

        slot_intent_signature = _build_slot_intent_signature(stage_hint, suggested_action)

        next_turn_index = pending_turn_index
        record_runtime_audio_timing(
            session_dir,
            event_type="segment_policy_accepted",
            ts=policy_accepted_at,
            turn_index=next_turn_index,
            audio_dump=audio_dump.name,
        )
        session_reply_done_at = time.time()
        record_runtime_audio_timing(
            session_dir,
            event_type="session_reply_done",
            ts=session_reply_done_at,
            turn_index=next_turn_index,
            audio_dump=audio_dump.name,
        )
        assistant_reply_ready_at = session_reply_done_at
        record_runtime_audio_timing(
            session_dir,
            event_type="assistant_reply_ready",
            ts=assistant_reply_ready_at,
            turn_index=next_turn_index,
            audio_dump=audio_dump.name,
        )
        state.pop("first_turn_failure_count", None)
        state.pop("consecutive_input_failure_count", None)
        clear_pending_first_turn_inputs(state)
        clear_first_turn_best_transcript(state)
        processing_ack_payload: dict[str, Any] = {"published": False}
        processing_ack_ready_event = threading.Event()
        assistant_publish_lock = threading.Lock()
        processing_ack_threshold_seconds = resolve_processing_ack_threshold_seconds(metadata)
        last_processing_ack_ts = 0.0
        try:
            last_processing_ack_ts = float(state.get("last_processing_ack_published_at") or 0.0)
        except (TypeError, ValueError):
            last_processing_ack_ts = 0.0
        processing_ack_language = resolve_processing_ack_language(language, bridge_session)
        reply_language = str(reply_payload.get("language") or language).strip() or language
        reply_speech_config = reply_payload.get("speech_config") if isinstance(reply_payload, dict) else None
        reply_voice_id = (reply_speech_config or {}).get("tts_default_voice_id") or voice_id
        reply_voice_profile = (reply_speech_config or {}).get("tts_voice_profile") or voice_profile
        synthesize_start_ts = time.time()
        append_timeline_event(
            session_dir,
            "synthesize_start",
            token=processed_token,
            audio_dump=audio_dump.name,
            ts=synthesize_start_ts,
        )
        if processing_ack_threshold_seconds > 0 and (
            synthesize_start_ts - last_processing_ack_ts
        ) >= PROCESSING_ACK_MIN_INTERVAL_SECONDS:
            elapsed_since_turn_start = max(0.0, synthesize_start_ts - session_reply_start_ts)
            wait_seconds = max(0.0, processing_ack_threshold_seconds - elapsed_since_turn_start)

            def _maybe_publish_processing_ack() -> None:
                if forced_audio_dump is None and _is_call_closed(session_dir):
                    return
                if processing_ack_ready_event.wait(timeout=wait_seconds):
                    return
                if processing_ack_ready_event.is_set():
                    return
                if processing_ack_ready_event.wait(timeout=PROCESSING_ACK_NEAR_READY_GRACE_SECONDS):
                    return
                if forced_audio_dump is None and _is_call_closed(session_dir):
                    return
                assistant_playback_until_ts = get_assistant_playback_until_ts(state)
                if assistant_playback_until_ts is not None and assistant_playback_until_ts > time.time():
                    return
                try:
                    ack = ensure_processing_ack_wav(
                        base_url=base_url,
                        media_dir=media_dir,
                        language=processing_ack_language,
                        voice_id=reply_voice_id,
                        voice_profile=reply_voice_profile,
                    )
                except Exception:
                    return
                if not ack:
                    return
                ack_wav_path, ack_text = ack
                try:
                    with assistant_publish_lock:
                        if processing_ack_ready_event.is_set():
                            return
                        if processing_ack_ready_event.wait(timeout=PROCESSING_ACK_NEAR_READY_GRACE_SECONDS):
                            return
                        if forced_audio_dump is None and _is_call_closed(session_dir):
                            return
                        assistant_playback_until_ts = get_assistant_playback_until_ts(state)
                        if assistant_playback_until_ts is not None and assistant_playback_until_ts > time.time():
                            return
                        publish_latest_assistant_wav(
                            ack_wav_path,
                            latest_assistant_wav_path,
                            tail_seconds=PROCESSING_ACK_PLAYBACK_TAIL_SECONDS,
                            state=state,
                            allow_barge_in=bool(state.get("allow_barge_in") or metadata.get("allow_barge_in")),
                            session_dir=session_dir,
                            token=processed_token,
                            audio_dump=audio_dump.name,
                            publish_source="processing_ack",
                            turn_index=next_turn_index,
                        )
                        update_assistant_playback_window(state, ack_wav_path, source="processing_ack")
                except Exception:
                    return
                published_ts = time.time()
                processing_ack_payload.update(
                    {
                        "published": True,
                        "text": ack_text,
                        "wav_path": str(ack_wav_path),
                        "ts": published_ts,
                    }
                )
                state["last_processing_ack_published_at"] = published_ts
                state["last_processing_ack_turn_index"] = next_turn_index
                state["last_processing_ack_audio_dump"] = audio_dump.name
                save_worker_state(session_dir, state)
                append_timeline_event(
                    session_dir,
                    "processing_ack_published",
                    token=processed_token,
                    audio_dump=audio_dump.name,
                    turn_index=next_turn_index,
                    payload=processing_ack_payload,
                )

            threading.Thread(target=_maybe_publish_processing_ack, daemon=True).start()
        assistant_mp3_path = media_dir / f"assistant-turn-{next_turn_index:02d}.mp3"
        assistant_wav_path = media_dir / f"assistant-turn-{next_turn_index:02d}.wav"
        assistant_mp3_path.write_bytes(
            client.synthesize(
                text=assistant_reply,
                language=reply_language,
                voice_id=reply_voice_id,
                voice_profile=reply_voice_profile,
            )
        )
        tts_ready_at = time.time()
        processing_ack_ready_event.set()
        append_timeline_event(session_dir, "synthesize_end", token=processed_token, audio_dump=audio_dump.name, ts=tts_ready_at)
        record_runtime_audio_timing(
            session_dir,
            event_type="tts_ready",
            ts=tts_ready_at,
            turn_index=next_turn_index,
            assistant_mp3_path=str(assistant_mp3_path),
        )
        append_timeline_event(session_dir, "convert_mp3_to_wav_start", token=processed_token, audio_dump=audio_dump.name, ts=time.time())
        convert_mp3_to_wav(assistant_mp3_path, assistant_wav_path)
        wav_ready_at = time.time()
        append_timeline_event(session_dir, "convert_mp3_to_wav_end", token=processed_token, audio_dump=audio_dump.name, ts=wav_ready_at)
        record_runtime_audio_timing(
            session_dir,
            event_type="wav_ready",
            ts=wav_ready_at,
            turn_index=next_turn_index,
            assistant_wav_path=str(assistant_wav_path),
        )
        if forced_audio_dump is None and _is_call_closed(session_dir, now=wav_ready_at):
            processed_tokens_to_commit = {processed_token}
            if use_first_turn_buffer and len(buffered_paths) >= 2:
                processed_tokens_to_commit = set(buffered_inputs)
            if should_slice_first_turn_dump:
                processed_tokens_to_commit.add(audio_dump.name)
            state["processed_files"] = sorted(processed_files | processed_tokens_to_commit)
            release_segment_tokens(state, processed_tokens_to_commit)
            append_segment_event(
                session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                status="ignored",
                reason="after_call_closed",
                audio_mtime=audio_dump.stat().st_mtime,
                transcript=transcript,
                reached_stt=True,
                accepted_by_policy=False,
                assistant_reply=assistant_reply,
                session_reply_done_at=session_reply_done_at,
                tts_ready_at=tts_ready_at,
                wav_ready_at=wav_ready_at,
            )
            append_timeline_event(
                session_dir,
                "reply_publish_skipped_after_call_closed",
                token=processed_token,
                audio_dump=audio_dump.name,
                call_closed_at=_load_call_closed_at(session_dir),
                wav_ready_at=wav_ready_at,
            )
            save_worker_state(session_dir, state)
            append_turn_log(
                session_dir,
                {
                    "audio_dump": audio_dump.name,
                    "skipped": True,
                    "stage": "after_call_closed_publish_skip",
                    "transcript": transcript,
                    "suggested_action": suggested_action,
                },
            )
            return None
        append_timeline_event(session_dir, "publish_latest_assistant_wav_start", token=processed_token, audio_dump=audio_dump.name, ts=time.time())
        allow_barge_in = bool(state.get("allow_barge_in") or metadata.get("allow_barge_in"))
        if not allow_barge_in:
            blocking_source = str(state.get("assistant_playback_source") or "").strip() or "stale_carry_over"
            assistant_playback_until_ts = get_assistant_playback_until_ts(state)
            if (
                blocking_source != "reply"
                and assistant_playback_until_ts is not None
                and assistant_playback_until_ts > time.time()
            ):
                allow_barge_in = True
                state.pop("assistant_playback_until_ts", None)
                state.pop("assistant_playback_source", None)
                state.pop("assistant_playback_wav_path", None)
                state.pop("assistant_playback_set_at", None)
        # Publish the updated reply atomically so supervisor never switches to a partially-written WAV.
        with assistant_publish_lock:
            publish_latest_assistant_wav(
                assistant_wav_path,
                latest_assistant_wav_path,
                tail_seconds=resolve_turn_playback_tail_seconds(metadata),
                state=state,
                allow_barge_in=allow_barge_in,
                session_dir=session_dir,
                token=processed_token,
                audio_dump=audio_dump.name,
                publish_source="reply",
                turn_index=next_turn_index,
            )
        append_timeline_event(session_dir, "publish_latest_assistant_wav_end", token=processed_token, audio_dump=audio_dump.name, ts=time.time())
        spool_updated_at = time.time()
        record_runtime_audio_timing(
            session_dir,
            event_type="spool_updated",
            ts=spool_updated_at,
            turn_index=next_turn_index,
            assistant_wav_path=str(assistant_wav_path),
            latest_assistant_wav_path=str(latest_assistant_wav_path),
        )
        update_assistant_playback_window(state, assistant_wav_path, source="reply")

    state["turn_index"] = next_turn_index
    processed_tokens_to_commit = {processed_token}
    if use_first_turn_buffer and len(buffered_paths) >= 2:
        processed_tokens_to_commit = set(buffered_inputs)
    if should_slice_first_turn_dump:
        processed_tokens_to_commit.add(audio_dump.name)
    if _is_upsell_close_action(suggested_action):
        try:
            state["upsell_closed_anchor_mtime"] = float(audio_dump.stat().st_mtime)
        except (OSError, TypeError, ValueError):
            state["upsell_closed_anchor_mtime"] = None
        state["upsell_closed_anchor_token"] = processed_token
        state["upsell_closed_anchor_audio_dump"] = audio_dump.name
        state["upsell_closed_turn_index"] = next_turn_index
        suppressed_after_upsell_close = set(
            _collect_stale_playback_buffer_tokens(
                state,
                accepted_audio_mtime=audio_dump.stat().st_mtime,
                playback_until_ts=None,
                keep_tokens=set(processed_tokens_to_commit),
            )
        )
        if suppressed_after_upsell_close:
            for stale_token in sorted(suppressed_after_upsell_close):
                payload = (get_segment_buffer(state).get(stale_token) or {})
                append_segment_event(
                    session_dir,
                    token=stale_token,
                    audio_dump=str(payload.get("audio_dump") or stale_token),
                    status="suppressed_stale",
                    reason="stale_buffer_after_upsell_close",
                    audio_mtime=payload.get("audio_mtime"),
                    accepted_by_policy=False,
                    anchor_token=processed_token,
                    anchor_audio_dump=audio_dump.name,
                )
            append_timeline_event(
                session_dir,
                "upsell_close_buffer_suppressed",
                token=processed_token,
                audio_dump=audio_dump.name,
                suppressed_tokens=sorted(suppressed_after_upsell_close),
            )
            processed_tokens_to_commit |= suppressed_after_upsell_close
    suppressed_stale_tokens: set[str] = set()
    normalized_stage_hint = str(stage_hint or "").strip().lower()
    if (
        normalized_stage_hint in FAST_LIVE_STAGE_STT_HINTS
        and assistant_playback_until_ts is not None
        and not is_first_turn
        and _should_suppress_stale_playback_buffer_for_stage(normalized_stage_hint, suggested_action)
    ):
        suppressed_stale_tokens = set(
            _collect_stale_playback_buffer_tokens(
                state,
                accepted_audio_mtime=audio_dump.stat().st_mtime,
                playback_until_ts=None,
                keep_tokens=set(processed_tokens_to_commit),
            )
        )
        if suppressed_stale_tokens:
            for stale_token in sorted(suppressed_stale_tokens):
                payload = (get_segment_buffer(state).get(stale_token) or {})
                append_segment_event(
                    session_dir,
                    token=stale_token,
                    audio_dump=str(payload.get("audio_dump") or stale_token),
                    status="suppressed_stale",
                    reason="stale_buffer_after_newer_delivery_turn",
                    audio_mtime=payload.get("audio_mtime"),
                    accepted_by_policy=False,
                    anchor_token=processed_token,
                    anchor_audio_dump=audio_dump.name,
                )
            append_timeline_event(
                session_dir,
                "stale_buffer_suppressed",
                token=processed_token,
                audio_dump=audio_dump.name,
                suppressed_tokens=sorted(suppressed_stale_tokens),
                assistant_playback_until_ts=float(assistant_playback_until_ts),
            )
            processed_tokens_to_commit |= suppressed_stale_tokens
    state["processed_files"] = sorted(processed_files | processed_tokens_to_commit)
    state["last_slot_intent_signature"] = slot_intent_signature
    state["last_slot_intent_action"] = suggested_action
    state["last_slot_intent_stage_hint"] = normalized_stage_hint
    state["last_slot_intent_turn_index"] = next_turn_index
    state["last_slot_intent_audio_dump"] = audio_dump.name
    release_segment_tokens(state, processed_tokens_to_commit)
    append_segment_event(
        session_dir,
        token=processed_token,
        audio_dump=audio_dump.name,
        status="accepted",
        audio_mtime=audio_dump.stat().st_mtime,
        transcript=transcript,
        reached_stt=True,
        accepted_by_policy=True,
        assistant_reply=assistant_reply,
        segment_policy_accepted_at=policy_accepted_at,
        session_reply_done_at=session_reply_done_at,
        tts_ready_at=tts_ready_at,
        wav_ready_at=wav_ready_at,
    )
    append_timeline_event(
        session_dir,
        "segment_accepted",
        token=processed_token,
        audio_dump=audio_dump.name,
        transcript=transcript,
        assistant_reply=assistant_reply,
        segment_policy_accepted_at=policy_accepted_at,
        session_reply_done_at=session_reply_done_at,
        tts_ready_at=tts_ready_at,
        wav_ready_at=wav_ready_at,
    )
    update_timeline_summary(
        session_dir,
        segment_policy_accepted_at=policy_accepted_at,
        session_reply_done_at=session_reply_done_at,
        tts_ready_at=tts_ready_at,
        wav_ready_at=wav_ready_at,
    )
    state_path = save_worker_state(session_dir, state)
    turns_log_path = append_turn_log(
        session_dir,
        {
            "turn_index": next_turn_index,
            "audio_dump": audio_dump.name,
            "transcript": transcript,
            "suggested_action": suggested_action,
            "assistant_reply": assistant_reply,
            "bounded_llm_fallback_audit": bounded_llm_fallback_audit,
            "assistant_mp3": str(assistant_mp3_path),
            "assistant_wav": str(assistant_wav_path),
        },
    )
    return AudioWorkerArtifacts(
        session_id=session_id,
        processed_file=audio_dump.name,
        transcript=transcript,
        assistant_reply=assistant_reply,
        assistant_mp3_path=assistant_mp3_path,
        assistant_wav_path=assistant_wav_path,
        latest_assistant_wav_path=latest_assistant_wav_path,
        state_path=state_path,
        turns_log_path=turns_log_path,
    )


def flush_pending_first_turn_on_shutdown(
    *,
    base_url: str,
    session_dir: Path,
    settle_seconds: float,
    preferred_direction: str,
) -> AudioWorkerArtifacts | None:
    state = load_worker_state(session_dir)
    if _is_call_closed(session_dir):
        append_timeline_event(
            session_dir,
            "pending_replay_shutdown_skipped",
            reason="call_closed",
            call_closed_at=_load_call_closed_at(session_dir),
            turn_index=int(state.get("turn_index") or 0),
        )
        return None
    pending_names = _load_pending_first_turn_inputs(state)
    append_timeline_event(
        session_dir,
        "pending_replay_shutdown_invoked",
        pending_first_turn_inputs=pending_names,
        settle_seconds=settle_seconds,
        preferred_direction=preferred_direction,
        turn_index=int(state.get("turn_index") or 0),
    )
    artifact = try_process_pending_first_turn_snapshot(
        base_url=base_url,
        session_dir=session_dir,
        settle_seconds=settle_seconds,
        preferred_direction=preferred_direction,
        allow_unstable_snapshot=True,
    )
    append_timeline_event(
        session_dir,
        "pending_replay_shutdown_result",
        succeeded=artifact is not None,
        processed_file=artifact.processed_file if artifact else None,
    )
    return artifact


def try_process_pending_first_turn_snapshot(
    *,
    base_url: str,
    session_dir: Path,
    settle_seconds: float,
    preferred_direction: str,
    allow_unstable_snapshot: bool,
    min_size_bytes: int = 1024,
) -> AudioWorkerArtifacts | None:
    state = load_worker_state(session_dir)
    if int(state.get("turn_index") or 0) != 0:
        return None
    if _is_call_closed(session_dir):
        append_timeline_event(
            session_dir,
            "pending_snapshot_skipped",
            reason="call_closed",
            call_closed_at=_load_call_closed_at(session_dir),
            pending_first_turn_inputs=_load_pending_first_turn_inputs(state),
            settle_seconds=settle_seconds,
            preferred_direction=preferred_direction,
        )
        return None
    pending_names = _load_pending_first_turn_inputs(state)
    if not pending_names:
        return None
    metadata = load_session_metadata(session_dir)
    preferred_token = _resolve_first_turn_preferred_direction(metadata, preferred_direction)
    if not preferred_token:
        append_timeline_event(
            session_dir,
            "pending_snapshot_skipped",
            reason="missing_preferred_direction",
            pending_first_turn_inputs=pending_names,
            settle_seconds=settle_seconds,
            preferred_direction=preferred_direction,
            allow_unstable_snapshot=allow_unstable_snapshot,
            min_size_bytes=min_size_bytes,
        )
        return None
    append_timeline_event(
        session_dir,
        "pending_snapshot_scan_start",
        pending_first_turn_inputs=pending_names,
        settle_seconds=settle_seconds,
        preferred_direction=preferred_direction,
        preferred_token=preferred_token,
        allow_unstable_snapshot=allow_unstable_snapshot,
        min_size_bytes=min_size_bytes,
        turn_index=int(state.get("turn_index") or 0),
    )
    dumps_dir = Path(metadata.get("baresip_dumps_dir") or (session_dir / "baresip-dumps"))
    for pending_name in reversed(pending_names):
        forced_audio_dump = _resolve_pending_first_turn_input_path(
            session_dir=session_dir,
            dumps_dir=dumps_dir,
            pending_input=pending_name,
        )
        if not _match_dump_direction(forced_audio_dump.name, preferred_token):
            append_timeline_event(
                session_dir,
                "pending_snapshot_candidate_skipped",
                pending_name=pending_name,
                reason="preferred_direction_mismatch",
                preferred_token=preferred_token,
            )
            continue
        if not forced_audio_dump.exists():
            append_timeline_event(
                session_dir,
                "pending_snapshot_candidate_skipped",
                pending_name=pending_name,
                reason="missing_file",
                forced_audio_dump=str(forced_audio_dump),
            )
            continue
        signature = _snapshot_signature(forced_audio_dump)
        if signature is None:
            append_timeline_event(
                session_dir,
                "pending_snapshot_candidate_skipped",
                pending_name=pending_name,
                reason="no_signature",
                forced_audio_dump=str(forced_audio_dump),
                file_stat=safe_file_stat(forced_audio_dump),
            )
            continue
        if signature[0] < min_size_bytes:
            append_timeline_event(
                session_dir,
                "pending_snapshot_candidate_skipped",
                pending_name=pending_name,
                reason="below_min_size",
                forced_audio_dump=str(forced_audio_dump),
                signature={"size": signature[0], "mtime": signature[1]},
                min_size_bytes=min_size_bytes,
            )
            continue
        accept_allowed = should_accept_incoming_audio(metadata)
        if not _should_attempt_pending_snapshot(
            state,
            token=pending_name,
            signature=signature,
            accept_allowed=accept_allowed,
        ):
            guard_payload = _load_pending_snapshot_guard(state).get(pending_name)
            append_timeline_event(
                session_dir,
                "pending_snapshot_candidate_skipped",
                pending_name=pending_name,
                reason="guard_rejected",
                forced_audio_dump=str(forced_audio_dump),
                signature={"size": signature[0], "mtime": signature[1]},
                accept_allowed=accept_allowed,
                guard=guard_payload,
            )
            continue
        if not allow_unstable_snapshot and not is_stable_file(forced_audio_dump, settle_seconds):
            append_timeline_event(
                session_dir,
                "pending_snapshot_candidate_skipped",
                pending_name=pending_name,
                reason="unstable_file",
                forced_audio_dump=str(forced_audio_dump),
                signature={"size": signature[0], "mtime": signature[1]},
                settle_seconds=settle_seconds,
            )
            continue
        append_timeline_event(
            session_dir,
            "pending_snapshot_attempt",
            pending_name=pending_name,
            forced_audio_dump=str(forced_audio_dump),
            signature={"size": signature[0], "mtime": signature[1]},
            allow_unstable_snapshot=allow_unstable_snapshot,
            settle_seconds=settle_seconds,
            preferred_direction=preferred_direction,
            accept_allowed=accept_allowed,
        )
        _record_pending_snapshot_attempt(
            state,
            token=pending_name,
            signature=signature,
            accept_allowed=accept_allowed,
        )
        artifact = process_audio_dump(
            base_url=base_url,
            session_dir=session_dir,
            settle_seconds=settle_seconds,
            preferred_direction=preferred_direction,
            forced_audio_dump=forced_audio_dump,
            force_release_pending_first_turn=True,
        )
        post_status, _ = _latest_segment_status(session_dir, token=pending_name)
        if artifact is None and post_status is None:
            updated_state = load_worker_state(session_dir)
            processed_names = {str(name) for name in (updated_state.get("processed_files") or [])}
            if pending_name in processed_names:
                now = time.time()
                _update_pending_snapshot_guard_outcome(
                    updated_state,
                    token=pending_name,
                    signature=signature,
                    accept_allowed=accept_allowed,
                    outcome="no_artifact",
                    block_until_ts=now + 6.0,
                )
                save_worker_state(session_dir, updated_state)
                append_timeline_event(
                    session_dir,
                    "pending_snapshot_result",
                    pending_name=pending_name,
                    succeeded=False,
                    reason="no_artifact_guarded",
                )
                return None
            guard = _load_pending_snapshot_guard(updated_state)
            guard.pop(pending_name, None)
            if guard:
                updated_state["pending_snapshot_guard"] = guard
            else:
                updated_state.pop("pending_snapshot_guard", None)
            save_worker_state(session_dir, updated_state)
            append_timeline_event(
                session_dir,
                "pending_snapshot_result",
                pending_name=pending_name,
                succeeded=False,
                reason="no_artifact",
            )
            return None
        outcome = post_status or "no_segment_status"
        now = time.time()
        if post_status in {"validation_failed", "discarded_echo"}:
            block_until_ts = now + 3600.0
        else:
            block_until_ts = now + 6.0
        updated_state = load_worker_state(session_dir)
        _update_pending_snapshot_guard_outcome(
            updated_state,
            token=pending_name,
            signature=signature,
            accept_allowed=accept_allowed,
            outcome=outcome,
            block_until_ts=block_until_ts,
        )
        save_worker_state(session_dir, updated_state)
        append_timeline_event(
            session_dir,
            "pending_snapshot_result",
            pending_name=pending_name,
            succeeded=artifact is not None,
            processed_file=artifact.processed_file if artifact else None,
        )
        return artifact
    append_timeline_event(
        session_dir,
        "pending_snapshot_result",
        succeeded=False,
        reason="no_candidate_selected",
        pending_first_turn_inputs=pending_names,
        preferred_token=preferred_token,
    )
    return None


def run_worker_loop(
    *,
    base_url: str,
    session_dir: Path,
    settle_seconds: float,
    preferred_direction: str,
    poll_interval: float,
    max_iterations: int,
    stop_event: threading.Event | None = None,
    idle_shutdown_grace_iterations: int = 1,
) -> list[AudioWorkerArtifacts]:
    results: list[AudioWorkerArtifacts] = []
    try:
        metadata = load_session_metadata(session_dir)
    except Exception:
        metadata = {}
    if _is_dialout_sip_live_runtime(metadata):
        preferred_direction = "dec"
    idle_cycles_after_stop = 0
    for _ in range(max_iterations):
        artifact = None
        if _is_call_closed(session_dir):
            append_timeline_event(
                session_dir,
                "worker_loop_stop",
                reason="call_closed",
                call_closed_at=_load_call_closed_at(session_dir),
            )
            break
        if stop_event is None or not stop_event.is_set():
            artifact = try_process_pending_first_turn_snapshot(
                base_url=base_url,
                session_dir=session_dir,
                settle_seconds=settle_seconds,
                preferred_direction=preferred_direction,
                allow_unstable_snapshot=True,
            )
        if artifact is None:
            artifact = process_audio_dump(
                base_url=base_url,
                session_dir=session_dir,
                settle_seconds=settle_seconds,
                preferred_direction=preferred_direction,
            )
        if artifact is not None:
            results.append(artifact)
            idle_cycles_after_stop = 0
        else:
            if stop_event is not None and stop_event.is_set():
                idle_cycles_after_stop += 1
                if idle_cycles_after_stop >= max(1, idle_shutdown_grace_iterations):
                    artifact = flush_pending_first_turn_on_shutdown(
                        base_url=base_url,
                        session_dir=session_dir,
                        settle_seconds=settle_seconds,
                        preferred_direction=preferred_direction,
                    )
                    if artifact is not None:
                        results.append(artifact)
                    break
            time.sleep(poll_interval)
    if stop_event is not None and stop_event.is_set():
        artifact = flush_pending_first_turn_on_shutdown(
            base_url=base_url,
            session_dir=session_dir,
            settle_seconds=settle_seconds,
            preferred_direction=preferred_direction,
        )
        if artifact is not None:
            results.append(artifact)
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Process baresip sndfile WAV dumps into STT -> session-reply -> TTS outputs."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8002", help="Backend base URL.")
    parser.add_argument("--session-dir", required=True, help="Session directory created by media bridge.")
    parser.add_argument("--settle-seconds", type=float, default=0.35, help="How long a dump file must stay unchanged.")
    parser.add_argument("--preferred-direction", default="enc", help="Prefer dump filenames containing this token.")
    parser.add_argument("--poll-interval", type=float, default=0.2, help="Polling interval for loop mode.")
    parser.add_argument("--max-iterations", type=int, default=1, help="Number of polling iterations to run.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    results = run_worker_loop(
        base_url=args.base_url,
        session_dir=Path(args.session_dir).resolve(),
        settle_seconds=args.settle_seconds,
        preferred_direction=args.preferred_direction,
        poll_interval=args.poll_interval,
        max_iterations=args.max_iterations,
    )
    print(
        json.dumps(
            {
                "session_dir": str(Path(args.session_dir).resolve()),
                "processed_count": len(results),
                "results": [
                    {
                        "session_id": item.session_id,
                        "processed_file": item.processed_file,
                        "transcript": item.transcript,
                        "assistant_reply": item.assistant_reply,
                        "assistant_wav_path": str(item.assistant_wav_path),
                        "latest_assistant_wav_path": str(item.latest_assistant_wav_path),
                        "state_path": str(item.state_path),
                    }
                    for item in results
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
