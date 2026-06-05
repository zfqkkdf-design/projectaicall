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
from app.text_normalizer import normalize_transcript_text, validate_transcript_text

DEFAULT_DATASET_PATH = PROJECT_ROOT / "quality" / "delivery_capture_mini_set.jsonl"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "delivery_capture_mini_set_report.json"


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def build_request(case: dict[str, Any], normalized_message: str) -> ConversationReplyRequest:
    language = str(case.get("language") or "uk")
    customer = CustomerContext(
        name="Тест",
        phone="+380000000000",
        city=case.get("customer_city"),
        delivery_method=case.get("customer_delivery_method"),
        delivery_branch=case.get("customer_delivery_branch"),
        delivery_address=case.get("customer_delivery_address"),
        payment_method="cod",
    )
    state = ConversationState(
        order_id=str(case.get("id") or "delivery-case"),
        language=language,
        stage=DialogueStage.DELIVERY,
        order_confirmed=True,
        delivery_method=case.get("state_delivery_method"),
        delivery_city=case.get("state_delivery_city"),
        delivery_branch=case.get("state_delivery_branch"),
        delivery_address=case.get("state_delivery_address"),
    )
    return ConversationReplyRequest(
        state=state,
        customer=customer,
        product=ProductContext(
            name="Фен AirStyle Basic",
            description="Базова модель",
            price_uah=1999,
            improved_model_name="AirStyle Pro",
            improved_model_description="Краща модель",
            improved_model_price_uah=2499,
        ),
        user_message=normalized_message,
        objection_examples=["Дорого", "Я подумаю", "Мені вистачить базової моделі"],
        metadata={k: str(v) for k, v in (case.get("metadata") or {}).items()},
    )


def evaluate_case(engine: DialogueEngine, case: dict[str, Any]) -> dict[str, Any]:
    language = str(case.get("language") or "uk")
    message = str(case.get("message") or "")
    normalized_message = normalize_transcript_text(message, language)
    validation_error = validate_transcript_text(
        normalized_message,
        language,
        stage_hint="delivery_capture",
    )

    accepted = validation_error is None
    request = build_request(case, normalized_message)
    response = engine.continue_conversation(request)

    expected_action = str(case.get("expected_action") or "review_delivery_details")
    expected_method = case.get("expected_delivery_method")
    expected_city = case.get("expected_delivery_city")
    expected_branch = case.get("expected_delivery_branch")
    expected_address = case.get("expected_delivery_address")
    expected_point_type = case.get("expected_delivery_point_type")

    passed = accepted and response.suggested_action == expected_action
    reasons: list[str] = []
    if validation_error is not None:
        reasons.append(f"validation_error={validation_error!r}")
    if response.suggested_action != expected_action:
        reasons.append(
            f"expected action={expected_action!r}, got {response.suggested_action!r}"
        )
    if expected_method is not None and response.state.delivery_method != expected_method:
        passed = False
        reasons.append(
            f"expected delivery_method={expected_method!r}, got {response.state.delivery_method!r}"
        )
    if expected_city is not None and response.state.delivery_city != expected_city:
        passed = False
        reasons.append(
            f"expected delivery_city={expected_city!r}, got {response.state.delivery_city!r}"
        )
    if expected_branch is not None and response.state.delivery_branch != expected_branch:
        passed = False
        reasons.append(
            f"expected delivery_branch={expected_branch!r}, got {response.state.delivery_branch!r}"
        )
    if expected_address is not None and response.state.delivery_address != expected_address:
        passed = False
        reasons.append(
            f"expected delivery_address={expected_address!r}, got {response.state.delivery_address!r}"
        )
    if expected_point_type is not None and response.state.delivery_point_type != expected_point_type:
        passed = False
        reasons.append(
            f"expected delivery_point_type={expected_point_type!r}, got {response.state.delivery_point_type!r}"
        )

    required_reply_markers = list(case.get("reply_must_include_any") or [])
    for marker in required_reply_markers:
        if marker not in response.reply:
            passed = False
            reasons.append(f"reply missing fragment {marker!r}")

    return {
        "id": str(case.get("id") or ""),
        "title": str(case.get("title") or ""),
        "message": message,
        "normalized_message": normalized_message,
        "accepted": accepted,
        "validation_error": validation_error,
        "expected_action": expected_action,
        "actual_action": response.suggested_action,
        "expected_delivery_method": expected_method,
        "actual_delivery_method": response.state.delivery_method,
        "expected_delivery_city": expected_city,
        "actual_delivery_city": response.state.delivery_city,
        "expected_delivery_branch": expected_branch,
        "actual_delivery_branch": response.state.delivery_branch,
        "expected_delivery_address": expected_address,
        "actual_delivery_address": response.state.delivery_address,
        "expected_delivery_point_type": expected_point_type,
        "actual_delivery_point_type": response.state.delivery_point_type,
        "reply": response.reply,
        "passed": passed,
        "reasons": reasons,
    }


def build_report(dataset_path: Path, report_path: Path) -> dict[str, Any]:
    engine = DialogueEngine(Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None))
    cases = load_cases(dataset_path)
    results = [evaluate_case(engine, case) for case in cases]
    passed = sum(1 for item in results if item["passed"])
    accepted = sum(1 for item in results if item["accepted"])
    review_delivery_details = sum(1 for item in results if item["actual_action"] == "review_delivery_details")
    report = {
        "dataset_path": str(dataset_path),
        "report_path": str(report_path),
        "summary": {
            "passed": passed,
            "failed": len(results) - passed,
            "total": len(results),
            "accepted": accepted,
            "review_delivery_details": review_delivery_details,
        },
        "fail_cases": [item for item in results if not item["passed"]],
        "results": results,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate deterministic delivery_capture mini-set.")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    args = parser.parse_args()
    report = build_report(Path(args.dataset).resolve(), Path(args.report).resolve())
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
