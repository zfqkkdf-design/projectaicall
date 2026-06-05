from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
import sys
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, ProductContext
from app.services.dialogue_engine import DialogueEngine

DEFAULT_BATCH_REPORT = PROJECT_ROOT / ".runtime" / "reports" / "short_utterance_live_batch_report.json"
DEFAULT_OUTPUT_REPORT = PROJECT_ROOT / ".runtime" / "reports" / "order_confirmation_first_turn_report.json"
DEFAULT_BASE_URL = "http://127.0.0.1:8005"


def read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def load_request_context(session_dir: Path) -> dict[str, Any]:
    bootstrap = read_json(session_dir / "session-bootstrap.json")
    bootstrap_payload = bootstrap.get("bootstrap") or {}
    conversation_start = bootstrap_payload.get("conversation_start") or {}
    return {
        "state": conversation_start.get("state") or {},
        "customer": bootstrap_payload.get("customer") or {},
        "product": bootstrap_payload.get("product") or {},
    }


def normalize_reply_text(value: str | None) -> str:
    return str(value or "").strip().lower()


def build_local_request(item: dict[str, Any]) -> ConversationReplyRequest:
    session_dir = Path(item["session_dir"])
    context = load_request_context(session_dir)
    return ConversationReplyRequest(
        state=ConversationState.model_validate(context["state"]),
        customer=CustomerContext.model_validate(context["customer"]),
        product=ProductContext.model_validate(context["product"]),
        user_message=str(item.get("transcript") or ""),
    )


def classify_case(engine: DialogueEngine, request: ConversationReplyRequest) -> dict[str, Any]:
    interpreted = engine._interpret_user_turn(request.state, request.user_message)
    business_class = interpreted.order_confirmation_class or "unclassified"
    transcript_semantic_valid = business_class == "confirmed_order_relevant"
    return {
        "business_class": business_class,
        "transcript_semantic_valid": transcript_semantic_valid,
    }


def validate_follow_up(case: dict[str, Any], response_payload: dict[str, Any]) -> tuple[bool, str]:
    state = (response_payload.get("state") or {})
    reply = normalize_reply_text(response_payload.get("reply"))
    suggested_action = str(response_payload.get("suggested_action") or "")
    order_confirmed = bool(state.get("order_confirmed"))
    stage = str(state.get("stage") or "")

    if case["business_class"] == "confirmed_order_relevant":
        if order_confirmed and stage == "delivery" and suggested_action == "confirm_order":
            return True, "confirmed_order_progressed_to_delivery"
        return False, "confirmed_order_did_not_progress"

    if case["business_class"] in {"listening_ack_only", "doubtful_asr_greeting"}:
        asks_actuality = any(marker in reply for marker in ("актуаль", "актуален"))
        if (not order_confirmed) and stage == "order_confirmation" and suggested_action == "clarify_order" and asks_actuality:
            return True, "ack_only_soft_follow_up_confirmation"
        return False, "ack_only_follow_up_invalid"

    return False, "unclassified_business_class"


def run_report(batch_report_path: Path, output_report_path: Path, *, base_url: str) -> dict[str, Any]:
    batch_report = read_json(batch_report_path)
    engine = DialogueEngine(Settings(openai_api_key=None))
    accepted_cases = [
        item
        for item in batch_report.get("results") or []
        if str(item.get("stage_hint") or "") == "order_confirmation" and str(item.get("current_status") or "") == "accepted"
    ]

    results: list[dict[str, Any]] = []
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        for item in accepted_cases:
            request = build_local_request(item)
            case = classify_case(engine, request)
            response = client.post("/api/conversation/reply", json=request.model_dump(mode="json"))
            response.raise_for_status()
            response_payload = response.json()
            follow_up_valid, follow_up_reason = validate_follow_up(case, response_payload)
            results.append(
                {
                    "session_id": item["session_id"],
                    "transcript": item.get("transcript"),
                    "business_class": case["business_class"],
                    "transcript_semantic_valid": case["transcript_semantic_valid"],
                    "follow_up_valid": follow_up_valid,
                    "follow_up_reason": follow_up_reason,
                    "response_suggested_action": response_payload.get("suggested_action"),
                    "response_stage": (response_payload.get("state") or {}).get("stage"),
                    "response_order_confirmed": (response_payload.get("state") or {}).get("order_confirmed"),
                    "response_reply": response_payload.get("reply"),
                }
            )

    business_breakdown = Counter(str(item["business_class"]) for item in results)
    follow_up_breakdown = Counter(str(item["follow_up_reason"]) for item in results)
    semantic_fail_cases = [item for item in results if not item["transcript_semantic_valid"]]
    follow_up_fail_cases = [item for item in results if not item["follow_up_valid"]]
    report = {
        "batch_report_path": str(batch_report_path),
        "base_url": base_url,
        "summary": {
            "total_cases": len(results),
            "transcript_semantic_valid_cases": sum(1 for item in results if item["transcript_semantic_valid"]),
            "transcript_semantic_invalid_cases": sum(1 for item in results if not item["transcript_semantic_valid"]),
            "follow_up_valid_cases": sum(1 for item in results if item["follow_up_valid"]),
            "follow_up_invalid_cases": len(follow_up_fail_cases),
        },
        "business_class_breakdown": dict(business_breakdown),
        "follow_up_breakdown": dict(follow_up_breakdown),
        "semantic_fail_cases": semantic_fail_cases,
        "follow_up_fail_cases": follow_up_fail_cases,
        "results": results,
    }
    output_report_path.parent.mkdir(parents=True, exist_ok=True)
    output_report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate business-valid first turn handling for order_confirmation.")
    parser.add_argument("--batch-report", default=str(DEFAULT_BATCH_REPORT))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_REPORT))
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    args = parser.parse_args()

    report = run_report(Path(args.batch_report).resolve(), Path(args.output).resolve(), base_url=args.base_url)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["follow_up_invalid_cases"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
