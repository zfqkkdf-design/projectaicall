from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@dataclass
class CheckResult:
    name: str
    ok: bool
    details: str


def _bool_text(value: bool) -> str:
    return "ok" if value else "missing"


def check_backend_health(base_url: str) -> CheckResult:
    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        response = client.get("/health")
        response.raise_for_status()
        payload = response.json()
    ok = payload.get("status") == "ok"
    return CheckResult("backend_health", ok, json.dumps(payload, ensure_ascii=False))


def check_binotel_status(base_url: str) -> tuple[CheckResult, dict[str, Any]]:
    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        response = client.get("/api/binotel/status")
        response.raise_for_status()
        payload = response.json()
    ok = bool(payload.get("sip_ready")) and bool(payload.get("webhook_base_url_configured"))
    details = (
        f"sip_ready={payload.get('sip_ready')} "
        f"api_credentials_configured={payload.get('api_credentials_configured')} "
        f"webhook_base_url_configured={payload.get('webhook_base_url_configured')} "
        f"sip_missing={payload.get('sip_missing')}"
    )
    return CheckResult("binotel_status", ok, details), payload


def check_runtime_config(base_url: str) -> tuple[CheckResult, dict[str, Any]]:
    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        response = client.get("/api/binotel/sip-runtime-config")
        response.raise_for_status()
        payload = response.json()
    transport = str(payload.get("transport") or "").upper()
    ready = bool(payload.get("ready"))
    blockers = payload.get("blockers") or []
    sip_port = payload.get("sip_port")
    registration_uri = str(payload.get("registration_uri") or "").strip()
    ok = ready and not blockers and bool(transport) and bool(sip_port) and bool(registration_uri)
    details = (
        f"ready={ready} transport={transport} port={sip_port} "
        f"registration_uri={registration_uri or '<empty>'} blockers={blockers}"
    )
    return CheckResult("sip_runtime_config", ok, details), payload


def check_transport_state(session_dir: Path) -> CheckResult:
    state_path = session_dir / "transport-supervisor" / "transport-state.json"
    if not state_path.exists():
        return CheckResult("transport_state", False, f"{state_path} not found")
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    reginfo = payload.get("reginfo") or {}
    agents = reginfo.get("agents") or []
    first = agents[0] if agents else {}
    status = str(first.get("status") or "")
    expires = str(first.get("expires") or "")
    ok = status.lower() not in {"", "zzz"} and expires not in {"", "0", "0s"}
    return CheckResult(
        "transport_state",
        ok,
        f"status={status or '<empty>'} expires={expires or '<empty>'} aor={first.get('aor') or ''}",
    )


def check_media_artifacts(session_dir: Path) -> CheckResult:
    paths = {
        "assistant_opening": session_dir / "media" / "assistant-opening.wav",
        "latest_assistant": session_dir / "media" / "playback-spool" / "latest-assistant.wav",
        "dumps_dir": session_dir / "baresip-dumps",
    }
    missing = [name for name, path in paths.items() if not path.exists()]
    ok = not missing
    return CheckResult(
        "media_artifacts",
        ok,
        f"missing={missing}" if missing else "assistant-opening.wav, latest-assistant.wav and baresip-dumps are present",
    )


def check_worker_logs(session_dir: Path) -> CheckResult:
    turns_log = session_dir / "worker-turns.jsonl"
    state_path = session_dir / "worker-state.json"
    ok = turns_log.exists() or state_path.exists()
    details = f"worker-turns={'present' if turns_log.exists() else 'absent'} worker-state={'present' if state_path.exists() else 'absent'}"
    return CheckResult("worker_logs", ok, details)


def run_preflight(base_url: str, session_dir: Path) -> dict[str, Any]:
    checks: list[CheckResult] = []
    checks.append(check_backend_health(base_url))
    binotel_status_check, _ = check_binotel_status(base_url)
    runtime_config_check, _ = check_runtime_config(base_url)
    checks.append(binotel_status_check)
    checks.append(runtime_config_check)
    checks.append(check_transport_state(session_dir))
    checks.append(check_media_artifacts(session_dir))
    checks.append(check_worker_logs(session_dir))

    hard_fail_names = {"backend_health", "sip_runtime_config", "transport_state", "media_artifacts"}
    go = all(check.ok for check in checks if check.name in hard_fail_names)
    return {
        "go_for_live_call": go,
        "checks": [
            {
                "name": check.name,
                "ok": check.ok,
                "details": check.details,
            }
            for check in checks
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run first live-call preflight checks for the Binotel voice stack.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8002", help="Backend base URL")
    parser.add_argument("--session-dir", required=True, help="Session directory generated by media bridge")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    result = run_preflight(args.base_url, Path(args.session_dir).resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
