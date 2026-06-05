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
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine

DEFAULT_DATASET_PATH = PROJECT_ROOT / "quality" / "first_turn_confirmation_semantic_gate.jsonl"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "first_turn_confirmation_semantic_gate_report.json"


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def build_request(case: dict[str, Any]) -> ConversationReplyRequest:
    language = str(case.get("language") or "uk")
    return ConversationReplyRequest(
        state=ConversationState(order_id=str(case.get("id") or "gate-case"), language=language, stage=DialogueStage.ORDER_CONFIRMATION),
        customer=CustomerContext(
            name="Тест",
            phone="+380000000000",
            payment_method="cod",
        ),
        product=ProductContext(
            name="Фен AirStyle Basic",
            description="Базова модель",
            price_uah=1999,
            improved_model_name="AirStyle Pro",
            improved_model_description="Краща модель",
            improved_model_price_uah=2499,
        ),
        user_message=str(case.get("message") or ""),
    )


def evaluate_case(engine: DialogueEngine, case: dict[str, Any]) -> dict[str, Any]:
    request = build_request(case)
    response = engine.continue_conversation(request)
    interpreted = engine._interpret_user_turn(request.state, request.user_message)
    expected_class = str(case.get("expected_class") or "")
    expected_action = str(case.get("expected_action") or "")
    expected_order_confirmed = bool(case.get("expected_order_confirmed"))
    actual_class = str(interpreted.order_confirmation_class or "")
    actual_action = str(response.suggested_action or "")
    actual_order_confirmed = bool(response.state.order_confirmed)
    passed = (
        actual_class == expected_class
        and actual_action == expected_action
        and actual_order_confirmed == expected_order_confirmed
    )
    reasons: list[str] = []
    if actual_class != expected_class:
        reasons.append(f"expected class={expected_class!r}, got {actual_class!r}")
    if actual_action != expected_action:
        reasons.append(f"expected action={expected_action!r}, got {actual_action!r}")
    if actual_order_confirmed != expected_order_confirmed:
        reasons.append(
            f"expected order_confirmed={expected_order_confirmed!r}, got {actual_order_confirmed!r}"
        )
    return {
        "id": str(case.get("id") or ""),
        "message": request.user_message,
        "expected_class": expected_class,
        "actual_class": actual_class,
        "expected_action": expected_action,
        "actual_action": actual_action,
        "expected_order_confirmed": expected_order_confirmed,
        "actual_order_confirmed": actual_order_confirmed,
        "passed": passed,
        "reasons": reasons,
    }


def build_report(dataset_path: Path, report_path: Path) -> dict[str, Any]:
    engine = DialogueEngine(Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None))
    cases = load_cases(dataset_path)
    results = [evaluate_case(engine, case) for case in cases]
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
    parser = argparse.ArgumentParser(description="Evaluate deterministic first-turn confirmation semantic gate.")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    args = parser.parse_args()
    report = build_report(Path(args.dataset).resolve(), Path(args.report).resolve())
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
