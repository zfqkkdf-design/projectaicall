#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent
GOLDEN_SET_PATH = PROJECT_ROOT / "quality" / "golden_set.jsonl"
CONFUSION_SET_PATH = PROJECT_ROOT / "quality" / "confusion_set.jsonl"
GOLDEN_REPORT_PATH = PROJECT_ROOT / "eval_golden_report.json"
CONFUSION_REPORT_PATH = PROJECT_ROOT / "eval_confusion_report.json"
VENV_PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"

if (
    VENV_PYTHON.exists()
    and Path(sys.prefix).resolve() != (PROJECT_ROOT / ".venv").resolve()
    and os.environ.get("EVAL_RUNNER_BOOTSTRAPPED") != "1"
):
    env = dict(os.environ)
    env["EVAL_RUNNER_BOOTSTRAPPED"] = "1"
    os.execve(str(VENV_PYTHON), [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]], env)

from app.config import Settings
from app.models import (
    ConversationReplyRequest,
    ConversationStartRequest,
    ConversationState,
    CustomerContext,
    DialogueStage,
    ProductContext,
)
from app.services.dialogue_engine import DialogueEngine

DEFAULT_CUSTOMER = {
    "name": "Олена",
    "city": None,
    "delivery_method": None,
}

DEFAULT_PRODUCT = {
    "name": "Фен AirStyle Basic",
    "description": "",
    "price_uah": 1999,
    "improved_model_name": "AirStyle Pro",
    "improved_model_description": "має потужніший мотор і кращу укладку",
    "improved_model_price_uah": 2499,
}

DEFAULT_OBJECTIONS = [
    "Дорого",
    "Я подумаю",
    "Мені вистачить базової моделі",
]

ZERO_METRICS = {
    "intent_hits": 0,
    "intent_total": 0,
    "carrier_hits": 0,
    "carrier_total": 0,
    "confirmation_hits": 0,
    "confirmation_total": 0,
}


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def make_engine(mode: str = "deterministic") -> DialogueEngine:
    settings = Settings(demo_mode=False, openai_api_key=None, llm_provider="none")
    engine = DialogueEngine(settings)
    if mode == "deterministic":
        # Eval must never depend on live LLM quota. Force offline rule-based behavior.
        engine.client = None
    return engine


def build_start_request(case: dict[str, Any], order_id: str) -> ConversationStartRequest:
    customer_payload = {**DEFAULT_CUSTOMER, **case.get("customer", {})}
    product_payload = {**DEFAULT_PRODUCT, **case.get("product", {})}
    return ConversationStartRequest(
        order_id=order_id,
        language=case.get("language", "uk"),
        customer=CustomerContext(**customer_payload),
        product=ProductContext(**product_payload),
        objection_examples=case.get("objection_examples", DEFAULT_OBJECTIONS),
    )


def apply_initial_state(state: ConversationState, initial_state: dict[str, Any] | None) -> ConversationState:
    if not initial_state:
        return state
    patch = dict(initial_state)
    if "transcript" in patch and not isinstance(patch["transcript"], list):
        patch.pop("transcript")
    return state.model_copy(update=patch)


def continue_once(
    engine: DialogueEngine,
    state: ConversationState,
    start_request: ConversationStartRequest,
    user_message: str,
):
    return engine.continue_conversation(
        ConversationReplyRequest(
            state=state,
            customer=start_request.customer,
            product=start_request.product,
            user_message=user_message,
            objection_examples=start_request.objection_examples,
        )
    )


def empty_metrics() -> dict[str, int]:
    return dict(ZERO_METRICS)


def merge_metrics(target: dict[str, int], update: dict[str, int]) -> None:
    for key, value in update.items():
        target[key] += value


def format_metric_summary(hits: int, total: int) -> dict[str, Any]:
    rate = (hits / total) if total else None
    return {
        "hits": hits,
        "total": total,
        "rate": rate,
    }


def contains_required(reply: str, case: dict[str, Any]) -> tuple[bool, str | None]:
    must_include = case.get("must_include", [])
    must_include_any = case.get("must_include_any", [])
    must_not_contain = case.get("must_not_contain", [])
    must_not_include_any = case.get("must_not_include_any", [])

    for token in must_include:
        if token not in reply:
            return False, f"missing required token: {token}"
    if must_include_any and not any(token in reply for token in must_include_any):
        return False, f"missing any of required tokens: {must_include_any}"
    for token in must_not_contain:
        if token in reply:
            return False, f"contains forbidden token: {token}"
    for token in must_not_include_any:
        if token in reply:
            return False, f"contains forbidden token: {token}"
    return True, None


def state_matches(actual_state: ConversationState, expected_state: dict[str, Any] | None) -> tuple[bool, str | None]:
    if not expected_state:
        return True, None
    for key, expected_value in expected_state.items():
        actual_value = getattr(actual_state, key, None)
        if actual_value != expected_value:
            return False, f"state.{key}: expected {expected_value!r}, got {actual_value!r}"
    return True, None


def state_stage_value(state: ConversationState) -> str:
    stage = state.stage
    return stage.value if hasattr(stage, "value") else str(stage)


def build_case_metrics(
    case: dict[str, Any],
    *,
    observed_actions: list[str],
    final_state: ConversationState,
) -> dict[str, int]:
    metrics = empty_metrics()

    expected_actions = case.get("expected_actions")
    if isinstance(expected_actions, list) and expected_actions:
        metrics["intent_total"] = len(expected_actions)
        metrics["intent_hits"] = sum(
            1 for index, expected in enumerate(expected_actions) if index < len(observed_actions) and observed_actions[index] == expected
        )
    elif case.get("expected_action"):
        metrics["intent_total"] = 1
        metrics["intent_hits"] = int(bool(observed_actions) and observed_actions[-1] == case["expected_action"])

    expected_state = case.get("expected_state") or {}
    expected_carrier = expected_state.get("delivery_method") or case.get("expected_delivery_carrier")
    if expected_carrier:
        metrics["carrier_total"] = 1
        metrics["carrier_hits"] = int(final_state.delivery_method == expected_carrier)

    expected_action = case.get("expected_action")
    if isinstance(expected_action, str) and expected_action.startswith("confirm_delivery:"):
        metrics["confirmation_total"] = 1
        metrics["confirmation_hits"] = int(
            bool(observed_actions)
            and observed_actions[-1] == expected_action
            and final_state.delivery_confirmed
            and state_stage_value(final_state) == "upsell"
        )
    elif expected_state.get("delivery_confirmation_pending") is True:
        metrics["confirmation_total"] = 1
        metrics["confirmation_hits"] = int(
            final_state.delivery_confirmation_pending
            and (not expected_action or (bool(observed_actions) and observed_actions[-1] == expected_action))
        )

    return metrics


def evaluate_golden_case(case: dict[str, Any], mode: str) -> tuple[bool, list[str], dict[str, int], dict[str, Any]]:
    engine = make_engine(mode)
    order_id = f"eval-{case['id']}"
    start_request = build_start_request(case, order_id)
    start_response = engine.start_conversation(start_request)
    state = apply_initial_state(start_response.state, case.get("initial_state"))

    messages = list(case.get("customer_messages", []))
    history = list(case.get("history", []))
    diagnostics: list[str] = []
    observed_actions: list[str] = []

    for user_message in history:
        turn = continue_once(engine, state, start_request, user_message)
        state = turn.state

    if not messages:
        return False, ["no customer_messages provided"], empty_metrics(), {}

    if "expected_actions" in case:
        expected_actions = case["expected_actions"]
        if len(expected_actions) != len(messages):
            return False, ["expected_actions length does not match customer_messages length"], empty_metrics(), {}

        last_turn = None
        for index, user_message in enumerate(messages):
            last_turn = continue_once(engine, state, start_request, user_message)
            state = last_turn.state
            observed_actions.append(last_turn.suggested_action)
            expected_action = expected_actions[index]
            if last_turn.suggested_action != expected_action:
                diagnostics.append(
                    f"step {index + 1}: expected action {expected_action!r}, got {last_turn.suggested_action!r}"
                )
        if last_turn is None:
            return False, ["no turns executed"], empty_metrics(), {}
        ok_reply, reply_reason = contains_required(last_turn.reply, case)
        if not ok_reply and reply_reason:
            diagnostics.append(reply_reason)
        ok_state, state_reason = state_matches(last_turn.state, case.get("expected_state"))
        if not ok_state and state_reason:
            diagnostics.append(state_reason)
        if "expected_stage" in case and state_stage_value(last_turn.state) != case["expected_stage"]:
            diagnostics.append(
                f"expected stage {case['expected_stage']!r}, got {state_stage_value(last_turn.state)!r}"
            )
        metrics = build_case_metrics(case, observed_actions=observed_actions, final_state=last_turn.state)
        passed = not diagnostics
        if diagnostics:
            diagnostics.append(f"last reply: {last_turn.reply}")
        else:
            diagnostics.append(f"last action: {last_turn.suggested_action}")
            diagnostics.append(f"last reply: {last_turn.reply}")
        details = {
            "last_action": last_turn.suggested_action,
            "last_stage": state_stage_value(last_turn.state),
            "final_state": last_turn.state.model_dump(mode="json"),
        }
        return passed, diagnostics, metrics, details

    for user_message in messages[:-1]:
        turn = continue_once(engine, state, start_request, user_message)
        state = turn.state
        observed_actions.append(turn.suggested_action)

    final_turn = continue_once(engine, state, start_request, messages[-1])
    observed_actions.append(final_turn.suggested_action)
    diagnostics.append(f"expected action: {case.get('expected_action')!r}")
    diagnostics.append(f"actual action: {final_turn.suggested_action!r}")

    if case.get("expected_action") and final_turn.suggested_action != case["expected_action"]:
        diagnostics.append("action mismatch")

    ok_reply, reply_reason = contains_required(final_turn.reply, case)
    if not ok_reply and reply_reason:
        diagnostics.append(reply_reason)

    ok_state, state_reason = state_matches(final_turn.state, case.get("expected_state"))
    if not ok_state and state_reason:
        diagnostics.append(state_reason)

    if "expected_stage" in case and state_stage_value(final_turn.state) != case["expected_stage"]:
        diagnostics.append(
            f"expected stage {case['expected_stage']!r}, got {state_stage_value(final_turn.state)!r}"
        )

    diagnostics.append(f"reply: {final_turn.reply}")
    metrics = build_case_metrics(case, observed_actions=observed_actions, final_state=final_turn.state)
    passed = not any(
        item == "action mismatch"
        or item.startswith("missing ")
        or item.startswith("contains forbidden")
        or item.startswith("state.")
        or item.startswith("expected stage")
        for item in diagnostics
    )
    details = {
        "last_action": final_turn.suggested_action,
        "last_stage": state_stage_value(final_turn.state),
        "final_state": final_turn.state.model_dump(mode="json"),
    }
    return passed, diagnostics, metrics, details


def build_confusion_state(case: dict[str, Any], state: ConversationState) -> ConversationState:
    stage_hint = str(case.get("stage_hint") or "order_confirmation").strip().lower()
    patch: dict[str, Any] = {}
    if stage_hint in {"delivery", "delivery_capture", "delivery_confirmation", "delivery_review"}:
        patch["order_confirmed"] = True
        patch["stage"] = DialogueStage.DELIVERY
    if stage_hint in {"delivery_confirmation", "delivery_review"}:
        patch["delivery_confirmation_pending"] = True
        patch["delivery_method"] = case.get("expected_delivery_carrier") or "nova_poshta"
        patch["delivery_city"] = "Львів"
        patch["delivery_branch"] = "15"
        patch["delivery_point_type"] = case.get("expected_delivery_point_type") or "branch"
    return state.model_copy(update=patch)


def build_confusion_metrics(
    case: dict[str, Any],
    *,
    turn_action: str,
    final_state: ConversationState,
) -> dict[str, int]:
    metrics = empty_metrics()
    expected_intent = case.get("expected_intent")
    if expected_intent:
        metrics["intent_total"] = 1
        metrics["intent_hits"] = int(turn_action == expected_intent)
    expected_carrier = case.get("expected_delivery_carrier")
    if expected_carrier:
        metrics["carrier_total"] = 1
        metrics["carrier_hits"] = int(final_state.delivery_method == expected_carrier)
    stage_hint = str(case.get("stage_hint") or "").strip().lower()
    if stage_hint in {"delivery_confirmation", "delivery_review"}:
        metrics["confirmation_total"] = 1
        expected_intent_value = str(expected_intent or "")
        if expected_intent_value.startswith("confirm_delivery:"):
            metrics["confirmation_hits"] = int(
                turn_action == expected_intent_value
                and final_state.delivery_confirmed
                and state_stage_value(final_state) == "upsell"
            )
        else:
            metrics["confirmation_hits"] = int(
                turn_action == expected_intent_value and not final_state.delivery_confirmed and state_stage_value(final_state) == "delivery"
            )
    return metrics


def evaluate_confusion_case(case: dict[str, Any], mode: str) -> tuple[bool, list[str], dict[str, int], dict[str, Any]]:
    engine = make_engine(mode)
    order_id = f"confusion-{case['id']}"
    start_request = build_start_request(case, order_id)
    start_response = engine.start_conversation(start_request)
    state = build_confusion_state(case, start_response.state)
    utterance = str(case.get("utterance") or "").strip()
    if not utterance:
        return False, ["missing utterance"], empty_metrics(), {}

    interpreted = engine._interpret_user_turn(state, utterance)
    turn = continue_once(engine, state, start_request, utterance)
    diagnostics: list[str] = []

    expected_intent = case.get("expected_intent")
    if expected_intent and turn.suggested_action != expected_intent:
        diagnostics.append(f"expected intent {expected_intent!r}, got {turn.suggested_action!r}")

    expected_outcome = case.get("expected_outcome")
    actual_outcome = interpreted.confirmation_outcome or "none"
    if expected_outcome and actual_outcome != expected_outcome:
        diagnostics.append(f"expected outcome {expected_outcome!r}, got {actual_outcome!r}")

    expected_carrier = case.get("expected_delivery_carrier")
    if expected_carrier and turn.state.delivery_method != expected_carrier:
        diagnostics.append(f"delivery carrier mismatch: expected {expected_carrier!r}, got {turn.state.delivery_method!r}")

    stage_hint = str(case.get("stage_hint") or "").strip().lower()
    if stage_hint in {"delivery_confirmation", "delivery_review"}:
        if expected_intent and expected_intent.startswith("confirm_delivery:"):
            if not turn.state.delivery_confirmed or state_stage_value(turn.state) != "upsell":
                diagnostics.append("delivery confirmation did not advance into upsell")
        elif turn.state.delivery_confirmed:
            diagnostics.append("weak/unclear confirmation incorrectly confirmed delivery")

    metrics = build_confusion_metrics(case, turn_action=turn.suggested_action, final_state=turn.state)
    diagnostics.append(f"reply: {turn.reply}")
    details = {
        "stage_hint": stage_hint,
        "interpreted_intent": interpreted.intent,
        "confirmation_outcome": actual_outcome,
        "turn_action": turn.suggested_action,
        "final_state": turn.state.model_dump(mode="json"),
    }
    return len(diagnostics) == 1, diagnostics, metrics, details


def classify_failure(case: dict[str, Any], diagnostics: list[str]) -> str:
    title = str(case.get("title") or "")
    notes = str(case.get("notes") or "")
    combined = " ".join(diagnostics + [title, notes]).lower()
    expected_state = case.get("expected_state") or {}
    if expected_state.get("language") == "ru" or any(
        marker in combined
        for marker in ("state.language", "рос", "russian", "ru-render", "language-switch", "стоимость", "новая почта", "укрпочта")
    ):
        return "ru_render_language_switch"
    if any(
        marker in combined
        for marker in (
            "delivery",
            "carrier",
            "пошта",
            "почта",
            "відділен",
            "отделени",
            "confirm_delivery",
            "confirmation",
            "підтвер",
        )
    ):
        return "delivery_confirmation"
    return "other"


def summarize_failures(fail_cases: list[dict[str, Any]]) -> dict[str, list[str]]:
    buckets = {
        "ru_render_language_switch": [],
        "delivery_confirmation": [],
        "other": [],
    }
    for case in fail_cases:
        buckets[case["failure_class"]].append(case["id"])
    return buckets


def add_stage_metrics(stage_breakdown: dict[str, dict[str, int]], stage_key: str, metrics: dict[str, int]) -> None:
    if stage_key not in stage_breakdown:
        stage_breakdown[stage_key] = empty_metrics()
    merge_metrics(stage_breakdown[stage_key], metrics)


def finalize_stage_breakdown(stage_breakdown: dict[str, dict[str, int]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for stage_key, metrics in stage_breakdown.items():
        result[stage_key] = {
            "intent_hit": format_metric_summary(metrics["intent_hits"], metrics["intent_total"]),
            "delivery_carrier_hit": format_metric_summary(metrics["carrier_hits"], metrics["carrier_total"]),
            "confirmation_pass": format_metric_summary(metrics["confirmation_hits"], metrics["confirmation_total"]),
        }
    return result


def build_report(
    *,
    dataset_name: str,
    dataset_path: Path,
    report_path: Path,
    mode: str,
    command: str,
    evaluator: Callable[[dict[str, Any], str], tuple[bool, list[str], dict[str, int], dict[str, Any]]],
    stage_key_name: str,
) -> dict[str, Any]:
    cases = load_cases(dataset_path)
    passed = 0
    failed = 0
    metrics_totals = empty_metrics()
    fail_cases: list[dict[str, Any]] = []
    stage_breakdown: dict[str, dict[str, int]] = {}

    for case in cases:
        ok, diagnostics, case_metrics, details = evaluator(case, mode)
        if ok:
            passed += 1
            print(f"[PASS] {case['id']} - {case.get('title', case['id'])}")
        else:
            failed += 1
            print(f"[FAIL] {case['id']} - {case.get('title', case['id'])}")
        for line in diagnostics:
            print(f"  - {line}")

        merge_metrics(metrics_totals, case_metrics)
        stage_key = str(case.get(stage_key_name) or "unknown")
        add_stage_metrics(stage_breakdown, stage_key, case_metrics)

        if not ok:
            failure_class = classify_failure(case, diagnostics)
            fail_cases.append(
                {
                    "id": case["id"],
                    "title": case.get("title"),
                    "failure_class": failure_class,
                    "reasons": diagnostics,
                    "details": details,
                }
            )

    report = {
        "dataset": dataset_name,
        "dataset_path": str(dataset_path),
        "report_path": str(report_path),
        "mode": mode,
        "command": command,
        "deterministic_eval": {
            "openai_disabled": True,
            "delivery_extraction_mode": "rule_based_only",
            "notes": "eval_runner forces DialogueEngine.client=None with llm_provider=none, so no live LLM path is used",
        },
        "summary": {
            "passed": passed,
            "failed": failed,
            "total": len(cases),
        },
        "metrics": {
            "intent_hit": format_metric_summary(metrics_totals["intent_hits"], metrics_totals["intent_total"]),
            "delivery_carrier_hit": format_metric_summary(metrics_totals["carrier_hits"], metrics_totals["carrier_total"]),
            "confirmation_pass": format_metric_summary(
                metrics_totals["confirmation_hits"], metrics_totals["confirmation_total"]
            ),
        },
        "stage_breakdown": finalize_stage_breakdown(stage_breakdown),
        "fail_cases": fail_cases,
        "failure_classes": summarize_failures(fail_cases),
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nSummary [{dataset_name}]: {passed} passed, {failed} failed, total {len(cases)}")
    print(
        "Intent hit: "
        f"{metrics_totals['intent_hits']}/{metrics_totals['intent_total']} "
        f"({(metrics_totals['intent_hits'] / metrics_totals['intent_total']):.1%})"
        if metrics_totals["intent_total"]
        else "Intent hit: n/a"
    )
    print(
        "Delivery carrier hit: "
        f"{metrics_totals['carrier_hits']}/{metrics_totals['carrier_total']} "
        f"({(metrics_totals['carrier_hits'] / metrics_totals['carrier_total']):.1%})"
        if metrics_totals["carrier_total"]
        else "Delivery carrier hit: n/a"
    )
    print(
        "Confirmation pass: "
        f"{metrics_totals['confirmation_hits']}/{metrics_totals['confirmation_total']} "
        f"({(metrics_totals['confirmation_hits'] / metrics_totals['confirmation_total']):.1%})"
        if metrics_totals["confirmation_total"]
        else "Confirmation pass: n/a"
    )
    print(f"Artifact: {report_path}")
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Deterministic offline evaluator for golden/confusion datasets.")
    parser.add_argument(
        "--dataset",
        choices=("all", "golden", "confusion"),
        default="all",
        help="which dataset to evaluate",
    )
    parser.add_argument(
        "--mode",
        choices=("deterministic",),
        default="deterministic",
        help="evaluation mode; deterministic disables live OpenAI completely",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    command = f"{VENV_PYTHON} {Path(__file__).name} --dataset {args.dataset} --mode {args.mode}"
    reports: list[dict[str, Any]] = []

    if args.dataset in {"all", "golden"}:
        reports.append(
            build_report(
                dataset_name="golden",
                dataset_path=GOLDEN_SET_PATH,
                report_path=GOLDEN_REPORT_PATH,
                mode=args.mode,
                command=command,
                evaluator=evaluate_golden_case,
                stage_key_name="stage_focus",
            )
        )
        print()

    if args.dataset in {"all", "confusion"}:
        reports.append(
            build_report(
                dataset_name="confusion",
                dataset_path=CONFUSION_SET_PATH,
                report_path=CONFUSION_REPORT_PATH,
                mode=args.mode,
                command=command,
                evaluator=evaluate_confusion_case,
                stage_key_name="stage_hint",
            )
        )

    # Eval completes to the end and writes artifacts even when known product failures remain.
    return 0 if reports else 1


if __name__ == "__main__":
    raise SystemExit(main())
