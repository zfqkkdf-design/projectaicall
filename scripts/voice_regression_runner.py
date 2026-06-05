from __future__ import annotations

import argparse
import json
import mimetypes
from pathlib import Path
from typing import Any

import httpx


def load_cases(cases_path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in cases_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        cases.append(json.loads(stripped))
    return cases


def evaluate_case(client: httpx.Client, case: dict[str, Any], root_dir: Path) -> tuple[bool, list[str]]:
    diagnostics: list[str] = []
    audio_path = Path(case["file_path"])
    if not audio_path.is_absolute():
        audio_path = (root_dir / audio_path).resolve()
    if not audio_path.exists():
        return False, [f"audio file not found: {audio_path}"]

    mime_type, _ = mimetypes.guess_type(audio_path.name)
    mime_type = mime_type or "audio/webm"
    requested_language = case.get("language", "uk")

    with audio_path.open("rb") as handle:
        response = client.post(
            "/api/audio/transcribe",
            files={"audio_file": (audio_path.name, handle, mime_type)},
            data={"language": requested_language},
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return False, [f"http error: {exc}", f"response: {response.text}"]

    payload = response.json()
    raw_transcript = payload.get("raw_transcript", "")
    normalized_transcript = payload.get("transcript", "")
    detected_language = payload.get("detected_language")

    diagnostics.append(f"requested_language={requested_language}")
    diagnostics.append(f"detected_language={detected_language}")
    diagnostics.append(f"raw_transcript={raw_transcript}")
    diagnostics.append(f"normalized_transcript={normalized_transcript}")

    expected_detected_language = case.get("expected_detected_language")
    if expected_detected_language and detected_language != expected_detected_language:
        diagnostics.append(
            f"expected detected_language={expected_detected_language}, got {detected_language}"
        )
        return False, diagnostics

    expected_normalization_language = case.get("expected_normalization_language")
    if expected_normalization_language == "ru" and any(
        marker in normalized_transcript for marker in ("Нова пошта", "Укрпошта", "Підкажіть", "Підкажу")
    ):
        diagnostics.append("normalized transcript leaked Ukrainian markers in expected Russian mode")
        return False, diagnostics

    if expected_normalization_language == "uk" and any(
        marker in normalized_transcript for marker in ("Новая почта", "Укрпочта", "Подскажите", "Подскажу")
    ):
        diagnostics.append("normalized transcript leaked Russian markers in expected Ukrainian mode")
        return False, diagnostics

    for value in case.get("must_include_raw_any", []):
        if value not in raw_transcript:
            diagnostics.append(f"raw_transcript missing expected fragment: {value}")
            return False, diagnostics

    for value in case.get("must_include_normalized_any", []):
        if value not in normalized_transcript:
            diagnostics.append(f"normalized_transcript missing expected fragment: {value}")
            return False, diagnostics

    for value in case.get("must_not_include_normalized_any", []):
        if value in normalized_transcript:
            diagnostics.append(f"normalized_transcript contains forbidden fragment: {value}")
            return False, diagnostics

    return True, diagnostics


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run voice regression cases against /api/audio/transcribe and report raw/normalized transcript diffs."
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8002",
        help="Base URL of the running ai-sales-call service.",
    )
    parser.add_argument(
        "--cases",
        default="quality/voice_regression_cases.jsonl",
        help="Path to the JSONL file with voice regression cases.",
    )
    parser.add_argument(
        "--root-dir",
        default=".",
        help="Project root for resolving relative audio file paths.",
    )
    args = parser.parse_args()

    root_dir = Path(args.root_dir).resolve()
    cases_path = Path(args.cases)
    if not cases_path.is_absolute():
        cases_path = (root_dir / cases_path).resolve()
    if not cases_path.exists():
        raise SystemExit(f"cases file not found: {cases_path}")

    cases = load_cases(cases_path)
    if not cases:
        raise SystemExit("no cases found")

    passed = 0
    failed = 0

    with httpx.Client(base_url=args.base_url, timeout=60.0) as client:
        for case in cases:
            ok, diagnostics = evaluate_case(client, case, root_dir)
            status = "PASS" if ok else "FAIL"
            print(f"[{status}] {case['id']} - {case.get('title', '')}".rstrip())
            for line in diagnostics:
                print(f"  - {line}")
            if ok:
                passed += 1
            else:
                failed += 1

    print(f"Summary: {passed} passed, {failed} failed, total {passed + failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
