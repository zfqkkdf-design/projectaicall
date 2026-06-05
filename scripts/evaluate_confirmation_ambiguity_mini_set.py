from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.services.deepgram_service import DeepgramService

DEFAULT_DATASET_PATH = PROJECT_ROOT / "quality" / "first_turn_confirmation_ambiguity_mini_set.jsonl"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "first_turn_confirmation_ambiguity_mini_set_report.json"


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def evaluate_case(service: DeepgramService, case: dict[str, Any]) -> dict[str, Any]:
    primary_transcript = str(case.get("primary_transcript") or "")
    language = str(case.get("language") or "uk")
    head_transcripts = [str(item) for item in case.get("head_transcripts") or []]
    expected_transcript = str(case.get("expected_transcript") or "")
    actual_transcript = service.resolve_order_confirmation_ambiguity(
        primary_transcript=primary_transcript,
        head_transcripts=head_transcripts,
        language=language,
    ) or ""
    passed = actual_transcript == expected_transcript
    reasons: list[str] = []
    if not passed:
        reasons.append(f"expected transcript={expected_transcript!r}, got {actual_transcript!r}")
    return {
        "id": str(case.get("id") or ""),
        "category": str(case.get("category") or ""),
        "primary_transcript": primary_transcript,
        "head_transcripts": head_transcripts,
        "expected_transcript": expected_transcript,
        "actual_transcript": actual_transcript,
        "passed": passed,
        "reasons": reasons,
    }


def build_report(dataset_path: Path, report_path: Path) -> dict[str, Any]:
    service = DeepgramService(Settings(deepgram_api_key="confirmation-ambiguity-mini-set"))
    cases = load_cases(dataset_path)
    results = [evaluate_case(service, case) for case in cases]
    passed = sum(1 for item in results if item["passed"])
    report = {
        "dataset_path": str(dataset_path),
        "report_path": str(report_path),
        "summary": {
            "passed": passed,
            "failed": len(results) - passed,
            "total": len(results),
        },
        "fail_cases": [item for item in results if not item["passed"]],
        "results": results,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate first-turn confirmation ambiguity mini-set.")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    args = parser.parse_args()

    report = build_report(Path(args.dataset).resolve(), Path(args.report).resolve())
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
