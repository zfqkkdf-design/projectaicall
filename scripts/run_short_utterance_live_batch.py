from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import HTTPException

from app.config import Settings
from app.services.deepgram_service import DeepgramService
from scripts.binotel_baresip_audio_worker import (
    CONFIRMATION_AMBIGUITY_HEAD_WINDOWS,
    SHORT_FIRST_TURN_MAX_FILES,
    SHORT_FIRST_TURN_MIN_SECONDS,
    combine_wav_segments,
    write_wav_head,
)

DEFAULT_SESSION_ROOT = PROJECT_ROOT / ".runtime" / "binotel-media-bridge"
DEFAULT_REPORT_PATH = PROJECT_ROOT / ".runtime" / "reports" / "short_utterance_live_batch_report.json"


def read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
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


def gather_batch_items(session_root: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    session_dirs = sorted(path for path in session_root.glob("sip-obs-live-*") if path.is_dir())
    if limit is not None:
        session_dirs = session_dirs[-limit:]
    for session_dir in session_dirs:
        bootstrap = read_json(session_dir / "session-bootstrap.json")
        segment_events = read_jsonl(session_dir / "segment-journal.jsonl")
        failed_events = [event for event in segment_events if str(event.get("status") or "") == "transcribe_failed"]
        if not failed_events:
            continue
        language = str(((bootstrap.get("bootstrap") or {}).get("language")) or "uk").strip().lower() or "uk"
        items.append(
            {
                "session_id": session_dir.name,
                "session_dir": str(session_dir),
                "baseline_failed_segments": len(failed_events),
                "baseline_fail_audio_dumps": [str(event.get("audio_dump") or "") for event in failed_events if event.get("audio_dump")],
                "baseline_reason": failed_events[0].get("reason"),
                "stage_hint": "order_confirmation",
                "language": language,
            }
        )
    return items


def _get_wav_duration_seconds(path: Path) -> float:
    import wave

    with wave.open(str(path), "rb") as wav_file:
        return wav_file.getnframes() / wav_file.getframerate()


async def _transcribe_audio_paths(
    service: DeepgramService,
    *,
    audio_paths: list[Path],
    language: str,
    stage_hint: str,
) -> tuple[str, str | None]:
    latest_audio_path = audio_paths[-1]
    if len(audio_paths) == 1:
        audio_bytes = latest_audio_path.read_bytes()
        transcript, detected_language = await service.transcribe(
            audio_bytes=audio_bytes,
            mime_type="audio/wav",
            language=language,
            stage_hint=stage_hint,
        )
    else:
        with tempfile.TemporaryDirectory() as tmp_dir:
            combined_path = Path(tmp_dir) / "combined-short-turn.wav"
            combine_wav_segments(audio_paths, combined_path)
            transcript, detected_language = await service.transcribe(
                audio_bytes=combined_path.read_bytes(),
                mime_type="audio/wav",
                language=language,
                stage_hint=stage_hint,
            )
    if str(stage_hint or "").strip().lower() != "order_confirmation":
        return transcript, detected_language
    head_transcripts: list[str] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        temp_dir = Path(tmp_dir)
        for index, duration_seconds in enumerate(CONFIRMATION_AMBIGUITY_HEAD_WINDOWS, start=1):
            head_path = temp_dir / f"order-confirmation-head-{index}.wav"
            try:
                write_wav_head(latest_audio_path, head_path, duration_seconds=duration_seconds)
                head_transcript, _ = await service.transcribe_best_effort(
                    audio_bytes=head_path.read_bytes(),
                    mime_type="audio/wav",
                    language=language,
                    stage_hint=stage_hint,
                )
            except HTTPException:
                continue
            if head_transcript:
                head_transcripts.append(head_transcript)
    rescued = service.resolve_order_confirmation_ambiguity(
        primary_transcript=transcript,
        head_transcripts=head_transcripts,
        language=language,
    )
    return rescued or transcript, detected_language


def _looks_like_doubtful_greeting_ack(transcript: str) -> bool:
    lowered = str(transcript or "").strip().lower()
    if not lowered:
        return False
    suspicious_patterns = (
        r"\bкак я вас\b",
        r"\bкратце\b",
        r"\bслухав\b",
        r"\bвасуха\b",
    )
    if any(re.search(pattern, lowered) for pattern in suspicious_patterns):
        return True
    return lowered.endswith("?") and any(token in lowered for token in ("слухаю", "слушаю"))


def classify_stage_semantic_validity(
    service: DeepgramService,
    *,
    transcript: str,
    stage_hint: str,
) -> dict[str, Any]:
    lowered = str(transcript or "").strip().lower()
    normalized_stage = str(stage_hint or "").strip().lower()
    semantic = {
        "semantic_valid_for_stage": False,
        "semantic_label": "invalid",
        "semantic_reason": "unclassified_transcript",
        "doubtful_accepted": False,
    }
    if not lowered:
        semantic["semantic_reason"] = "empty_transcript"
        return semantic

    if _looks_like_doubtful_greeting_ack(lowered):
        semantic["semantic_label"] = "doubtful_accepted"
        semantic["semantic_reason"] = "suspicious_greeting_ack_surface_form"
        semantic["doubtful_accepted"] = True
        return semantic

    if normalized_stage in {"order_confirmation"}:
        if service._looks_like_explicit_order_yes(lowered):
            semantic["semantic_valid_for_stage"] = True
            semantic["semantic_label"] = "stage_valid_confirmation"
            semantic["semantic_reason"] = "explicit_yes"
            return semantic
        if service._looks_like_greeting_ack(lowered) or service._looks_like_presence_check(lowered):
            semantic["semantic_label"] = "ack_only"
            semantic["semantic_reason"] = "contact_established_without_order_confirmation"
            return semantic
        if service._looks_like_weak_yes(lowered):
            semantic["semantic_valid_for_stage"] = True
            semantic["semantic_label"] = "stage_valid_confirmation"
            semantic["semantic_reason"] = "weak_yes"
            return semantic
        semantic["semantic_reason"] = "no_confirmation_signal"
        return semantic

    if normalized_stage in {"greeting"}:
        if (
            service._looks_like_greeting_ack(lowered)
            or service._looks_like_presence_check(lowered)
            or service._looks_like_weak_yes(lowered)
        ):
            semantic["semantic_valid_for_stage"] = True
            semantic["semantic_label"] = "stage_valid_greeting"
            semantic["semantic_reason"] = "greeting_or_presence_ack"
            return semantic
        semantic["semantic_reason"] = "no_greeting_signal"
        return semantic

    if normalized_stage in {"delivery_confirmation", "delivery_review"}:
        if service._looks_like_explicit_delivery_yes(lowered) or service._looks_like_weak_yes(lowered):
            semantic["semantic_valid_for_stage"] = True
            semantic["semantic_label"] = "stage_valid_delivery_confirmation"
            semantic["semantic_reason"] = "delivery_yes_signal"
            return semantic
        semantic["semantic_reason"] = "no_delivery_confirmation_signal"
        return semantic

    if normalized_stage in {"delivery", "delivery_capture"}:
        if service._delivery_entity_score(lowered) > 0:
            semantic["semantic_valid_for_stage"] = True
            semantic["semantic_label"] = "stage_valid_delivery_capture"
            semantic["semantic_reason"] = "delivery_entity_detected"
            return semantic
        semantic["semantic_reason"] = "no_delivery_entity_detected"
        return semantic

    if service._looks_like_short_phone_reply(lowered):
        semantic["semantic_label"] = "short_reply_only"
        semantic["semantic_reason"] = "generic_short_reply"
        return semantic

    return semantic


async def evaluate_item(service: DeepgramService, item: dict[str, Any]) -> dict[str, Any]:
    session_dir = Path(item["session_dir"])
    dumps = sorted((session_dir / "baresip-dumps").glob("*.wav"))
    buffered_paths: list[Path] = []
    attempts: list[dict[str, Any]] = []

    for audio_path in dumps[:SHORT_FIRST_TURN_MAX_FILES]:
        buffered_paths.append(audio_path)
        total_seconds = sum(_get_wav_duration_seconds(path) for path in buffered_paths)
        if total_seconds < SHORT_FIRST_TURN_MIN_SECONDS and len(buffered_paths) < SHORT_FIRST_TURN_MAX_FILES:
            attempts.append(
                {
                    "buffered_audio_dump": audio_path.name,
                    "status": "buffered_short_turn",
                    "total_buffered_seconds": total_seconds,
                }
            )
            continue
        try:
            transcript, detected_language = await _transcribe_audio_paths(
                service,
                audio_paths=buffered_paths,
                language=str(item.get("language") or "uk"),
                stage_hint=str(item.get("stage_hint") or "order_confirmation"),
            )
            attempts.append(
                {
                    "audio_dumps": [path.name for path in buffered_paths],
                    "status": "accepted",
                    "total_buffered_seconds": total_seconds,
                    "transcript": transcript,
                    "detected_language": detected_language,
                }
            )
            semantic = classify_stage_semantic_validity(
                service,
                transcript=transcript,
                stage_hint=str(item.get("stage_hint") or "order_confirmation"),
            )
            return {
                **item,
                "current_status": "accepted",
                "transcript": transcript,
                "detected_language": detected_language,
                **semantic,
                "attempts": attempts,
                "buffered_segment_count": max(0, len(buffered_paths) - 1),
            }
        except HTTPException as exc:
            attempts.append(
                {
                    "audio_dumps": [path.name for path in buffered_paths],
                    "status": "failed",
                    "total_buffered_seconds": total_seconds,
                    "failure_detail": exc.detail,
                    "status_code": exc.status_code,
                }
            )
            continue

    last_attempt = attempts[-1] if attempts else {}
    return {
        **item,
        "current_status": "failed",
        "failure_detail": last_attempt.get("failure_detail") or "no segments",
        "status_code": last_attempt.get("status_code"),
        "attempts": attempts,
        "buffered_segment_count": max(0, len(buffered_paths) - 1),
    }


async def run_batch(session_root: Path, report_path: Path, *, limit: int | None = None) -> dict[str, Any]:
    service = DeepgramService(Settings())
    items = gather_batch_items(session_root, limit=limit)
    results: list[dict[str, Any]] = []
    for item in items:
        results.append(await evaluate_item(service, item))
    accepted = [item for item in results if item["current_status"] == "accepted"]
    failed = [item for item in results if item["current_status"] != "accepted"]
    semantically_valid = [item for item in accepted if item.get("semantic_valid_for_stage")]
    doubtful_accepted = [item for item in accepted if item.get("doubtful_accepted")]
    ack_only = [item for item in accepted if item.get("semantic_label") == "ack_only"]
    semantic_failures = [item for item in accepted if not item.get("semantic_valid_for_stage")]
    report = {
        "session_root": str(session_root),
        "report_path": str(report_path),
        "validation_policy": {
            "replay_kpi_rule": "accepted transcript is transport-level only; success requires semantic validity for stage",
            "live_validation_scope": "Only limited live validation on separate test contour. User phone is excluded unless explicit consent is given.",
        },
        "summary": {
            "baseline_failed_sessions": len(items),
            "baseline_failed_segments": sum(int(item.get("baseline_failed_segments") or 0) for item in items),
            "current_accepted_sessions": len(accepted),
            "current_failed_sessions": len(failed),
            "recovered_sessions": len(accepted),
            "buffered_segments_before_accept": sum(int(item.get("buffered_segment_count") or 0) for item in accepted),
            "semantically_valid_sessions": len(semantically_valid),
            "semantically_invalid_accepted_sessions": len(semantic_failures),
            "doubtful_accepted_sessions": len(doubtful_accepted),
            "ack_only_sessions": len(ack_only),
            "quality_gate_passed": len(failed) == 0 and len(semantic_failures) == 0,
        },
        "current_status_breakdown": dict(Counter(item["current_status"] for item in results)),
        "semantic_label_breakdown": dict(Counter(str(item.get("semantic_label") or "failed") for item in results)),
        "results": results,
        "fail_cases": failed,
        "semantic_fail_cases": semantic_failures,
        "doubtful_accepted_cases": doubtful_accepted,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay current short-utterance STT on live batch files that previously failed.")
    parser.add_argument("--session-root", default=str(DEFAULT_SESSION_ROOT))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    report = asyncio.run(run_batch(Path(args.session_root).resolve(), Path(args.report).resolve(), limit=args.limit))
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["quality_gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
