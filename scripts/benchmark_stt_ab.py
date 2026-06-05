from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import HTTPException

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, ProductContext
from app.services.deepgram_service import DeepgramService
from app.services.dialogue_engine import DialogueEngine
from app.text_normalizer import normalize_transcript_text, validate_transcript_text
from scripts.elevenlabs_realtime_stt_poc import (
    CandidateCase,
    _discover_candidate_cases,
    _run_realtime_case,
)


DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / ".runtime" / "binotel-media-bridge"
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / ".runtime" / "reports" / "stt-ab-benchmark"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="A/B benchmark: current Deepgram batch vs ElevenLabs realtime STT.")
    parser.add_argument("--runtime-root", type=Path, default=DEFAULT_RUNTIME_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--case-filter", default=None)
    parser.add_argument("--elevenlabs-chunk-ms", type=int, default=200)
    parser.add_argument("--elevenlabs-min-stream-seconds", type=float, default=2.2)
    parser.add_argument("--elevenlabs-pace", type=float, default=1.0)
    parser.add_argument("--elevenlabs-max-wait-seconds", type=float, default=8.0)
    return parser.parse_args()


def _load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if isinstance(payload, dict):
            rows.append(payload)
    return rows


def _load_request_context(session_dir: Path) -> dict[str, Any]:
    bootstrap = _load_json(session_dir / "session-bootstrap.json")
    bootstrap_payload = bootstrap.get("bootstrap") if isinstance(bootstrap.get("bootstrap"), dict) else bootstrap
    conversation_start = bootstrap_payload.get("conversation_start") or {}
    return {
        "state": conversation_start.get("state") or {},
        "customer": bootstrap_payload.get("customer") or {},
        "product": bootstrap_payload.get("product") or {},
    }


def _build_request(case: CandidateCase, transcript: str) -> ConversationReplyRequest:
    context = _load_request_context(Path(case.session_dir))
    return ConversationReplyRequest(
        state=ConversationState.model_validate(context["state"]),
        customer=CustomerContext.model_validate(context["customer"]),
        product=ProductContext.model_validate(context["product"]),
        user_message=transcript,
    )


def _classify_expected_case(engine: DialogueEngine, case: CandidateCase) -> dict[str, str]:
    context = _load_request_context(Path(case.session_dir))
    state = ConversationState.model_validate(context["state"])
    interpreted = engine._interpret_user_turn(state, case.expected_transcript)
    business_class = engine._classify_order_confirmation_business_class(
        state,
        interpreted,
    ) or "unclassified"
    category = "noisy_first_turn"
    lowered = case.expected_transcript.strip().lower()
    if business_class == "doubtful_asr_greeting":
        category = "doubtful_greeting"
    elif business_class == "listening_ack_only":
        category = "ack_only"
    elif business_class == "confirmed_order_relevant":
        if lowered in {"так", "так.", "да", "да."}:
            category = "short_yes"
        else:
            category = "short_yes"
    return {
        "expected_business_class": business_class,
        "category": category,
    }


def _evaluate_transcript(
    engine: DialogueEngine,
    case: CandidateCase,
    transcript: str,
) -> dict[str, Any]:
    request = _build_request(case, transcript)
    interpreted = engine._interpret_user_turn(request.state, request.user_message)
    actual_business_class = interpreted.order_confirmation_class or engine._classify_order_confirmation_business_class(
        request.state,
        interpreted,
    ) or "unclassified"
    response = engine.continue_conversation(request)
    return {
        "actual_business_class": actual_business_class,
        "response_suggested_action": response.suggested_action,
        "response_stage": response.state.stage,
        "response_order_confirmed": response.state.order_confirmed,
        "response_reply": response.reply,
    }


def _semantic_outcome(
    *,
    expected_business_class: str,
    actual_business_class: str,
    response_order_confirmed: bool,
) -> dict[str, Any]:
    semantic_correct = actual_business_class == expected_business_class
    false_confirm_order = expected_business_class != "confirmed_order_relevant" and bool(response_order_confirmed)
    return {
        "semantic_correct": semantic_correct,
        "false_confirm_order": false_confirm_order,
    }


async def _run_deepgram_case(
    service: DeepgramService,
    engine: DialogueEngine,
    case: CandidateCase,
    expected_business_class: str,
) -> dict[str, Any]:
    audio_path = Path(case.audio_path)
    mime_type, _ = mimetypes.guess_type(audio_path.name)
    started_at = time.perf_counter()
    error: dict[str, Any] | None = None
    raw_transcript = ""
    detected_language = case.language
    validation_error: str | None = None
    try:
        raw_transcript, detected_language = await service.transcribe(
            audio_bytes=audio_path.read_bytes(),
            mime_type=mime_type or "audio/wav",
            language=case.language,
            stage_hint=case.stage,
        )
        normalization_language = detected_language if detected_language in {"uk", "ru"} else case.language
        normalized_transcript = normalize_transcript_text(raw_transcript, normalization_language)
        validation_error = validate_transcript_text(
            normalized_transcript,
            normalization_language,
            stage_hint=case.stage,
        )
    except HTTPException as exc:
        normalized_transcript = ""
        validation_error = str(exc.detail)
        error = {"status_code": exc.status_code, "detail": str(exc.detail)}
    finished_at = time.perf_counter()
    evaluation = _evaluate_transcript(engine, case, normalized_transcript) if normalized_transcript else {
        "actual_business_class": "invalid",
        "response_suggested_action": None,
        "response_stage": None,
        "response_order_confirmed": False,
        "response_reply": "",
    }
    semantic = _semantic_outcome(
        expected_business_class=expected_business_class,
        actual_business_class=str(evaluation["actual_business_class"]),
        response_order_confirmed=bool(evaluation["response_order_confirmed"]),
    )
    return {
        "provider": "deepgram_batch",
        "raw_transcript": raw_transcript,
        "final_transcript": normalized_transcript,
        "detected_language": detected_language,
        "audio_seen_to_first_partial_ms": None,
        "audio_seen_to_committed_ms": None,
        "audio_seen_to_final_transcript_ms": round((finished_at - started_at) * 1000, 1),
        "validation_error": validation_error,
        "error": error,
        **evaluation,
        **semantic,
    }


def _last_latency_from_events(events: list[dict[str, Any]], message_types: set[str]) -> float | None:
    matching = [
        float(item.get("_received_after_ms"))
        for item in events
        if str(item.get("message_type") or "") in message_types and isinstance(item.get("_received_after_ms"), (int, float))
    ]
    if not matching:
        return None
    return round(max(matching), 1)


async def _run_elevenlabs_case(
    engine: DialogueEngine,
    case: CandidateCase,
    expected_business_class: str,
    case_dir: Path,
    args: argparse.Namespace,
) -> dict[str, Any]:
    summary = await _run_realtime_case(
        api_key=Settings().elevenlabs_api_key or "",
        case=case,
        output_dir=case_dir,
        language_override=None,
        chunk_ms=args.elevenlabs_chunk_ms,
        min_stream_seconds=args.elevenlabs_min_stream_seconds,
        pace=args.elevenlabs_pace,
        max_wait_seconds=args.elevenlabs_max_wait_seconds,
    )
    all_events = _load_jsonl(case_dir / "all_events.jsonl")
    final_transcript = str(summary.get("final_committed_text") or summary.get("final_partial_text") or "").strip()
    evaluation = _evaluate_transcript(engine, case, final_transcript) if final_transcript else {
        "actual_business_class": "invalid",
        "response_suggested_action": None,
        "response_stage": None,
        "response_order_confirmed": False,
        "response_reply": "",
    }
    semantic = _semantic_outcome(
        expected_business_class=expected_business_class,
        actual_business_class=str(evaluation["actual_business_class"]),
        response_order_confirmed=bool(evaluation["response_order_confirmed"]),
    )
    return {
        "provider": "elevenlabs_realtime",
        "raw_transcript": final_transcript,
        "final_transcript": final_transcript,
        "detected_language": None,
        "audio_seen_to_first_partial_ms": summary.get("first_partial_latency_ms"),
        "audio_seen_to_committed_ms": summary.get("first_committed_latency_ms"),
        "audio_seen_to_final_transcript_ms": _last_latency_from_events(
            all_events,
            {"committed_transcript", "committed_transcript_with_timestamps"},
        )
        or summary.get("first_committed_latency_ms"),
        "validation_error": None,
        "error": summary.get("error"),
        "partial_count": summary.get("partial_count"),
        "committed_count": summary.get("committed_count"),
        **evaluation,
        **semantic,
    }


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 1)
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    weight = index - lower
    value = ordered[lower] * (1 - weight) + ordered[upper] * weight
    return round(value, 1)


def _numeric(values: list[Any]) -> list[float]:
    return [float(item) for item in values if isinstance(item, (int, float))]


def _build_provider_summary(rows: list[dict[str, Any]], provider: str) -> dict[str, Any]:
    provider_rows = [row for row in rows if row["provider"] == provider]
    final_latencies = _numeric([row.get("audio_seen_to_final_transcript_ms") for row in provider_rows])
    first_partial = _numeric([row.get("audio_seen_to_first_partial_ms") for row in provider_rows])
    committed = _numeric([row.get("audio_seen_to_committed_ms") for row in provider_rows])
    semantic_correct = sum(1 for row in provider_rows if row.get("semantic_correct"))
    false_confirms = sum(1 for row in provider_rows if row.get("false_confirm_order"))
    by_category = Counter(str(row.get("category") or "unknown") for row in provider_rows)
    return {
        "case_count": len(provider_rows),
        "categories": dict(by_category),
        "audio_seen_to_first_partial_ms": {
            "median": _percentile(first_partial, 0.5),
            "p90": _percentile(first_partial, 0.9),
            "worst": round(max(first_partial), 1) if first_partial else None,
        },
        "audio_seen_to_committed_ms": {
            "median": _percentile(committed, 0.5),
            "p90": _percentile(committed, 0.9),
            "worst": round(max(committed), 1) if committed else None,
        },
        "audio_seen_to_final_transcript_ms": {
            "median": _percentile(final_latencies, 0.5),
            "p90": _percentile(final_latencies, 0.9),
            "worst": round(max(final_latencies), 1) if final_latencies else None,
        },
        "semantic_correct_cases": semantic_correct,
        "semantic_correct_rate": round(semantic_correct / len(provider_rows), 3) if provider_rows else None,
        "false_confirm_order_cases": false_confirms,
        "false_confirm_order_rate": round(false_confirms / len(provider_rows), 3) if provider_rows else None,
    }


def _worst_cases(rows: list[dict[str, Any]], provider: str, metric_key: str, limit: int = 3) -> list[dict[str, Any]]:
    provider_rows = [row for row in rows if row["provider"] == provider and isinstance(row.get(metric_key), (int, float))]
    provider_rows.sort(key=lambda item: float(item.get(metric_key) or 0), reverse=True)
    return [
        {
            "session": item["session"],
            "audio_dump": item["audio_dump"],
            "category": item["category"],
            metric_key: item[metric_key],
            "final_transcript": item["final_transcript"],
            "expected_business_class": item["expected_business_class"],
            "actual_business_class": item["actual_business_class"],
            "false_confirm_order": item["false_confirm_order"],
        }
        for item in provider_rows[:limit]
    ]


def _build_verdict(summary: dict[str, Any]) -> str:
    deepgram = summary["providers"]["deepgram_batch"]
    elevenlabs = summary["providers"]["elevenlabs_realtime"]
    deepgram_final = deepgram["audio_seen_to_final_transcript_ms"]["median"]
    elevenlabs_final = elevenlabs["audio_seen_to_final_transcript_ms"]["median"]
    elevenlabs_partial = elevenlabs["audio_seen_to_first_partial_ms"]["median"]
    faster = (
        isinstance(elevenlabs_partial, (int, float))
        and isinstance(deepgram_final, (int, float))
        and elevenlabs_partial < deepgram_final
    )
    semantic_rate = elevenlabs["semantic_correct_rate"]
    safe = (
        elevenlabs["false_confirm_order_cases"] == 0
        and isinstance(semantic_rate, (int, float))
        and semantic_rate >= 0.9
    )
    if faster and safe:
        return "faster and safe"
    if faster and not safe:
        return "faster but unsafe"
    if isinstance(elevenlabs_final, (int, float)) and isinstance(deepgram_final, (int, float)) and elevenlabs_final < deepgram_final and safe:
        return "faster and safe"
    return "not worth it"


def _write_markdown_report(report: dict[str, Any], output_path: Path) -> None:
    providers = report["providers"]
    lines = [
        "# STT A/B benchmark",
        "",
        f"- Verdict: **{report['verdict']}**",
        f"- Cases: **{report['case_count']}**",
        "",
        "## Summary",
        "",
        "| Provider | first_partial median ms | committed median ms | final median ms | semantic correct | false confirm_order |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for provider_name, provider_summary in providers.items():
        lines.append(
            "| {provider} | {partial} | {committed} | {final} | {semantic}/{cases} | {false_confirms}/{cases} |".format(
                provider=provider_name,
                partial=provider_summary["audio_seen_to_first_partial_ms"]["median"] or "n/a",
                committed=provider_summary["audio_seen_to_committed_ms"]["median"] or "n/a",
                final=provider_summary["audio_seen_to_final_transcript_ms"]["median"] or "n/a",
                semantic=provider_summary["semantic_correct_cases"],
                false_confirms=provider_summary["false_confirm_order_cases"],
                cases=provider_summary["case_count"],
            )
        )
    lines.extend(
        [
            "",
            "## Worst Cases",
            "",
            "### Deepgram",
            "",
            json.dumps(report["worst_cases"]["deepgram_batch"], ensure_ascii=False, indent=2),
            "",
            "### ElevenLabs",
            "",
            json.dumps(report["worst_cases"]["elevenlabs_realtime"], ensure_ascii=False, indent=2),
            "",
        ]
    )
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _async_main(args: argparse.Namespace) -> int:
    settings = Settings()
    if not settings.elevenlabs_api_key:
        raise SystemExit("ELEVENLABS_API_KEY is not configured")
    if not settings.deepgram_api_key:
        raise SystemExit("DEEPGRAM_API_KEY is not configured")

    cases = _discover_candidate_cases(args.runtime_root, args.limit, args.case_filter)
    if not cases:
        raise SystemExit("No benchmark cases found")

    deepgram_service = DeepgramService(settings)
    engine = DialogueEngine(Settings(openai_api_key=None, anthropic_api_key=None, llm_provider="none"))
    run_dir = args.output_root / f"run-{int(time.time())}"
    run_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    for index, case in enumerate(cases, start=1):
        expected = _classify_expected_case(engine, case)
        deepgram_row = await _run_deepgram_case(
            deepgram_service,
            engine,
            case,
            expected_business_class=expected["expected_business_class"],
        )
        eleven_dir = run_dir / "elevenlabs" / f"{index:02d}-{Path(case.session_dir).name}"
        elevenlabs_row = await _run_elevenlabs_case(
            engine,
            case,
            expected_business_class=expected["expected_business_class"],
            case_dir=eleven_dir,
            args=args,
        )
        common = {
            "session": Path(case.session_dir).name,
            "session_dir": case.session_dir,
            "audio_dump": case.audio_dump,
            "audio_path": case.audio_path,
            "expected_transcript": case.expected_transcript,
            "expected_business_class": expected["expected_business_class"],
            "category": expected["category"],
        }
        rows.append({**common, **deepgram_row})
        rows.append({**common, **elevenlabs_row})

    results_jsonl = run_dir / "results.jsonl"
    results_jsonl.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )

    report = {
        "run_dir": str(run_dir),
        "case_count": len(cases),
        "providers": {
            "deepgram_batch": _build_provider_summary(rows, "deepgram_batch"),
            "elevenlabs_realtime": _build_provider_summary(rows, "elevenlabs_realtime"),
        },
        "worst_cases": {
            "deepgram_batch": _worst_cases(rows, "deepgram_batch", "audio_seen_to_final_transcript_ms"),
            "elevenlabs_realtime": _worst_cases(rows, "elevenlabs_realtime", "audio_seen_to_final_transcript_ms"),
        },
        "coverage": dict(Counter(str(row["category"]) for row in rows if row["provider"] == "deepgram_batch")),
        "verdict": "",
    }
    report["verdict"] = _build_verdict(report)

    report_path = run_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _write_markdown_report(report, run_dir / "report.md")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    args = parse_args()
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
