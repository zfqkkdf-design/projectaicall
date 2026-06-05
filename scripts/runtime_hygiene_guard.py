from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
QUALITY_DIR = PROJECT_ROOT / "quality"
DEFAULT_REPORT_PATH = QUALITY_DIR / "runtime_hygiene_8002.json"
DEFAULT_CONTROL_REPORT_PATH = QUALITY_DIR / "control_run_8002.json"
DEFAULT_STDOUT_PATH = QUALITY_DIR / "runtime_8002_stdout.log"
DEFAULT_STDERR_PATH = QUALITY_DIR / "runtime_8002_stderr.log"
REQUIRED_TIMING_FIELDS = (
    "audio_seen_at",
    "first_partial_at",
    "committed_at",
    "final_transcript_at",
    "segment_policy_accepted_at",
    "session_reply_done_at",
    "assistant_reply_ready_at",
    "tts_ready_at",
    "wav_ready_at",
    "spool_updated_at",
    "ausrc_switch_requested_at",
    "ausrc_switch_confirmed_at",
    "assistant_audible_start_est_at",
    "call_closed_at",
)
CONTROL_TURNS = (
    ("Так, актуально", "confirm_order"),
    ("Нова пошта, Львів, поштомат 245", "review_delivery_details"),
    ("Так, все вірно", "confirm_delivery:nova_poshta"),
    ("Що ще є по цій моделі?", "explain_upsell"),
    ("Ні, дякую, залишаємо базову", "close_without_upsell"),
)
LATENCY_SPLIT_STAGES = (
    "audio_seen_at",
    "first_partial_at",
    "final_transcript_at",
    "committed_at",
    "session_reply_done_at",
    "tts_ready_at",
    "wav_ready_at",
    "spool_updated_at",
    "ausrc_switch_confirmed_at",
)


def _resolve_project_path(path_value: str) -> Path:
    path = Path(path_value)
    return path if path.is_absolute() else PROJECT_ROOT / path


def parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def fetch_json(base_url: str, path: str) -> dict[str, Any]:
    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        response = client.get(path)
        response.raise_for_status()
        payload = response.json()
    return payload if isinstance(payload, dict) else {"raw": payload}


def post_json(base_url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        response = client.post(path, json=payload)
        response.raise_for_status()
        body = response.json()
    return body if isinstance(body, dict) else {"raw": body}


def wait_for_port(host: str, port: int, timeout_seconds: float) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.2)
    return False


def list_pids_for_port(port: int) -> list[int]:
    command = ["ss", "-ltnp", f"sport = :{port}"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return []
    pids: list[int] = []
    for chunk in result.stdout.split("pid=")[1:]:
        pid_text = chunk.split(",", 1)[0].split(")", 1)[0].strip()
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid not in pids:
            pids.append(pid)
    return pids


def stop_port_processes(port: int, timeout_seconds: float = 10.0) -> list[int]:
    stopped_pids: list[int] = []
    for pid in list_pids_for_port(port):
        try:
            os.kill(pid, signal.SIGTERM)
            stopped_pids.append(pid)
        except ProcessLookupError:
            continue
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        live_pids = list_pids_for_port(port)
        if not any(pid in live_pids for pid in stopped_pids):
            return stopped_pids
        time.sleep(0.2)
    for pid in list_pids_for_port(port):
        if pid in stopped_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    return stopped_pids


def build_runtime_report(
    *,
    base_url: str,
    env_path: Path,
    port: int,
    pid: int | None = None,
    launch_command: list[str] | None = None,
    stopped_pids: list[int] | None = None,
) -> dict[str, Any]:
    env_values = parse_env_file(env_path)
    health_payload = fetch_json(base_url, "/health")
    report: dict[str, Any] = {
        "checked_at": time.time(),
        "base_url": base_url,
        "port": port,
        "project_root": str(PROJECT_ROOT),
        "env_path": str(env_path),
        "pid": pid,
        "launch_command": launch_command or [],
        "stopped_pids": stopped_pids or [],
        "expected_provider": env_values.get("LLM_PROVIDER"),
        "expected_anthropic_model": env_values.get("ANTHROPIC_MODEL"),
        "expected_anthropic_api_key_configured": bool(env_values.get("ANTHROPIC_API_KEY")),
        "health": health_payload,
    }
    report["parity_ok"] = (
        health_payload.get("status") == "ok"
        and health_payload.get("llm_provider") == report["expected_provider"]
        and bool(health_payload.get("llm_configured")) == bool(report["expected_anthropic_api_key_configured"] or report["expected_provider"] == "none")
    )
    return report


def build_control_conversation_payload(order_id: str) -> dict[str, Any]:
    return {
        "order_id": order_id,
        "language": "uk",
        "customer": {
            "name": "Ірина",
            "phone": "+380931660713",
        },
        "product": {
            "name": "Фен AirStyle Basic",
            "description": "Базова модель",
            "price_uah": 1999,
            "improved_model_name": "AirStyle Pro",
            "improved_model_description": "має потужніший мотор і кращу укладку",
            "improved_model_price_uah": 2499,
        },
        "objection_examples": [
            "Дорого",
            "Мені треба подумати",
        ],
    }


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)


def restart_clean_runtime(
    *,
    base_url: str,
    port: int,
    env_path: Path,
    report_path: Path,
    stdout_path: Path,
    stderr_path: Path,
    wait_seconds: float,
) -> dict[str, Any]:
    stopped_pids = stop_port_processes(port)
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(PROJECT_ROOT / ".venv" / "bin" / "python"),
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    with stdout_path.open("ab") as stdout_handle, stderr_path.open("ab") as stderr_handle:
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            stdout=stdout_handle,
            stderr=stderr_handle,
            start_new_session=True,
        )
    if not wait_for_port("127.0.0.1", port, wait_seconds):
        raise RuntimeError(f"Port {port} did not open within {wait_seconds} seconds")
    report = build_runtime_report(
        base_url=base_url,
        env_path=env_path,
        port=port,
        pid=process.pid,
        launch_command=command,
        stopped_pids=stopped_pids,
    )
    report["fresh_runtime"] = True
    report["started_at"] = time.time()
    atomic_write_json(report_path, report)
    return report


def build_latency_split(summary: dict[str, Any]) -> dict[str, Any]:
    latency_split = summary.get("latency_split")
    if isinstance(latency_split, dict) and latency_split:
        return latency_split
    split: dict[str, Any] = {}
    last_stage_name: str | None = None
    last_stage_ts: float | None = None
    first_stage_ts: float | None = None
    for stage_name in LATENCY_SPLIT_STAGES:
        raw_value = summary.get(stage_name)
        try:
            stage_ts = float(raw_value) if raw_value is not None else None
        except (TypeError, ValueError):
            stage_ts = None
        split[stage_name] = stage_ts
        if stage_ts is None:
            continue
        if first_stage_ts is None:
            first_stage_ts = stage_ts
        if last_stage_name is not None and last_stage_ts is not None:
            split[f"{last_stage_name}__to__{stage_name}"] = max(stage_ts - last_stage_ts, 0.0)
        last_stage_name = stage_name
        last_stage_ts = stage_ts
    if first_stage_ts is not None and last_stage_ts is not None:
        split["end_to_end_seconds"] = max(last_stage_ts - first_stage_ts, 0.0)
    return split


def verify_session_artifacts(session_dir: Path) -> dict[str, Any]:
    summary_path = session_dir / "runtime-audio-delivery.json"
    events_path = session_dir / "runtime-audio-delivery.jsonl"
    transport_state_path = session_dir / "transport-supervisor" / "transport-state.json"
    worker_turns_path = session_dir / "worker-turns.jsonl"
    result: dict[str, Any] = {
        "session_dir": str(session_dir),
        "summary_exists": summary_path.exists(),
        "events_exists": events_path.exists(),
        "transport_state_exists": transport_state_path.exists(),
        "worker_turns_exists": worker_turns_path.exists(),
        "required_timing_fields": list(REQUIRED_TIMING_FIELDS),
        "missing_timing_fields": [],
        "null_timing_fields": [],
        "ok": False,
    }
    if summary_path.exists():
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        result["summary"] = payload
        result["latency_split"] = build_latency_split(payload)
        for field_name in REQUIRED_TIMING_FIELDS:
            if field_name not in payload:
                result["missing_timing_fields"].append(field_name)
            elif payload.get(field_name) is None:
                result["null_timing_fields"].append(field_name)
    result["ok"] = (
        result["summary_exists"]
        and result["events_exists"]
        and result["transport_state_exists"]
        and result["worker_turns_exists"]
        and not result["missing_timing_fields"]
        and not result["null_timing_fields"]
    )
    return result


def verify_bridge_session_artifacts(session_id: str, order_id: str) -> dict[str, Any]:
    from app.config import Settings

    settings = Settings()
    session_dir = _resolve_project_path(settings.binotel_sip_bridge_session_dir)
    conversation_dir = _resolve_project_path(settings.conversation_log_dir)
    session_file = session_dir / f"{session_id}.json"
    conversation_file = conversation_dir / f"{order_id}.jsonl"
    result: dict[str, Any] = {
        "session_id": session_id,
        "order_id": order_id,
        "bridge_session_file": str(session_file),
        "bridge_session_exists": session_file.exists(),
        "conversation_log_file": str(conversation_file),
        "conversation_log_exists": conversation_file.exists(),
        "ok": False,
    }
    if session_file.exists():
        payload = json.loads(session_file.read_text(encoding="utf-8"))
        result["bridge_session"] = payload
    result["ok"] = result["bridge_session_exists"] and result["conversation_log_exists"]
    return result


def latest_session_dir(runtime_root: Path) -> Path:
    candidates = [path for path in runtime_root.iterdir() if path.is_dir()]
    if not candidates:
        raise FileNotFoundError(f"No session directories found in {runtime_root}")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def run_control_scenario(
    *,
    base_url: str,
    report_path: Path,
    env_path: Path,
    restart_runtime: bool,
    port: int,
    stdout_path: Path,
    stderr_path: Path,
    wait_seconds: float,
) -> dict[str, Any]:
    runtime_report: dict[str, Any] | None = None
    if restart_runtime:
        runtime_report = restart_clean_runtime(
            base_url=base_url,
            port=port,
            env_path=env_path,
            report_path=DEFAULT_REPORT_PATH.resolve(),
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            wait_seconds=wait_seconds,
        )
    else:
        runtime_report = build_runtime_report(base_url=base_url, env_path=env_path, port=port)
        atomic_write_json(DEFAULT_REPORT_PATH.resolve(), runtime_report)

    seed = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    order_id = f"control-order-{seed}-{uuid4().hex[:6]}"
    general_call_id = f"control-gc-{seed}-{uuid4().hex[:6]}"
    conversation_payload = build_control_conversation_payload(order_id)
    start_response = post_json(base_url, "/api/conversation/start", conversation_payload)
    bootstrap_response = post_json(
        base_url,
        "/api/binotel/sip-bridge/bootstrap",
        {
            "order_id": order_id,
            "general_call_id": general_call_id,
            "external_number": conversation_payload["customer"]["phone"],
            "metadata": {"control_run": "true"},
        },
    )
    session_id = str(bootstrap_response["session_id"])
    turns: list[dict[str, Any]] = []
    all_actions_match = True
    for user_message, expected_action in CONTROL_TURNS:
        reply_response = post_json(
            base_url,
            "/api/binotel/sip-bridge/session-reply",
            {
                "session_id": session_id,
                "user_message": user_message,
            },
        )
        actual_action = str(reply_response.get("suggested_action") or "")
        turns.append(
            {
                "user_message": user_message,
                "expected_action": expected_action,
                "actual_action": actual_action,
                "reply": reply_response.get("reply"),
                "ok": actual_action == expected_action,
            }
        )
        all_actions_match = all_actions_match and actual_action == expected_action

    bridge_artifacts = verify_bridge_session_artifacts(session_id, order_id)
    report = {
        "checked_at": time.time(),
        "base_url": base_url,
        "runtime_report": runtime_report,
        "control_seed": seed,
        "order_id": order_id,
        "general_call_id": general_call_id,
        "session_id": session_id,
        "conversation_start": start_response,
        "bootstrap": bootstrap_response,
        "turns": turns,
        "bridge_artifacts": bridge_artifacts,
        "ok": bool(runtime_report.get("parity_ok")) and all_actions_match and bool(bridge_artifacts.get("ok")),
    }
    atomic_write_json(report_path, report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keep live runtime hygiene for the 8002 backend and session artifacts.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    restart_parser = subparsers.add_parser("restart-8002", help="Stop lingering 8002, start fresh 8002 and write a runtime report.")
    restart_parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    restart_parser.add_argument("--port", type=int, default=8002)
    restart_parser.add_argument("--env-path", default=str(PROJECT_ROOT / ".env"))
    restart_parser.add_argument("--report-path", default=str(DEFAULT_REPORT_PATH))
    restart_parser.add_argument("--stdout-path", default=str(DEFAULT_STDOUT_PATH))
    restart_parser.add_argument("--stderr-path", default=str(DEFAULT_STDERR_PATH))
    restart_parser.add_argument("--wait-seconds", type=float, default=20.0)

    report_parser = subparsers.add_parser("report-8002", help="Read /health and .env and emit a current runtime parity report.")
    report_parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    report_parser.add_argument("--port", type=int, default=8002)
    report_parser.add_argument("--env-path", default=str(PROJECT_ROOT / ".env"))
    report_parser.add_argument("--report-path", default=str(DEFAULT_REPORT_PATH))

    session_parser = subparsers.add_parser("verify-session", help="Verify live session artifacts and timing files.")
    session_parser.add_argument("--session-dir", default=None)
    session_parser.add_argument("--runtime-root", default=str(PROJECT_ROOT / ".runtime"))

    control_parser = subparsers.add_parser(
        "control-run",
        help="Run a reproducible backend control scenario on 8002 with optional fresh restart.",
    )
    control_parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    control_parser.add_argument("--port", type=int, default=8002)
    control_parser.add_argument("--env-path", default=str(PROJECT_ROOT / ".env"))
    control_parser.add_argument("--report-path", default=str(DEFAULT_CONTROL_REPORT_PATH))
    control_parser.add_argument("--stdout-path", default=str(DEFAULT_STDOUT_PATH))
    control_parser.add_argument("--stderr-path", default=str(DEFAULT_STDERR_PATH))
    control_parser.add_argument("--wait-seconds", type=float, default=20.0)
    control_parser.add_argument("--no-restart", action="store_true", help="Do not restart 8002 before control run.")

    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "restart-8002":
        report = restart_clean_runtime(
            base_url=args.base_url,
            port=args.port,
            env_path=Path(args.env_path).resolve(),
            report_path=Path(args.report_path).resolve(),
            stdout_path=Path(args.stdout_path).resolve(),
            stderr_path=Path(args.stderr_path).resolve(),
            wait_seconds=float(args.wait_seconds),
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "report-8002":
        report = build_runtime_report(
            base_url=args.base_url,
            env_path=Path(args.env_path).resolve(),
            port=args.port,
        )
        atomic_write_json(Path(args.report_path).resolve(), report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "control-run":
        report = run_control_scenario(
            base_url=args.base_url,
            report_path=Path(args.report_path).resolve(),
            env_path=Path(args.env_path).resolve(),
            restart_runtime=not bool(args.no_restart),
            port=args.port,
            stdout_path=Path(args.stdout_path).resolve(),
            stderr_path=Path(args.stderr_path).resolve(),
            wait_seconds=float(args.wait_seconds),
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1
    runtime_root = Path(args.runtime_root).resolve()
    session_dir = Path(args.session_dir).resolve() if args.session_dir else latest_session_dir(runtime_root)
    result = verify_session_artifacts(session_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
