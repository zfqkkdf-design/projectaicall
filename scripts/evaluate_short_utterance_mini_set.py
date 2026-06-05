from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.services.deepgram_service import DeepgramService

DEFAULT_DATASET_PATH = PROJECT_ROOT / "quality" / "short_utterance_mini_set.jsonl"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "short_utterance_mini_set_report.json"


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def normalize_transcript(value: str | None) -> str:
    return str(value or "").strip().lower()


def evaluate_case(service: DeepgramService, case: dict[str, Any]) -> dict[str, Any]:
    stage_hint = str(case.get("stage_hint") or "").strip().lower()
    requested_language = str(case.get("requested_language") or "uk").strip().lower()
    attempts: list[dict[str, Any]] = []
    for candidate in case.get("candidates") or []:
        transcript = str(candidate.get("transcript") or "").strip()
        detected_language = candidate.get("detected_language")
        confidence = candidate.get("confidence")
        attempts.append(
            {
                "transcript": transcript,
                "detected_language": detected_language,
                "confidence": confidence,
                "score": service._score_transcription_attempt(
                    transcript=transcript,
                    detected_language=detected_language,
                    confidence=confidence,
                    requested_language=requested_language,
                    stage_hint=stage_hint,
                ),
            }
        )

    ranked = service._reevaluate_top_candidates(attempts, stage_hint)
    best_attempt = ranked[0] if ranked else {"transcript": "", "detected_language": None, "confidence": None, "score": -100.0}
    best_transcript = str(best_attempt.get("transcript") or "").strip()
    best_confidence = best_attempt.get("confidence")
    rejected = not best_transcript or service._should_reject_low_confidence(
        transcript=best_transcript,
        confidence=best_confidence,
        requested_language=requested_language,
        detected_language=best_attempt.get("detected_language"),
        stage_hint=stage_hint,
    )
    accepted = not rejected
    expected_accept = bool(case.get("expected_accept"))
    expected_transcript = normalize_transcript(case.get("expected_transcript"))
    transcript_match = normalize_transcript(best_transcript) == expected_transcript
    passed = accepted == expected_accept and (not expected_accept or transcript_match)
    reasons: list[str] = []
    if accepted != expected_accept:
        reasons.append(f"expected accept={expected_accept}, got {accepted}")
    if expected_accept and not transcript_match:
        reasons.append(f"expected transcript={expected_transcript!r}, got {normalize_transcript(best_transcript)!r}")
    return {
        "id": case["id"],
        "category": case.get("category"),
        "stage_hint": stage_hint,
        "passed": passed,
        "expected_accept": expected_accept,
        "accepted": accepted,
        "expected_transcript": expected_transcript,
        "actual_transcript": best_transcript,
        "detected_language": best_attempt.get("detected_language"),
        "confidence": best_confidence,
        "score": best_attempt.get("score"),
        "reasons": reasons,
    }


def build_report(dataset_path: Path, report_path: Path) -> dict[str, Any]:
    service = DeepgramService(Settings(deepgram_api_key="offline-mini-set"))
    cases = load_cases(dataset_path)
    results = [evaluate_case(service, case) for case in cases]
    passed = sum(1 for item in results if item["passed"])
    failed_cases = [item for item in results if not item["passed"]]
    stage_breakdown = Counter(item["stage_hint"] for item in results if item["passed"])
    category_breakdown = Counter(item["category"] for item in results if item["passed"])
    report = {
        "dataset_path": str(dataset_path),
        "report_path": str(report_path),
        "summary": {
            "passed": passed,
            "failed": len(results) - passed,
            "total": len(results),
        },
        "stage_breakdown": dict(stage_breakdown),
        "category_breakdown": dict(category_breakdown),
        "fail_cases": failed_cases,
        "results": results,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate deterministic ultra-short phone utterance mini-set.")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    args = parser.parse_args()

    report = build_report(Path(args.dataset).resolve(), Path(args.report).resolve())
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
