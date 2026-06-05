from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.binotel_baresip_ingest_observability import append_timeline_event, update_timeline_summary
from scripts.binotel_baresip_transport import write_profile
from scripts.runtime_hygiene_guard import build_control_conversation_payload


@dataclass
class MediaBridgeArtifacts:
    session_dir: Path
    assistant_mp3_path: Path
    assistant_wav_path: Path
    playback_spool_dir: Path
    latest_assistant_wav_path: Path
    hold_audio_source_path: Path
    tx_audio_source_path: Path
    profile_dir: Path
    dumps_dir: Path
    metadata_path: Path
    bootstrap_payload: dict[str, Any]


class BackendBridgeClient:
    def __init__(self, api_client: httpx.Client) -> None:
        self.api_client = api_client

    def start_conversation(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self.api_client.post("/api/conversation/start", json=payload)
        response.raise_for_status()
        return response.json()

    def get_runtime_config(self) -> dict[str, Any]:
        response = self.api_client.get("/api/binotel/sip-runtime-config")
        response.raise_for_status()
        return response.json()

    def bootstrap_session(
        self,
        *,
        order_id: str | None,
        general_call_id: str | None,
        external_number: str | None,
        session_id: str | None,
        customer_name: str | None = None,
        campaign_id: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response = self.api_client.post(
            "/api/binotel/sip-bridge/bootstrap",
            json={
                "session_id": session_id,
                "order_id": order_id,
                "general_call_id": general_call_id,
                "external_number": external_number,
                "customer_name": customer_name,
                "campaign_id": campaign_id,
                "metadata": metadata or {"source": "baresip-media-bridge"},
            },
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = ""
            try:
                detail = str((exc.response.json() or {}).get("detail") or "")
            except Exception:
                detail = ""
            if exc.response.status_code == 404 and order_id and "Order context is missing" in detail:
                self.start_conversation(build_control_conversation_payload(order_id))
                response = self.api_client.post(
                    "/api/binotel/sip-bridge/bootstrap",
                    json={
                        "session_id": session_id,
                        "order_id": order_id,
                        "general_call_id": general_call_id,
                        "external_number": external_number,
                        "customer_name": customer_name,
                        "campaign_id": campaign_id,
                        "metadata": metadata or {"source": "baresip-media-bridge"},
                    },
                )
                response.raise_for_status()
            else:
                raise
        return response.json()

    def synthesize(self, *, text: str, language: str, voice_id: str | None, voice_profile: str | None = None) -> bytes:
        response = self.api_client.post(
            "/api/audio/speak",
            json={"text": text, "language": language, "voice_id": voice_id, "voice_profile": voice_profile},
        )
        response.raise_for_status()
        return response.content


def convert_mp3_to_wav(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp3_path),
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-f",
        "wav",
        str(wav_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg conversion failed: {result.stderr.strip()}")


def prepare_tx_audio_alias(session_id: str, target_wav_path: Path) -> Path:
    alias_path = Path("/tmp") / f"binotel-{session_id}-tx.wav"
    if alias_path.exists() or alias_path.is_symlink():
        alias_path.unlink()
    try:
        alias_path.symlink_to(target_wav_path)
    except OSError:
        shutil.copyfile(target_wav_path, alias_path)
    return alias_path


def create_silence_wav(wav_path: Path, *, duration_seconds: float, sample_rate: int = 8000, channels: int = 1) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    frame_count = max(1, int(sample_rate * duration_seconds))
    silence_bytes = b"\x00\x00" * frame_count * channels
    with wave.open(str(wav_path), "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(silence_bytes)


def append_silence_tail(
    source_wav_path: Path,
    output_wav_path: Path,
    *,
    tail_seconds: float,
    sample_rate: int = 8000,
    channels: int = 1,
) -> None:
    with wave.open(str(source_wav_path), "rb") as source_wav:
        params = source_wav.getparams()
        frames = source_wav.readframes(source_wav.getnframes())
    tail_frame_count = max(1, int(sample_rate * tail_seconds))
    silence_tail = b"\x00\x00" * tail_frame_count * channels
    with wave.open(str(output_wav_path), "wb") as output_wav:
        output_wav.setparams(params)
        output_wav.writeframes(frames)
        output_wav.writeframes(silence_tail)


def get_wav_duration_seconds(wav_path: Path) -> float:
    with wave.open(str(wav_path), "rb") as wav_file:
        frame_rate = float(wav_file.getframerate() or 8000)
        return wav_file.getnframes() / frame_rate if frame_rate > 0 else 0.0


SUPPORTED_RUNTIME_PROFILES = {"default", "s2", "s3"}


def _normalize_runtime_profile(profile_name: str | None) -> str:
    normalized = str(profile_name or "").strip().lower() or "default"
    if normalized not in SUPPORTED_RUNTIME_PROFILES:
        raise ValueError(f"Unknown runtime profile: {profile_name}")
    return normalized


def _build_bootstrap_metadata(profile_name: str | None) -> dict[str, str]:
    normalized = _normalize_runtime_profile(profile_name)
    metadata = {
        "source": "baresip-media-bridge",
        "runtime_channel": "sip_live",
        "runtime_profile": normalized,
        "fast_voice_policy": "true",
        "bounded_llm_fallback_enabled": "false",
    }
    if normalized == "s2":
        metadata["fast_voice_policy"] = "false"
        metadata["bounded_llm_fallback_enabled"] = "true"
    elif normalized == "s3":
        metadata["fast_voice_policy"] = "false"
        metadata["bounded_llm_fallback_enabled"] = "true"
        metadata["spoken_script_id"] = "S3-UA-RESILIENCE-FALLBACK-BIG-001"
    return metadata


def _assert_session_dir_is_fresh(
    session_dir: Path,
    *,
    allow_reuse: bool,
) -> None:
    if not session_dir.exists():
        return
    if allow_reuse:
        return
    try:
        has_any_files = any(session_dir.iterdir())
    except FileNotFoundError:
        return
    if has_any_files:
        raise RuntimeError(f"Session dir already exists and is not empty: {session_dir}")


def _build_session_bootstrap_payload(
    *,
    runtime_profile: str,
    base_url: str,
    order_id: str | None,
    general_call_id: str | None,
    external_number: str | None,
    session_id: str | None,
    customer_name: str | None,
    campaign_id: str | None,
    bootstrap_metadata: dict[str, str],
    runtime_config: dict[str, Any],
    bootstrap: dict[str, Any],
    assistant_opening_mp3: Path,
    assistant_opening_wav: Path,
    assistant_opening_duration_seconds: float,
    assistant_opening_guard_seconds: float,
    playback_spool_dir: Path,
    latest_assistant_wav: Path,
    hold_audio_source_path: Path,
    tx_audio_source_path: Path,
    baresip_profile_dir: Path,
    baresip_dumps_dir: Path,
) -> dict[str, Any]:
    return {
        "runtime_profile": runtime_profile,
        "bootstrap_request": {
            "base_url": base_url,
            "order_id": order_id,
            "general_call_id": general_call_id,
            "external_number": external_number,
            "session_id": session_id,
            "customer_name": customer_name,
            "campaign_id": campaign_id,
        },
        "bootstrap_metadata": bootstrap_metadata,
        "runtime_config": runtime_config,
        "bootstrap": bootstrap,
        "assistant_opening_mp3": str(assistant_opening_mp3),
        "assistant_opening_wav": str(assistant_opening_wav),
        "assistant_opening_duration_seconds": assistant_opening_duration_seconds,
        "assistant_opening_guard_seconds": assistant_opening_guard_seconds,
        "playback_spool_dir": str(playback_spool_dir),
        "latest_assistant_wav": str(latest_assistant_wav),
        "await_call_established_for_audio": True,
        "call_established_ts": None,
        "accept_audio_after_ts": None,
        "hold_audio_source_path": str(hold_audio_source_path),
        "tx_audio_source_path": str(tx_audio_source_path),
        "baresip_profile_dir": str(baresip_profile_dir),
        "baresip_dumps_dir": str(baresip_dumps_dir),
    }


def prepare_media_bridge_session(
    *,
    base_url: str,
    session_root: Path,
    order_id: str | None,
    general_call_id: str | None,
    external_number: str | None,
    session_id: str | None,
    customer_name: str | None,
    campaign_id: str | None,
    audio_player: str,
    ctrl_tcp_listen: str,
    sip_password: str | None = None,
    enable_sndfile: bool = True,
    runtime_profile: str | None = None,
    allow_session_reuse: bool = False,
) -> MediaBridgeArtifacts:
    with httpx.Client(base_url=base_url, timeout=90.0) as api_client:
        client = BackendBridgeClient(api_client)
        runtime_config = client.get_runtime_config()
        profile_name = _normalize_runtime_profile(runtime_profile)
        metadata = _build_bootstrap_metadata(profile_name)
        bootstrap = client.bootstrap_session(
            order_id=order_id,
            general_call_id=general_call_id,
            external_number=external_number,
            session_id=session_id,
            customer_name=customer_name,
            campaign_id=campaign_id,
            metadata=metadata,
        )
        resolved_session_id = bootstrap["session_id"]
        session_dir = session_root / resolved_session_id
        _assert_session_dir_is_fresh(session_dir, allow_reuse=allow_session_reuse)
        media_dir = session_dir / "media"
        playback_spool_dir = media_dir / "playback-spool"
        profile_dir = session_dir / "baresip-profile"
        dumps_dir = session_dir / "baresip-dumps"
        media_dir.mkdir(parents=True, exist_ok=True)
        playback_spool_dir.mkdir(parents=True, exist_ok=True)
        dumps_dir.mkdir(parents=True, exist_ok=True)

        assistant_mp3_path = media_dir / "assistant-opening.mp3"
        assistant_wav_path = media_dir / "assistant-opening.wav"
        latest_assistant_wav_path = playback_spool_dir / "latest-assistant.wav"
        hold_wav_path = media_dir / "hold-silence.wav"
        opener_text = bootstrap["conversation_start"]["reply"]
        assistant_audio = client.synthesize(
            text=opener_text,
            language=bootstrap["language"],
            voice_id=bootstrap["speech_config"].get("tts_default_voice_id"),
            voice_profile=bootstrap["speech_config"].get("tts_voice_profile"),
        )
        assistant_mp3_path.write_bytes(assistant_audio)
        convert_mp3_to_wav(assistant_mp3_path, assistant_wav_path)
        append_silence_tail(assistant_wav_path, latest_assistant_wav_path, tail_seconds=90.0)
        create_silence_wav(hold_wav_path, duration_seconds=90.0)
        hold_audio_source_path = prepare_tx_audio_alias(f"{resolved_session_id}-hold", hold_wav_path)
        tx_audio_source_path = prepare_tx_audio_alias(resolved_session_id, latest_assistant_wav_path)
        opening_duration_seconds = get_wav_duration_seconds(assistant_wav_path)
        opening_guard_seconds = 0.8

        write_profile(
            runtime_config,
            profile_dir=profile_dir,
            # Keep early media silent; the real opening is started post-answer
            # via ctrl_tcp /ausrc so the called party does not miss the prompt.
            audio_source=f"aufile,{hold_audio_source_path}",
            audio_player=audio_player,
            ctrl_tcp_listen=ctrl_tcp_listen,
            snd_path=str(dumps_dir) if enable_sndfile else None,
            enable_sndfile=enable_sndfile,
            sip_password=sip_password or os.environ.get("BINOTEL_SIP_PASSWORD"),
        )

        metadata_path = session_dir / "session-bootstrap.json"
        metadata_path.write_text(
            json.dumps(
                _build_session_bootstrap_payload(
                    runtime_profile=profile_name,
                    base_url=base_url,
                    order_id=order_id,
                    general_call_id=general_call_id,
                    external_number=external_number,
                    session_id=session_id,
                    customer_name=customer_name,
                    campaign_id=campaign_id,
                    bootstrap_metadata=metadata,
                    runtime_config=runtime_config,
                    bootstrap=bootstrap,
                    assistant_opening_mp3=assistant_mp3_path,
                    assistant_opening_wav=assistant_wav_path,
                    assistant_opening_duration_seconds=opening_duration_seconds,
                    assistant_opening_guard_seconds=opening_guard_seconds,
                    playback_spool_dir=playback_spool_dir,
                    latest_assistant_wav=latest_assistant_wav_path,
                    hold_audio_source_path=hold_audio_source_path,
                    tx_audio_source_path=tx_audio_source_path,
                    baresip_profile_dir=profile_dir,
                    baresip_dumps_dir=dumps_dir,
                ),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        update_timeline_summary(
            session_dir,
            overwrite=True,
            session_id=resolved_session_id,
            call_established_at=None,
            accept_audio_after_ts=None,
            first_segment_seen_at=None,
            first_segment_buffered_at=None,
            first_segment_discarded_at=None,
            first_segment_transcribed_at=None,
            first_segment_accepted_at=None,
            drop_reason=None,
        )
        append_timeline_event(
            session_dir,
            "session_bootstrapped",
            session_id=resolved_session_id,
            opening_duration_seconds=opening_duration_seconds,
            opening_guard_seconds=opening_guard_seconds,
        )

    return MediaBridgeArtifacts(
        session_dir=session_dir,
        assistant_mp3_path=assistant_mp3_path,
        assistant_wav_path=assistant_wav_path,
        playback_spool_dir=playback_spool_dir,
        latest_assistant_wav_path=latest_assistant_wav_path,
        hold_audio_source_path=hold_audio_source_path,
        tx_audio_source_path=tx_audio_source_path,
        profile_dir=profile_dir,
        dumps_dir=dumps_dir,
        metadata_path=metadata_path,
        bootstrap_payload=bootstrap,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prepare a practical TX-side media bridge kit for Binotel baresip transport."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8002", help="Backend base URL.")
    parser.add_argument(
        "--session-root",
        default=".runtime/binotel-media-bridge",
        help="Root directory for generated media bridge sessions.",
    )
    parser.add_argument("--order-id", default=None, help="Order ID to bootstrap.")
    parser.add_argument("--general-call-id", default="gc-media-001", help="generalCallID for tracking.")
    parser.add_argument("--external-number", default=None, help="Customer phone for fallback matching.")
    parser.add_argument("--session-id", default=None, help="Optional fixed SIP session ID.")
    parser.add_argument("--customer-name", default=None, help="Optional customer name.")
    parser.add_argument("--campaign-id", default=None, help="Optional campaign ID.")
    parser.add_argument(
        "--audio-player",
        default="aubridge,binotel-loop",
        help="baresip audio_player value; keep hardware-independent by default.",
    )
    parser.add_argument("--ctrl-tcp-listen", default="127.0.0.1:4444", help="ctrl_tcp listen address.")
    parser.add_argument(
        "--disable-sndfile",
        action="store_true",
        help="Generate a profile without sndfile dumps. Useful when the local sndfile module is unstable.",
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

    artifacts = prepare_media_bridge_session(
        base_url=args.base_url,
        session_root=Path(args.session_root).resolve(),
        order_id=args.order_id,
        general_call_id=args.general_call_id,
        external_number=args.external_number,
        session_id=args.session_id,
        customer_name=args.customer_name,
        campaign_id=args.campaign_id,
        audio_player=args.audio_player,
        ctrl_tcp_listen=args.ctrl_tcp_listen,
        sip_password=os.environ.get("BINOTEL_SIP_PASSWORD"),
        enable_sndfile=not args.disable_sndfile,
        runtime_profile=args.runtime_profile,
        allow_session_reuse=bool(args.allow_session_reuse),
    )

    print(
        json.dumps(
            {
                "session_id": artifacts.bootstrap_payload["session_id"],
                "order_id": artifacts.bootstrap_payload["order_id"],
                "assistant_opening_wav": str(artifacts.assistant_wav_path),
                "playback_spool_dir": str(artifacts.playback_spool_dir),
                "latest_assistant_wav": str(artifacts.latest_assistant_wav_path),
                "hold_audio_source_path": str(artifacts.hold_audio_source_path),
                "tx_audio_source_path": str(artifacts.tx_audio_source_path),
                "baresip_profile_dir": str(artifacts.profile_dir),
                "baresip_dumps_dir": str(artifacts.dumps_dir),
                "metadata_path": str(artifacts.metadata_path),
                "notes": [
                    "This prepares TX-side media for baresip via aufile and enables WAV dumps via sndfile.",
                    "Incoming caller audio still needs segmentation/upload logic for automated STT.",
                    "Use --disable-sndfile if the local baresip sndfile module crashes during live calls.",
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
