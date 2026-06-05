from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from scripts.binotel_baresip_audio_worker import (
    AudioWorkerArtifacts,
    flush_pending_first_turn_on_shutdown,
    run_worker_loop,
)
from scripts.binotel_baresip_call_probe import normalize_dial_target
from scripts.binotel_baresip_media_bridge import MediaBridgeArtifacts, prepare_media_bridge_session
from scripts.binotel_rtp_sniffer import sniff_rtp_to_wav_segments
from scripts.binotel_baresip_supervisor import (
    BIG_CALL_DEADLINE_CONFIG,
    BIG_CALL_RUN_SECONDS,
    SupervisorDeadlineConfig,
    SupervisorArtifacts,
    run_supervisor,
)

END_TO_END_AUXILIARY_RUNTIME_GRACE_SECONDS = 90.0
END_TO_END_MIN_AUXILIARY_RUNTIME_SECONDS = 360.0
FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS = 0.1
FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS = 0.05
FAST_VOICE_SETTLE_SECONDS = 0.15


def _default_sip_password() -> str | None:
    explicit_env = os.environ.get("BINOTEL_SIP_PASSWORD")
    if explicit_env:
        return explicit_env
    return Settings().binotel_sip_password


def _resolve_general_call_id(general_call_id: str | None) -> str:
    if isinstance(general_call_id, str) and general_call_id.strip():
        return general_call_id.strip()
    return f"gc-live-{int(time.time() * 1000)}"


def _preflight_runtime_profile_requirements(runtime_profile: str) -> None:
    normalized_profile = str(runtime_profile or "").strip().lower() or "default"
    if normalized_profile not in {"default", "s2", "s3"}:
        raise RuntimeError(f"Unknown runtime profile: {runtime_profile}")
    if normalized_profile in {"s2", "s3"}:
        settings = Settings()
        if settings.llm_provider == "none":
            raise RuntimeError("bounded_llm_fallback_enabled profile requires llm_provider != none")
        if settings.llm_provider == "openai" and not settings.openai_api_key:
            raise RuntimeError("bounded_llm_fallback_enabled profile requires OPENAI_API_KEY")
        if settings.llm_provider == "anthropic" and not settings.anthropic_api_key:
            raise RuntimeError("bounded_llm_fallback_enabled profile requires ANTHROPIC_API_KEY")


def _pick_free_local_tcp_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _resolve_ctrl_tcp_endpoint(
    ctrl_tcp_listen: str | None,
    ctrl_host: str | None,
    ctrl_port: int | None,
) -> tuple[str, str, int]:
    normalized_host = (ctrl_host or "127.0.0.1").strip() or "127.0.0.1"
    if isinstance(ctrl_tcp_listen, str) and ctrl_tcp_listen.strip():
        listen_value = ctrl_tcp_listen.strip()
        host_part, separator, port_part = listen_value.rpartition(":")
        resolved_host = (host_part or normalized_host).strip() or normalized_host
        if separator and port_part.isdigit():
            return listen_value, resolved_host, int(port_part)
        if isinstance(ctrl_port, int) and ctrl_port > 0:
            return f"{resolved_host}:{ctrl_port}", resolved_host, ctrl_port
        resolved_port = _pick_free_local_tcp_port(resolved_host)
        return f"{resolved_host}:{resolved_port}", resolved_host, resolved_port
    if isinstance(ctrl_port, int) and ctrl_port > 0:
        return f"{normalized_host}:{ctrl_port}", normalized_host, ctrl_port
    resolved_port = _pick_free_local_tcp_port(normalized_host)
    return f"{normalized_host}:{resolved_port}", normalized_host, resolved_port


@dataclass
class LiveCallArtifacts:
    media_bridge: MediaBridgeArtifacts
    supervisor: SupervisorArtifacts
    worker_results: list[AudioWorkerArtifacts]
    worker_error: str | None
    dial_target: str
    rtp_sniffer_files: list[str]
    general_call_id: str
    runtime_profile: str
    run_manifest_path: str | None


def _serialize_worker_results(results: list[AudioWorkerArtifacts]) -> list[dict[str, Any]]:
    return [
        {
            "session_id": item.session_id,
            "processed_file": item.processed_file,
            "transcript": item.transcript,
            "assistant_reply": item.assistant_reply,
            "assistant_wav_path": str(item.assistant_wav_path),
            "latest_assistant_wav_path": str(item.latest_assistant_wav_path),
            "state_path": str(item.state_path),
            "turns_log_path": str(item.turns_log_path),
        }
        for item in results
    ]


def run_live_call(
    *,
    base_url: str,
    session_root: Path,
    dial_target: str,
    order_id: str | None,
    general_call_id: str | None,
    external_number: str | None,
    session_id: str | None,
    customer_name: str | None,
    campaign_id: str | None,
    audio_player: str,
    ctrl_tcp_listen: str | None,
    ctrl_host: str | None,
    ctrl_port: int | None,
    startup_timeout: float,
    run_seconds: float,
    poll_interval: float,
    settle_seconds: float,
    preferred_direction: str,
    worker_poll_interval: float,
    worker_max_iterations: int,
    password: str | None,
    enable_sndfile: bool,
    deadline_config: SupervisorDeadlineConfig | None = None,
    runtime_profile: str | None = None,
    allow_session_reuse: bool = False,
) -> LiveCallArtifacts:
    normalized_target = normalize_dial_target(dial_target)
    effective_general_call_id = _resolve_general_call_id(general_call_id)
    effective_runtime_profile = str(runtime_profile or "").strip().lower() or "default"
    _preflight_runtime_profile_requirements(effective_runtime_profile)
    effective_ctrl_tcp_listen, effective_ctrl_host, effective_ctrl_port = _resolve_ctrl_tcp_endpoint(
        ctrl_tcp_listen,
        ctrl_host,
        ctrl_port,
    )
    auxiliary_runtime_seconds = max(
        run_seconds + END_TO_END_AUXILIARY_RUNTIME_GRACE_SECONDS,
        END_TO_END_MIN_AUXILIARY_RUNTIME_SECONDS,
    )
    bootstrap_external_number = external_number or normalized_target
    media_artifacts = prepare_media_bridge_session(
        base_url=base_url,
        session_root=session_root,
        order_id=order_id,
        general_call_id=effective_general_call_id,
        external_number=bootstrap_external_number,
        session_id=session_id,
        customer_name=customer_name,
        campaign_id=campaign_id,
        audio_player=audio_player,
        ctrl_tcp_listen=effective_ctrl_tcp_listen,
        sip_password=password,
        enable_sndfile=enable_sndfile,
        runtime_profile=runtime_profile,
        allow_session_reuse=allow_session_reuse,
    )

    worker_results: list[AudioWorkerArtifacts] = []
    worker_error: str | None = None
    rtp_sniffer_files: list[str] = []
    run_manifest_path: str | None = None
    try:
        run_manifest = {
            "started_at": time.time(),
            "dial_target": normalized_target,
            "general_call_id": effective_general_call_id,
            "runtime_profile": effective_runtime_profile,
            "session_id": str(media_artifacts.bootstrap_payload.get("session_id") or ""),
            "session_dir": str(media_artifacts.session_dir),
            "command": "binotel_baresip_live_call.py",
        }
        manifest_path = media_artifacts.session_dir / "run-manifest.json"
        manifest_path.write_text(json.dumps(run_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        run_manifest_path = str(manifest_path)
    except Exception:
        run_manifest_path = None
    effective_worker_iterations = max(
        worker_max_iterations,
        int(auxiliary_runtime_seconds / max(worker_poll_interval, 0.1)) + 5,
    )
    auxiliary_stop_event = threading.Event()

    def worker_runner() -> None:
        nonlocal worker_results, worker_error
        try:
            worker_results = run_worker_loop(
                base_url=base_url,
                session_dir=media_artifacts.session_dir,
                settle_seconds=settle_seconds,
                preferred_direction=preferred_direction,
                poll_interval=worker_poll_interval,
                max_iterations=effective_worker_iterations,
                stop_event=auxiliary_stop_event,
            )
        except Exception as exc:  # pragma: no cover - best effort reporting for live run
            worker_error = str(exc)

    def rtp_sniffer_runner() -> None:
        nonlocal rtp_sniffer_files, worker_error
        try:
            runtime_config: dict[str, Any] = {}
            if media_artifacts.metadata_path.exists():
                metadata = json.loads(media_artifacts.metadata_path.read_text(encoding="utf-8"))
                runtime_config = dict(metadata.get("runtime_config") or {})
            local_ip = runtime_config.get("server_ip") or os.environ.get("BINOTEL_MEDIA_LOCAL_IP")
            if not local_ip:
                return
            artifacts = sniff_rtp_to_wav_segments(
                dumps_dir=media_artifacts.dumps_dir,
                local_ip=str(local_ip),
                remote_ip=runtime_config.get("sip_host") or os.environ.get("BINOTEL_MEDIA_REMOTE_IP"),
                stop_at=time.time() + auxiliary_runtime_seconds,
                stop_event=auxiliary_stop_event,
                session_dir=media_artifacts.session_dir,
            )
            rtp_sniffer_files = [str(path) for path in artifacts.saved_files]
        except Exception as exc:  # pragma: no cover - best effort reporting for live run
            if worker_error is None:
                worker_error = f"rtp sniffer error: {exc}"

    worker_thread = threading.Thread(target=worker_runner, name="binotel-audio-worker", daemon=True)
    sniffer_thread = threading.Thread(target=rtp_sniffer_runner, name="binotel-rtp-sniffer", daemon=True)
    worker_thread.start()
    sniffer_thread.start()
    supervisor_artifacts = run_supervisor(
        profile_dir=media_artifacts.profile_dir,
        session_dir=media_artifacts.session_dir,
        ctrl_host=effective_ctrl_host,
        ctrl_port=effective_ctrl_port,
        startup_timeout=startup_timeout,
        run_seconds=run_seconds,
        deadline_config=deadline_config,
        auto_hold_after_playback=deadline_config is not None,
        command="dial",
        params=normalized_target,
        poll_command="reginfo",
        poll_interval=poll_interval,
        password=password,
        followup_command="ausrc",
        followup_params=f"aufile,{media_artifacts.tx_audio_source_path}",
        followup_event_type="CALL_ESTABLISHED",
        followup_delay=0.3,
    )
    auxiliary_stop_event.set()
    worker_thread.join(timeout=max(5.0, worker_poll_interval * 2 + settle_seconds + 2.0))
    if worker_thread.is_alive() and worker_error is None:
        worker_error = "audio worker did not finish before timeout"
    if not worker_thread.is_alive():
        shutdown_flush_artifact = flush_pending_first_turn_on_shutdown(
            base_url=base_url,
            session_dir=media_artifacts.session_dir,
            settle_seconds=settle_seconds,
            preferred_direction=preferred_direction,
        )
        if shutdown_flush_artifact is not None:
            worker_results.append(shutdown_flush_artifact)
    sniffer_thread.join(timeout=5.0)

    return LiveCallArtifacts(
        media_bridge=media_artifacts,
        supervisor=supervisor_artifacts,
        worker_results=worker_results,
        worker_error=worker_error,
        dial_target=normalized_target,
        rtp_sniffer_files=rtp_sniffer_files,
        general_call_id=effective_general_call_id,
        runtime_profile=effective_runtime_profile,
        run_manifest_path=run_manifest_path,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the practical Binotel live-call flow: bootstrap media, dial via baresip, and poll the audio worker."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8002", help="Backend base URL.")
    parser.add_argument("--session-root", default=".runtime/binotel-media-bridge", help="Root for generated sessions.")
    parser.add_argument("--dial-target", required=True, help="Phone number or SIP URI for the outgoing call.")
    parser.add_argument("--order-id", default=None, help="Order ID for bootstrap.")
    parser.add_argument("--general-call-id", default=None, help="Optional generalCallID for backend tracking.")
    parser.add_argument("--external-number", default=None, help="Optional explicit external number for bootstrap.")
    parser.add_argument("--session-id", default=None, help="Optional fixed session ID.")
    parser.add_argument("--customer-name", default=None, help="Optional customer name.")
    parser.add_argument("--campaign-id", default=None, help="Optional campaign ID.")
    parser.add_argument("--audio-player", default="aubridge,binotel-loop", help="baresip audio_player value.")
    parser.add_argument("--ctrl-tcp-listen", default=None, help="Optional ctrl_tcp listen address for generated profile.")
    parser.add_argument("--ctrl-host", default="127.0.0.1", help="ctrl_tcp host used by supervisor.")
    parser.add_argument("--ctrl-port", type=int, default=None, help="Optional ctrl_tcp port used by supervisor.")
    parser.add_argument("--startup-timeout", type=float, default=5.0, help="Seconds to wait for ctrl_tcp startup.")
    parser.add_argument("--run-seconds", type=float, default=35.0, help="How long the supervisor should keep the call active.")
    parser.add_argument(
        "--big-call",
        action="store_true",
        help="Enable extended deadlines for long calls (run_seconds, post-question window, and pending processing grace).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=FAST_VOICE_SUPERVISOR_POLL_INTERVAL_SECONDS,
        help="Supervisor reginfo polling interval.",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=FAST_VOICE_SETTLE_SECONDS,
        help="Audio dump settle time before STT.",
    )
    parser.add_argument("--preferred-direction", default="decode", help="Preferred sndfile dump direction token.")
    parser.add_argument(
        "--worker-poll-interval",
        type=float,
        default=FAST_VOICE_WORKER_POLL_INTERVAL_SECONDS,
        help="Audio worker polling interval.",
    )
    parser.add_argument("--worker-max-iterations", type=int, default=20, help="Maximum worker polling iterations.")
    parser.add_argument(
        "--disable-sndfile",
        action="store_true",
        help="Disable sndfile WAV dumps for the call. This is useful if the local baresip sndfile module breaks TX audio.",
    )
    parser.add_argument(
        "--password",
        default=_default_sip_password(),
        help="Optional SIP password override; defaults to BINOTEL_SIP_PASSWORD.",
    )
    parser.add_argument(
        "--runtime-profile",
        default="default",
        help="Bootstrap metadata profile: default (fast_voice_policy=true), s2 (fast_voice_policy=false + bounded_llm_fallback_enabled=true), s3 (same + spoken_script_id).",
    )
    parser.add_argument(
        "--allow-session-reuse",
        action="store_true",
        help="Allow reusing an existing non-empty session directory when --session-id is fixed.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    run_seconds = max(float(args.run_seconds), BIG_CALL_RUN_SECONDS) if args.big_call else float(args.run_seconds)
    deadline_config = BIG_CALL_DEADLINE_CONFIG if args.big_call else None
    artifacts = run_live_call(
        base_url=args.base_url,
        session_root=Path(args.session_root).resolve(),
        dial_target=args.dial_target,
        order_id=args.order_id,
        general_call_id=args.general_call_id,
        external_number=args.external_number,
        session_id=args.session_id,
        customer_name=args.customer_name,
        campaign_id=args.campaign_id,
        audio_player=args.audio_player,
        ctrl_tcp_listen=args.ctrl_tcp_listen,
        ctrl_host=args.ctrl_host,
        ctrl_port=args.ctrl_port,
        startup_timeout=args.startup_timeout,
        run_seconds=run_seconds,
        poll_interval=args.poll_interval,
        settle_seconds=args.settle_seconds,
        preferred_direction=args.preferred_direction,
        worker_poll_interval=args.worker_poll_interval,
        worker_max_iterations=args.worker_max_iterations,
        password=args.password,
        enable_sndfile=not args.disable_sndfile,
        deadline_config=deadline_config,
        runtime_profile=args.runtime_profile,
        allow_session_reuse=bool(args.allow_session_reuse),
    )
    print(
        json.dumps(
            {
                "dial_target": artifacts.dial_target,
                "general_call_id": artifacts.general_call_id,
                "runtime_profile": artifacts.runtime_profile,
                "session_id": artifacts.media_bridge.bootstrap_payload.get("session_id"),
                "session_dir": str(artifacts.media_bridge.session_dir),
                "run_manifest_path": artifacts.run_manifest_path,
                "assistant_opening_wav": str(artifacts.media_bridge.assistant_wav_path),
                "latest_assistant_wav": str(artifacts.media_bridge.latest_assistant_wav_path),
                "profile_dir": str(artifacts.media_bridge.profile_dir),
                "dumps_dir": str(artifacts.media_bridge.dumps_dir),
                "transport_state_path": str(artifacts.supervisor.state_path),
                "events_log_path": str(artifacts.supervisor.events_log_path),
                "stdout_log_path": str(artifacts.supervisor.stdout_log_path),
                "stderr_log_path": str(artifacts.supervisor.stderr_log_path),
                "worker_results": _serialize_worker_results(artifacts.worker_results),
                "rtp_sniffer_files": artifacts.rtp_sniffer_files,
                "worker_error": artifacts.worker_error,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
