#!/usr/bin/env python3
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import uuid
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
CASES_PATH = PROJECT_ROOT / "quality" / "browser_smoke_cases.jsonl"
VENV_PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"

if (
    VENV_PYTHON.exists()
    and Path(sys.prefix).resolve() != (PROJECT_ROOT / ".venv").resolve()
    and os.environ.get("BROWSER_SMOKE_BOOTSTRAPPED") != "1"
):
    env = dict(os.environ)
    env["BROWSER_SMOKE_BOOTSTRAPPED"] = "1"
    os.execve(str(VENV_PYTHON), [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]], env)

import httpx


BASE_URL = os.environ.get("BROWSER_SMOKE_BASE_URL", "https://voice.leadrevive.tech").rstrip("/")
TIMEOUT = float(os.environ.get("BROWSER_SMOKE_TIMEOUT", "20"))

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

REQUIRED_UI_TOKENS = (
    "Почати тест",
    "Відповідь клієнта текстом",
    "Надіслати текстом",
)


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def build_start_payload(case: dict[str, Any]) -> dict[str, Any]:
    customer_payload = {**DEFAULT_CUSTOMER, **case.get("customer", {})}
    product_payload = {**DEFAULT_PRODUCT, **case.get("product", {})}
    return {
        "order_id": f"browser-smoke-{case['id']}-{uuid.uuid4().hex[:8]}",
        "language": case.get("language", "uk"),
        "customer": customer_payload,
        "product": product_payload,
        "objection_examples": case.get("objection_examples", DEFAULT_OBJECTIONS),
    }


def contains_required(reply: str, case: dict[str, Any]) -> tuple[bool, str | None]:
    must_include = case.get("must_include", [])
    must_include_any = case.get("must_include_any", [])
    must_not_include_any = case.get("must_not_include_any", [])

    for token in must_include:
        if token not in reply:
            return False, f"missing required token: {token}"
    if must_include_any and not any(token in reply for token in must_include_any):
        return False, f"missing any of required tokens: {must_include_any}"
    for token in must_not_include_any:
        if token in reply:
            return False, f"contains forbidden token: {token}"
    return True, None


def state_matches(actual_state: dict[str, Any], expected_state: dict[str, Any] | None) -> tuple[bool, str | None]:
    if not expected_state:
        return True, None
    for key, expected_value in expected_state.items():
        actual_value = actual_state.get(key)
        if actual_value != expected_value:
            return False, f"state.{key}: expected {expected_value!r}, got {actual_value!r}"
    return True, None


def verify_ui_contract(client: httpx.Client) -> tuple[bool, list[str]]:
    diagnostics: list[str] = []
    response = client.get("/")
    diagnostics.append(f"GET / -> {response.status_code}")
    if response.status_code != 200:
        return False, diagnostics

    body = response.text
    for token in REQUIRED_UI_TOKENS:
        if token not in body:
            diagnostics.append(f"missing UI token: {token}")

    cache_control = response.headers.get("cache-control", "")
    diagnostics.append(f"cache-control: {cache_control or '<missing>'}")
    if "no-store" not in cache_control.lower():
        diagnostics.append("cache-control does not include no-store")

    return len(diagnostics) == 2, diagnostics if len(diagnostics) == 2 else diagnostics


def evaluate_case(client: httpx.Client, case: dict[str, Any]) -> tuple[bool, list[str]]:
    diagnostics: list[str] = []
    start_payload = build_start_payload(case)
    start_response = client.post("/api/conversation/start", json=start_payload)
    diagnostics.append(f"start status: {start_response.status_code}")
    start_response.raise_for_status()
    state = start_response.json()["state"]

    if case.get("initial_state"):
        state.update(case["initial_state"])

    final_turn: dict[str, Any] | None = None
    for user_message in case.get("customer_messages", []):
        payload = {
            "state": state,
            "customer": start_payload["customer"],
            "product": start_payload["product"],
            "user_message": user_message,
            "objection_examples": start_payload["objection_examples"],
        }
        turn_response = client.post("/api/conversation/reply", json=payload)
        diagnostics.append(f"reply status: {turn_response.status_code} for {user_message!r}")
        turn_response.raise_for_status()
        final_turn = turn_response.json()
        state = final_turn["state"]

    if final_turn is None:
        return False, ["no customer_messages provided"]

    diagnostics.append(f"actual action: {final_turn['suggested_action']!r}")
    diagnostics.append(f"reply: {final_turn['reply']}")

    if case.get("expected_action") and final_turn["suggested_action"] != case["expected_action"]:
        diagnostics.append(f"action mismatch: expected {case['expected_action']!r}")

    if case.get("expected_stage") and final_turn["state"]["stage"] != case["expected_stage"]:
        diagnostics.append(f"expected stage {case['expected_stage']!r}, got {final_turn['state']['stage']!r}")

    ok_reply, reply_reason = contains_required(final_turn["reply"], case)
    if not ok_reply and reply_reason:
        diagnostics.append(reply_reason)

    ok_state, state_reason = state_matches(final_turn["state"], case.get("expected_state"))
    if not ok_state and state_reason:
        diagnostics.append(state_reason)

    passed = not any(
        item.startswith("action mismatch")
        or item.startswith("expected stage")
        or item.startswith("missing ")
        or item.startswith("contains forbidden")
        or item.startswith("state.")
        for item in diagnostics
    )
    return passed, diagnostics


def main() -> int:
    cases = load_cases(CASES_PATH)
    passed = 0
    failed = 0

    with httpx.Client(base_url=BASE_URL, timeout=TIMEOUT, follow_redirects=True) as client:
        ui_ok, ui_diagnostics = verify_ui_contract(client)
        print("[PASS] ui-contract" if ui_ok else "[FAIL] ui-contract")
        for line in ui_diagnostics:
            print(f"  - {line}")
        if not ui_ok:
            failed += 1
        else:
            passed += 1

        for case in cases:
            ok, diagnostics = evaluate_case(client, case)
            print(f"[{'PASS' if ok else 'FAIL'}] {case['id']} - {case['title']}")
            for line in diagnostics:
                print(f"  - {line}")
            if ok:
                passed += 1
            else:
                failed += 1

    total = len(cases) + 1
    print(f"\nSummary: {passed} passed, {failed} failed, total {total}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
