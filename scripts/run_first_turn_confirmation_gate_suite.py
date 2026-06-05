from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
import sys
from typing import Any
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
DEFAULT_REPORT_PATH = PROJECT_ROOT / ".runtime" / "reports" / "order_confirmation_first_turn_report.json"
DEFAULT_OUTPUT_PATH = PROJECT_ROOT / "first_turn_confirmation_gate_suite_report.json"

UNITTEST_MODULES = [
    "tests.test_asr_language",
    "tests.test_short_utterance_live_batch",
    "tests.test_order_confirmation_first_turn_semantics",
    "tests.test_dialogue_engine_guardrails",
    "tests.test_binotel_baresip_audio_worker",
]

SCRIPT_COMMANDS = [
    "scripts.evaluate_confirmation_ambiguity_mini_set",
    "scripts.evaluate_first_turn_confirmation_semantic_gate",
]


def run_script_step(module_name: str) -> dict[str, Any]:
    module = importlib.import_module(module_name)
    report = module.build_report(module.DEFAULT_DATASET_PATH, module.DEFAULT_REPORT_PATH)
    return {
        "command": module_name,
        "exit_code": 0 if report["summary"]["failed"] == 0 else 1,
        "passed": report["summary"]["failed"] == 0,
        "summary": report["summary"],
        "report_path": str(module.DEFAULT_REPORT_PATH),
    }


def run_unittest_step() -> dict[str, Any]:
    module_results: list[dict[str, Any]] = []
    for module_name in UNITTEST_MODULES:
        suite = unittest.defaultTestLoader.loadTestsFromName(module_name)
        result = unittest.TestResult()
        suite.run(result)
        module_results.append(
            {
                "module": module_name,
                "tests_run": result.testsRun,
                "failures": len(result.failures),
                "errors": len(result.errors),
                "passed": result.wasSuccessful(),
            }
        )
    return {
        "command": "unittest <first-turn modules>",
        "exit_code": 0 if all(item["passed"] for item in module_results) else 1,
        "passed": all(item["passed"] for item in module_results),
        "module_results": module_results,
    }


def load_report(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def evaluate_baseline(path: Path, *, min_confirmed_order_relevant: int, max_follow_up_invalid_cases: int) -> dict[str, Any]:
    report = load_report(path)
    summary = report.get("summary") or {}
    breakdown = report.get("business_class_breakdown") or {}
    confirmed_order_relevant = int(breakdown.get("confirmed_order_relevant") or 0)
    follow_up_invalid_cases = int(summary.get("follow_up_invalid_cases") or 0)
    passed = (
        confirmed_order_relevant >= min_confirmed_order_relevant
        and follow_up_invalid_cases <= max_follow_up_invalid_cases
    )
    reasons: list[str] = []
    if confirmed_order_relevant < min_confirmed_order_relevant:
        reasons.append(
            f"confirmed_order_relevant {confirmed_order_relevant} < {min_confirmed_order_relevant}"
        )
    if follow_up_invalid_cases > max_follow_up_invalid_cases:
        reasons.append(
            f"follow_up_invalid_cases {follow_up_invalid_cases} > {max_follow_up_invalid_cases}"
        )
    return {
        "report_path": str(path),
        "confirmed_order_relevant": confirmed_order_relevant,
        "follow_up_invalid_cases": follow_up_invalid_cases,
        "passed": passed,
        "reasons": reasons,
    }


def build_report(
    *,
    output_path: Path,
    report_path: Path,
    min_confirmed_order_relevant: int,
    max_follow_up_invalid_cases: int,
) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [run_unittest_step()]
    for module_name in SCRIPT_COMMANDS:
        steps.append(run_script_step(module_name))

    baseline_check = evaluate_baseline(
        report_path,
        min_confirmed_order_relevant=min_confirmed_order_relevant,
        max_follow_up_invalid_cases=max_follow_up_invalid_cases,
    )
    passed_steps = sum(1 for step in steps if step["passed"])
    overall_passed = passed_steps == len(steps) and baseline_check["passed"]
    report = {
        "output_path": str(output_path),
        "baseline_report_path": str(report_path),
        "summary": {
            "steps_passed": passed_steps,
            "steps_failed": len(steps) - passed_steps,
            "total_steps": len(steps),
            "baseline_passed": baseline_check["passed"],
            "overall_passed": overall_passed,
        },
        "steps": steps,
        "baseline_check": baseline_check,
    }
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run stable first-turn confirmation semantic gate suite.")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    parser.add_argument("--min-confirmed-order-relevant", type=int, default=11)
    parser.add_argument("--max-follow-up-invalid-cases", type=int, default=0)
    args = parser.parse_args()

    report = build_report(
        output_path=Path(args.output).resolve(),
        report_path=Path(args.report).resolve(),
        min_confirmed_order_relevant=args.min_confirmed_order_relevant,
        max_follow_up_invalid_cases=args.max_follow_up_invalid_cases,
    )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
