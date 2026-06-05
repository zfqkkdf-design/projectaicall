from __future__ import annotations

import argparse
import json
import mimetypes
from pathlib import Path
from typing import Any

import httpx


SUPPORTED_EXTENSIONS = {".mp3", ".wav", ".webm", ".ogg", ".m4a", ".mp4"}


def discover_audio_files(input_dir: Path, *, name_contains: str | None = None) -> list[Path]:
    token = (name_contains or "").strip().lower()
    return sorted(
        path
        for path in input_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
        and (not token or token in path.name.lower())
    )


def transcribe_file(
    client: httpx.Client,
    *,
    audio_path: Path,
    language: str,
    skip_validation: bool,
) -> dict[str, Any]:
    mime_type, _ = mimetypes.guess_type(audio_path.name)
    mime_type = mime_type or "audio/wav"

    with audio_path.open("rb") as handle:
        response = client.post(
            "/api/audio/transcribe",
            files={"audio_file": (audio_path.name, handle, mime_type)},
            data={"language": language, "skip_validation": str(skip_validation).lower()},
        )

    payload: dict[str, Any] = {
        "file_path": str(audio_path),
        "file_name": audio_path.name,
        "suffix": audio_path.suffix.lower(),
        "size_bytes": audio_path.stat().st_size,
        "requested_language": language,
    }
    if response.status_code >= 400:
        payload["ok"] = False
        payload["status_code"] = response.status_code
        try:
            error_payload = response.json()
            payload["error"] = error_payload.get("detail") or response.text
        except ValueError:
            payload["error"] = response.text
        return payload

    result = response.json()
    payload.update(
        {
            "ok": True,
            "transcript": result.get("transcript", ""),
            "raw_transcript": result.get("raw_transcript", ""),
            "detected_language": result.get("detected_language"),
            "validation_error": result.get("validation_error"),
        }
    )
    return payload


def write_jsonl(output_path: Path, rows: list[dict[str, Any]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def build_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    success_count = sum(1 for row in rows if row.get("ok"))
    failed_count = len(rows) - success_count
    language_histogram: dict[str, int] = {}
    for row in rows:
        detected_language = str(row.get("detected_language") or "unknown")
        language_histogram[detected_language] = language_histogram.get(detected_language, 0) + 1
    return {
        "total_files": len(rows),
        "success_count": success_count,
        "failed_count": failed_count,
        "language_histogram": language_histogram,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Batch-transcribe a directory of call recordings into a JSONL corpus via /api/audio/transcribe."
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8002",
        help="Base URL of the running ai-sales-call service.",
    )
    parser.add_argument(
        "--input-dir",
        required=True,
        help="Directory with audio recordings (.mp3/.wav/.webm/.ogg/.m4a/.mp4).",
    )
    parser.add_argument(
        "--output-jsonl",
        required=True,
        help="Path to the resulting JSONL corpus.",
    )
    parser.add_argument(
        "--summary-json",
        default=None,
        help="Optional path to write summary statistics as JSON.",
    )
    parser.add_argument(
        "--language",
        default="uk",
        help="Requested language for /api/audio/transcribe. Defaults to uk.",
    )
    parser.add_argument(
        "--name-contains",
        default=None,
        help="Optional case-insensitive substring filter for audio filenames, e.g. decode.",
    )
    parser.add_argument(
        "--skip-validation",
        action="store_true",
        help="Collect corpus rows even when transcript validation would fail in production mode.",
    )
    args = parser.parse_args()

    input_dir = Path(args.input_dir).resolve()
    if not input_dir.exists():
        raise SystemExit(f"input directory not found: {input_dir}")

    audio_files = discover_audio_files(input_dir, name_contains=args.name_contains)
    if not audio_files:
        raise SystemExit(f"no supported audio files found in: {input_dir}")

    rows: list[dict[str, Any]] = []
    with httpx.Client(base_url=args.base_url, timeout=120.0) as client:
        for audio_path in audio_files:
            row = transcribe_file(
                client,
                audio_path=audio_path,
                language=args.language,
                skip_validation=args.skip_validation,
            )
            rows.append(row)
            status = "OK" if row.get("ok") else "ERR"
            detail = row.get("transcript") or row.get("error") or ""
            if row.get("validation_error"):
                detail = f"{detail} [validation={row['validation_error']}]"
            print(f"[{status}] {audio_path.name} :: {detail}")

    output_jsonl = Path(args.output_jsonl).resolve()
    write_jsonl(output_jsonl, rows)
    summary = build_summary(rows)
    if args.summary_json:
        summary_path = Path(args.summary_json).resolve()
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({"output_jsonl": str(output_jsonl), **summary}, ensure_ascii=False, indent=2))
    return 0 if summary["failed_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
