from __future__ import annotations

import argparse
import contextlib
import csv
import json
import re
import wave
from collections import Counter
from pathlib import Path
from typing import Any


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


def _first_audio_mtime(session_dir: Path) -> float | None:
    dumps_dir = session_dir / "baresip-dumps"
    mtimes = [path.stat().st_mtime for path in dumps_dir.glob("*.wav") if path.is_file()]
    return min(mtimes) if mtimes else None


def _has_observability(session_dir: Path) -> bool:
    return (session_dir / "ingest-timeline.json").exists() and (session_dir / "segment-journal.jsonl").exists()


def _first_skip_reason_from_turns(turns: list[dict[str, Any]]) -> str | None:
    for turn in turns:
        if turn.get("skipped"):
            stage = turn.get("stage")
            return str(stage) if stage is not None else None
    return None


def _final_accepted_turn(turns: list[dict[str, Any]]) -> dict[str, Any] | None:
    accepted_turns = [
        turn
        for turn in turns
        if turn.get("assistant_reply") and turn.get("transcript") and not bool(turn.get("fallback"))
    ]
    return accepted_turns[-1] if accepted_turns else None


def _normalize_text(value: str | None) -> str:
    lowered = str(value or "").strip().lower()
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _stage_from_bootstrap(bootstrap: dict[str, Any]) -> str | None:
    conversation_start = (bootstrap.get("bootstrap") or {}).get("conversation_start") or {}
    state = conversation_start.get("state") or {}
    stage = str(state.get("stage") or "").strip().lower()
    return stage or None


def _final_accepted_transcript(
    segment_events: list[dict[str, Any]],
    turns: list[dict[str, Any]],
) -> str | None:
    accepted_transcripts = [
        str(event.get("transcript") or "").strip()
        for event in segment_events
        if str(event.get("status") or "") == "accepted" and str(event.get("transcript") or "").strip()
    ]
    if accepted_transcripts:
        return accepted_transcripts[-1]
    accepted_turn = _final_accepted_turn(turns)
    if accepted_turn:
        transcript = str(accepted_turn.get("transcript") or "").strip()
        return transcript or None
    return None


def _assess_semantic_validity_for_stage(
    *,
    stage: str | None,
    transcript: str | None,
) -> tuple[bool | None, str | None]:
    if not transcript:
        return None, None
    normalized = _normalize_text(transcript)
    if not normalized:
        return False, "empty_transcript"
    if stage != "order_confirmation":
        return None, None

    order_semantic_markers = (
        "актуал",
        "неакту",
        "замовлен",
        "заказ",
        "потріб",
        "не треба",
        "не нужно",
        "потрібно",
        "нужно",
        "зручно",
        "удобно",
        "не зручно",
        "не удобно",
        "підтвер",
        "подтверж",
        "залиш",
        "остав",
        "скасов",
        "отмен",
    )
    if any(marker in normalized for marker in order_semantic_markers):
        return True, None

    if normalized in {"так", "да", "ага", "угу", "алло", "слухаю", "слушаю", "всех"}:
        return False, "ambiguous_short_reply"
    if any(marker in normalized for marker in ("я вас слухаю", "я вас слушаю", "як я вас слухаю", "как я вас слушаю")):
        return False, "listening_backchannel"
    if any(marker in normalized for marker in ("слухаю", "слушаю")):
        return False, "listening_backchannel"
    return False, "semantic_uncertain_for_order_confirmation"


def _derive_legacy_row(session_dir: Path) -> dict[str, Any]:
    turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    bootstrap = _read_json(session_dir / "session-bootstrap.json")
    accepted_turn = _final_accepted_turn(turns)
    first_skip_reason = _first_skip_reason_from_turns(turns)
    reached_stt = any(bool(turn.get("transcript")) for turn in turns)
    final_accepted = accepted_turn is not None
    later_recovered = bool(first_skip_reason and final_accepted)
    final_transcript = str((accepted_turn or {}).get("transcript") or "").strip() or None
    semantic_valid_for_stage, semantic_warning = _assess_semantic_validity_for_stage(
        stage=_stage_from_bootstrap(bootstrap),
        transcript=final_transcript,
    )

    verdict = "no_segments"
    reason = None
    if final_accepted:
        verdict = "accepted"
    elif any(bool(turn.get("fallback")) for turn in turns):
        verdict = "fallback_published"
        fallback_turn = [turn for turn in turns if bool(turn.get("fallback"))][-1]
        reason = str(fallback_turn.get("reason") or "fallback_published")
    elif turns:
        last_turn = turns[-1]
        verdict = str(last_turn.get("stage") or ("transcribed" if last_turn.get("transcript") else "no_segments"))
        reason = last_turn.get("error") or last_turn.get("stage")

    return {
        "call_id": session_dir.name,
        "has_observability": False,
        "first_audio_mtime": _first_audio_mtime(session_dir),
        "accept_window": bootstrap.get("accept_audio_after_ts"),
        "verdict": verdict,
        "final_verdict": verdict,
        "reason": reason,
        "reached_stt": reached_stt,
        "accepted_by_policy": final_accepted,
        "final_accepted": final_accepted,
        "first_skip_reason": first_skip_reason,
        "later_recovered": later_recovered,
        "final_transcript": final_transcript,
        "semantic_valid_for_stage": semantic_valid_for_stage,
        "semantic_warning": semantic_warning,
        "residual_reason_class": None,
    }


def _first_skip_reason_from_segment_events(segment_events: list[dict[str, Any]]) -> str | None:
    for event in segment_events:
        status = str(event.get("status") or "")
        reason = event.get("reason")
        if status in {"buffered", "transcribe_failed", "validation_failed", "discarded_echo", "expired"}:
            return str(reason or status)
        if status in {"discarded_before_accept_window", "discarded_playback_window"}:
            return status.removeprefix("discarded_")
    return None


def _has_status(segment_events: list[dict[str, Any]], status: str, *, reason: str | None = None) -> bool:
    for event in segment_events:
        if str(event.get("status") or "") != status:
            continue
        if reason is None or str(event.get("reason") or "") == reason:
            return True
    return False


def _classify_observability_verdict(
    segment_events: list[dict[str, Any]],
    *,
    final_accepted: bool,
) -> str:
    has_buffered = _has_status(segment_events, "buffered")
    if final_accepted:
        return "accepted_after_buffer" if has_buffered else "accepted_without_buffer"
    if _has_status(segment_events, "expired", reason="before_accept_window") or _has_status(
        segment_events, "discarded_before_accept_window"
    ):
        return "expired_before_accept_window"
    if has_buffered:
        return "still_buffered_at_end"
    if segment_events:
        return str(segment_events[-1].get("status") or "no_segments")
    return "no_segments"


def _detail_contains_noise_backchannel(detail: Any) -> bool:
    normalized = _normalize_text(str(detail or ""))
    return "noise or backchannel" in normalized


def _derive_residual_reason_class(
    *,
    timeline: dict[str, Any],
    bootstrap: dict[str, Any],
    segment_events: list[dict[str, Any]],
    turns: list[dict[str, Any]],
    verdict: str,
    final_accepted: bool,
    first_skip_reason: str | None,
) -> str | None:
    if final_accepted:
        return None
    if verdict not in {"still_buffered_at_end", "transcribe_failed", "validation_failed"}:
        return None

    accept_window = timeline.get("accept_audio_after_ts")
    bootstrap_accept_window = bootstrap.get("accept_audio_after_ts")
    call_established_ts = bootstrap.get("call_established_ts")

    if (
        accept_window is None
        and bootstrap_accept_window is None
        and call_established_ts is None
        and bool(bootstrap.get("await_call_established_for_audio"))
    ):
        return "null_accept_window_replay_seed"

    if first_skip_reason == "short_utterance_waiting":
        return "short_utterance_dead_end"

    final_event = segment_events[-1] if segment_events else {}
    if _detail_contains_noise_backchannel(final_event.get("reason")) or any(
        _detail_contains_noise_backchannel(turn.get("error")) for turn in turns
    ):
        return "noise_or_backchannel_dead_end"

    if first_skip_reason == "before_accept_window":
        return "before_accept_window"

    if verdict == "still_buffered_at_end":
        return "still_buffered_at_end"
    return None


def _derive_observability_row(session_dir: Path) -> dict[str, Any]:
    timeline = _read_json(session_dir / "ingest-timeline.json")
    bootstrap = _read_json(session_dir / "session-bootstrap.json")
    segment_events = _read_jsonl(session_dir / "segment-journal.jsonl")
    turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    first_audio_mtime = _first_audio_mtime(session_dir)
    accepted_events = [event for event in segment_events if str(event.get("status") or "") == "accepted"]
    final_event = segment_events[-1] if segment_events else {}
    final_accepted = bool(accepted_events)
    first_skip_reason = _first_skip_reason_from_segment_events(segment_events)
    later_recovered = bool(first_skip_reason and final_accepted)
    verdict = _classify_observability_verdict(segment_events, final_accepted=final_accepted)
    reason = final_event.get("reason") or timeline.get("drop_reason")
    reached_stt = any(bool(event.get("reached_stt")) for event in segment_events)
    accepted_by_policy = any(bool(event.get("accepted_by_policy")) for event in segment_events)
    final_transcript = _final_accepted_transcript(segment_events, turns)
    if not reason and not final_accepted:
        accepted_turn = _final_accepted_turn(turns)
        if accepted_turn:
            final_accepted = True
            accepted_by_policy = True
            later_recovered = bool(first_skip_reason)
            verdict = _classify_observability_verdict(segment_events, final_accepted=final_accepted)
            final_transcript = str(accepted_turn.get("transcript") or "").strip() or None
    semantic_valid_for_stage, semantic_warning = _assess_semantic_validity_for_stage(
        stage=_stage_from_bootstrap(bootstrap),
        transcript=final_transcript,
    )
    residual_reason_class = _derive_residual_reason_class(
        timeline=timeline,
        bootstrap=bootstrap,
        segment_events=segment_events,
        turns=turns,
        verdict=verdict,
        final_accepted=final_accepted,
        first_skip_reason=first_skip_reason,
    )
    truncation = _detect_truncated_assistant_reply(session_dir)
    if truncation is not None:
        residual_reason_class = "fail_truncated_assistant_reply"
    final_verdict = residual_reason_class or verdict

    return {
        "call_id": session_dir.name,
        "has_observability": True,
        "first_audio_mtime": first_audio_mtime,
        "accept_window": timeline.get("accept_audio_after_ts"),
        "verdict": verdict,
        "final_verdict": final_verdict,
        "reason": reason,
        "reached_stt": reached_stt,
        "accepted_by_policy": accepted_by_policy,
        "final_accepted": final_accepted,
        "first_skip_reason": first_skip_reason,
        "later_recovered": later_recovered,
        "final_transcript": final_transcript,
        "semantic_valid_for_stage": semantic_valid_for_stage,
        "semantic_warning": semantic_warning,
        "residual_reason_class": residual_reason_class,
    }


def _derive_row(session_dir: Path) -> dict[str, Any]:
    if _has_observability(session_dir):
        return _derive_observability_row(session_dir)
    return _derive_legacy_row(session_dir)


def _build_observability_breakdown(rows: list[dict[str, Any]]) -> dict[str, Any]:
    verdict_breakdown = Counter(str(row["verdict"]) for row in rows)
    final_verdict_breakdown = Counter(str(row["final_verdict"]) for row in rows)
    first_skip_reason_breakdown = Counter(str(row["first_skip_reason"]) for row in rows if row.get("first_skip_reason"))
    still_buffered_at_end = sum(1 for row in rows if row.get("verdict") == "still_buffered_at_end")
    expired_before_accept_window = sum(1 for row in rows if row.get("verdict") == "expired_before_accept_window")
    accepted_after_buffer = sum(1 for row in rows if row.get("verdict") == "accepted_after_buffer")
    accepted_without_buffer = sum(1 for row in rows if row.get("verdict") == "accepted_without_buffer")
    residual_reason_breakdown = Counter(
        str(row["residual_reason_class"]) for row in rows if row.get("residual_reason_class")
    )
    seen_before_accept_window_but_recovered_later = sum(
        1
        for row in rows
        if row.get("first_skip_reason") == "before_accept_window" and row.get("verdict") == "accepted_after_buffer"
    )
    semantic_warning_breakdown = Counter(
        str(row["semantic_warning"])
        for row in rows
        if row.get("final_accepted") and row.get("semantic_warning")
    )
    return {
        "verdict_breakdown": dict(verdict_breakdown),
        "final_verdict_breakdown": dict(final_verdict_breakdown),
        "first_skip_reason_breakdown": dict(first_skip_reason_breakdown),
        "still_buffered_at_end": still_buffered_at_end,
        "expired_before_accept_window": expired_before_accept_window,
        "accepted_after_buffer": accepted_after_buffer,
        "accepted_without_buffer": accepted_without_buffer,
        "residual_reason_breakdown": dict(residual_reason_breakdown),
        "final_accepted_true": sum(1 for row in rows if row.get("final_accepted")),
        "semantic_valid_true": sum(1 for row in rows if row.get("semantic_valid_for_stage") is True),
        "semantic_valid_false": sum(1 for row in rows if row.get("semantic_valid_for_stage") is False),
        "semantic_warning_breakdown": dict(semantic_warning_breakdown),
        "dropped_forever_before_accept_window": expired_before_accept_window,
        "seen_before_accept_window_but_recovered_later": seen_before_accept_window_but_recovered_later,
    }


def build_report(session_root: Path, *, limit: int | None = None) -> dict[str, Any]:
    session_dirs = sorted(
        [
            path
            for pattern in ("sip-gc-live-sniffer-*", "sip-gc-live-prodready-*", "sip-obs-live-*")
            for path in session_root.glob(pattern)
            if path.is_dir()
        ],
        key=lambda path: path.name,
    )
    if limit is not None:
        session_dirs = session_dirs[-limit:]
    rows = [_derive_row(session_dir) for session_dir in session_dirs]
    observability_rows = [row for row in rows if row["has_observability"]]
    legacy_rows = [row for row in rows if not row["has_observability"]]
    return {
        "session_root": str(session_root),
        "count_total": len(rows),
        "count_observability": len(observability_rows),
        "count_legacy": len(legacy_rows),
        "rows": observability_rows,
        "observability_rows": observability_rows,
        "legacy_rows": legacy_rows,
        "observability_breakdown": _build_observability_breakdown(observability_rows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an ingest timeline report for live Binotel sessions.")
    parser.add_argument(
        "--session-root",
        default=".runtime/binotel-media-bridge",
        help="Root directory containing sip-gc-live-sniffer-* sessions.",
    )
    parser.add_argument(
        "--output-root",
        default=".runtime/reports",
        help="Directory for generated report files.",
    )
    parser.add_argument("--limit", type=int, default=20, help="How many recent sessions to include.")
    args = parser.parse_args()

    session_root = Path(args.session_root).resolve()
    output_root = Path(args.output_root).resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    report = build_report(session_root, limit=args.limit)
    json_path = output_root / "ingest_timeline_report.json"
    csv_path = output_root / "ingest_timeline_report.csv"
    legacy_csv_path = output_root / "ingest_timeline_report_legacy.csv"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "call_id",
                "has_observability",
                "first_audio_mtime",
                "accept_window",
                "verdict",
                "final_verdict",
                "reason",
                "reached_stt",
                "accepted_by_policy",
                "final_accepted",
                "first_skip_reason",
                "later_recovered",
                "final_transcript",
                "semantic_valid_for_stage",
                "semantic_warning",
                "residual_reason_class",
            ],
        )
        writer.writeheader()
        for row in report["rows"]:
            writer.writerow(row)
    with legacy_csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "call_id",
                "has_observability",
                "first_audio_mtime",
                "accept_window",
                "verdict",
                "final_verdict",
                "reason",
                "reached_stt",
                "accepted_by_policy",
                "final_accepted",
                "first_skip_reason",
                "later_recovered",
                "final_transcript",
                "semantic_valid_for_stage",
                "semantic_warning",
                "residual_reason_class",
            ],
        )
        writer.writeheader()
        for row in report["legacy_rows"]:
            writer.writerow(row)

    print(
        json.dumps(
            {
                "json_path": str(json_path),
                "csv_path": str(csv_path),
                "legacy_csv_path": str(legacy_csv_path),
                "count_total": report["count_total"],
                "count_observability": report["count_observability"],
                "count_legacy": report["count_legacy"],
                "observability_breakdown": report["observability_breakdown"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
