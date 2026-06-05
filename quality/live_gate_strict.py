from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _find_latest_session_dir(runtime_root: Path) -> Path | None:
    candidates: list[Path] = []
    if not runtime_root.exists():
        return None
    for entry in runtime_root.iterdir():
        if not entry.is_dir():
            continue
        if entry.name.startswith("."):
            continue
        candidates.append(entry)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _find_call_closed_ts(ctrl_events_path: Path) -> float | None:
    if not ctrl_events_path.exists():
        return None
    last_ts: float | None = None
    for raw_line in ctrl_events_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("type") != "CALL_CLOSED":
            continue
        try:
            last_ts = float(payload["ts"])
        except (KeyError, TypeError, ValueError):
            continue
    return last_ts


def _float_or_none(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def build_strict_gate_report(session_dir: Path) -> dict[str, Any]:
    ingest = _load_json(session_dir / "ingest-timeline.json") or {}
    audio = _load_json(session_dir / "runtime-audio-delivery.json") or {}
    call_closed_ts = _find_call_closed_ts(session_dir / "transport-supervisor" / "ctrl-events.jsonl")

    first_segment_seen_at = _float_or_none(ingest.get("first_segment_seen_at"))
    first_segment_transcribed_at = _float_or_none(ingest.get("first_segment_transcribed_at"))
    session_reply_done_at = _float_or_none(ingest.get("session_reply_done_at"))
    assistant_audible_start_est_at = _float_or_none(audio.get("assistant_audible_start_est_at"))

    required = {
        "CALL_CLOSED": call_closed_ts,
        "first_segment_seen_at": first_segment_seen_at,
        "first_segment_transcribed_at": first_segment_transcribed_at,
        "session_reply_done_at": session_reply_done_at,
        "assistant_audible_start_est_at": assistant_audible_start_est_at,
    }

    comparisons: dict[str, Any] = {}
    strict_ok = True
    if call_closed_ts is None:
        strict_ok = False
    for key, ts in required.items():
        if key == "CALL_CLOSED":
            continue
        comparisons[key] = None if (ts is None or call_closed_ts is None) else (ts < call_closed_ts)
        if ts is None:
            strict_ok = False
        if call_closed_ts is None or ts is None:
            continue
        if not (ts < call_closed_ts):
            strict_ok = False

    return {
        "checked_at": time.time(),
        "session_dir": str(session_dir),
        "session_id": session_dir.name,
        "required": required,
        "comparisons": comparisons,
        "verdict": "PASS" if strict_ok else "FAIL",
        "strict_ok": strict_ok,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Strict live gate by .runtime artifacts.")
    parser.add_argument("--runtime-root", default=".runtime/binotel-media-bridge")
    parser.add_argument("--session-dir", default=None)
    parser.add_argument("--report-path", default="quality/release_gate_live_strict_report.json")
    args = parser.parse_args(argv)

    runtime_root = _resolve_path(args.runtime_root)
    report_path = _resolve_path(args.report_path)

    session_dir = _resolve_path(args.session_dir) if args.session_dir else _find_latest_session_dir(runtime_root)
    if session_dir is None:
        payload = {
            "checked_at": time.time(),
            "verdict": "FAIL",
            "strict_ok": False,
            "error": "no_session_dir_found",
            "runtime_root": str(runtime_root),
        }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return 2

    report = build_strict_gate_report(session_dir)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report.get("strict_ok") else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

