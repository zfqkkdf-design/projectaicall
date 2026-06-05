from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.binotel_baresip_ctrl_tcp import BaresipCtrlTcpClient


@dataclass
class CallProbeReport:
    ready_for_dial: bool
    blockers: list[str]
    transport_summary: dict[str, Any]
    planned_command: dict[str, str] | None
    executed_response: dict[str, Any] | None


def load_transport_state(state_path: Path) -> dict[str, Any]:
    return json.loads(state_path.read_text(encoding="utf-8"))


def summarize_transport_state(state: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    reginfo = state.get("reginfo") or {}
    agents = reginfo.get("agents") or []
    first_agent = agents[0] if agents else {}
    status = str(first_agent.get("status") or "").strip()
    expires = str(first_agent.get("expires") or "").strip()
    aor = str(first_agent.get("aor") or "").strip()
    blockers: list[str] = []
    if not agents:
        blockers.append("transport-state не содержит ни одного SIP agent")
    if status.lower() in {"zzz", ""}:
        blockers.append("SIP agent не показывает подтверждённую регистрацию")
    if expires in {"", "0", "0s"}:
        blockers.append("SIP registration expires=0s, активная регистрация не подтверждена")
    return (
        {
            "aor": aor,
            "status": status,
            "expires": expires,
            "last_poll": state.get("last_poll"),
        },
        blockers,
    )


def normalize_dial_target(target: str) -> str:
    stripped = target.strip()
    if stripped.startswith("sip:"):
        return stripped
    digits = "".join(ch for ch in stripped if ch.isdigit() or ch == "+")
    return digits


def build_dial_command(target: str) -> dict[str, str]:
    normalized = normalize_dial_target(target)
    return {"command": "dial", "params": normalized}


def probe_call(
    *,
    state_path: Path,
    dial_target: str | None,
    execute: bool,
    allow_unregistered: bool,
    host: str = "127.0.0.1",
    port: int = 4444,
) -> CallProbeReport:
    state = load_transport_state(state_path)
    summary, blockers = summarize_transport_state(state)
    planned_command = build_dial_command(dial_target) if dial_target else None
    executed_response: dict[str, Any] | None = None
    ready_for_dial = not blockers

    if execute and planned_command:
        if blockers and not allow_unregistered:
            raise RuntimeError("Refusing dial because transport is not ready: " + "; ".join(blockers))
        with BaresipCtrlTcpClient(host, port, timeout=5.0) as client:
            response = client.send_command(planned_command["command"], planned_command["params"])
            executed_response = response.raw

    return CallProbeReport(
        ready_for_dial=ready_for_dial,
        blockers=blockers,
        transport_summary=summary,
        planned_command=planned_command,
        executed_response=executed_response,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect transport-state and optionally execute a dial command if explicitly requested."
    )
    parser.add_argument("--state-path", required=True, help="Path to transport-state.json")
    parser.add_argument("--dial-target", default=None, help="Dial target in SIP URI or phone form")
    parser.add_argument("--host", default="127.0.0.1", help="ctrl_tcp host")
    parser.add_argument("--port", type=int, default=4444, help="ctrl_tcp port")
    parser.add_argument("--execute", action="store_true", help="Actually send the dial command")
    parser.add_argument(
        "--allow-unregistered",
        action="store_true",
        help="Allow executing even when transport-state says registration is not ready",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    report = probe_call(
        state_path=Path(args.state_path).resolve(),
        dial_target=args.dial_target,
        execute=args.execute,
        allow_unregistered=args.allow_unregistered,
        host=args.host,
        port=args.port,
    )
    print(
        json.dumps(
            {
                "ready_for_dial": report.ready_for_dial,
                "blockers": report.blockers,
                "transport_summary": report.transport_summary,
                "planned_command": report.planned_command,
                "executed_response": report.executed_response,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
