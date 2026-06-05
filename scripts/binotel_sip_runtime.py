from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx


@dataclass
class RuntimeSessionArtifacts:
    bootstrap_payload: dict[str, Any]
    turns: list[dict[str, Any]]
    audio_files: list[str]
    event_records: list[dict[str, Any]]


class BinotelSipRuntimeClient:
    def __init__(self, api_client: Any) -> None:
        self.api_client = api_client

    def get_runtime_config(self) -> dict[str, Any]:
        response = self.api_client.get("/api/binotel/sip-runtime-config")
        self._raise_for_status(response)
        return response.json()

    def bootstrap_session(
        self,
        *,
        order_id: str | None,
        general_call_id: str | None,
        external_number: str | None,
        customer_name: str | None = None,
        campaign_id: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "order_id": order_id,
            "general_call_id": general_call_id,
            "external_number": external_number,
            "customer_name": customer_name,
            "campaign_id": campaign_id,
            "metadata": metadata or {},
        }
        response = self.api_client.post("/api/binotel/sip-bridge/bootstrap", json=payload)
        self._raise_for_status(response)
        return response.json()

    def report_event(
        self,
        *,
        event_type: str,
        session_id: str,
        order_id: str | None,
        general_call_id: str | None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = self.api_client.post(
            "/api/binotel/sip-bridge/events",
            json={
                "event_type": event_type,
                "session_id": session_id,
                "order_id": order_id,
                "general_call_id": general_call_id,
                "payload": payload or {},
            },
        )
        self._raise_for_status(response)
        return response.json()

    def continue_conversation(
        self,
        *,
        session_id: str,
        user_message: str,
    ) -> dict[str, Any]:
        response = self.api_client.post(
            "/api/binotel/sip-bridge/session-reply",
            json={"session_id": session_id, "user_message": user_message},
        )
        self._raise_for_status(response)
        return response.json()

    def synthesize_reply(
        self,
        *,
        text: str,
        language: str,
        voice_id: str | None = None,
        voice_profile: str | None = None,
    ) -> bytes:
        response = self.api_client.post(
            "/api/audio/speak",
            json={"text": text, "language": language, "voice_id": voice_id, "voice_profile": voice_profile},
        )
        self._raise_for_status(response)
        return response.content

    def _raise_for_status(self, response: Any) -> None:
        if hasattr(response, "raise_for_status"):
            response.raise_for_status()
            return
        status_code = getattr(response, "status_code", 500)
        if status_code >= 400:
            raise RuntimeError(getattr(response, "text", f"http status {status_code}"))


def save_audio_file(base_dir: Path, turn_index: int, audio_bytes: bytes) -> str:
    base_dir.mkdir(parents=True, exist_ok=True)
    file_path = base_dir / f"assistant-turn-{turn_index:02d}.mp3"
    file_path.write_bytes(audio_bytes)
    return str(file_path)


def run_simulated_session(
    client: BinotelSipRuntimeClient,
    *,
    order_id: str | None,
    general_call_id: str | None,
    external_number: str | None,
    utterances: list[str],
    session_id: str,
    save_audio_dir: Path | None = None,
    customer_name: str | None = None,
    campaign_id: str | None = None,
    metadata: dict[str, str] | None = None,
    synthesize_audio: bool = False,
) -> RuntimeSessionArtifacts:
    bootstrap = client.bootstrap_session(
        order_id=order_id,
        general_call_id=general_call_id,
        external_number=external_number,
        customer_name=customer_name,
        campaign_id=campaign_id,
        metadata=metadata,
    )
    turns: list[dict[str, Any]] = []
    audio_files: list[str] = []
    event_records: list[dict[str, Any]] = []

    event_records.append(
        client.report_event(
            event_type="session-started",
            session_id=session_id,
            order_id=bootstrap["order_id"],
            general_call_id=bootstrap.get("general_call_id"),
            payload={"provider": bootstrap.get("provider")},
        )
    )

    session_id = bootstrap["session_id"]
    assistant_reply = bootstrap["conversation_start"]["reply"]
    turns.append(
        {
            "turn": 0,
            "user_message": None,
            "assistant_reply": assistant_reply,
            "suggested_action": "opening",
        }
    )

    if synthesize_audio and save_audio_dir is not None:
        audio_files.append(
            save_audio_file(
                save_audio_dir,
                0,
                client.synthesize_reply(
                    text=assistant_reply,
                    language=bootstrap["language"],
                    voice_id=bootstrap["speech_config"].get("tts_default_voice_id"),
                    voice_profile=bootstrap["speech_config"].get("tts_voice_profile"),
                ),
            )
        )

    for index, utterance in enumerate(utterances, start=1):
        event_records.append(
            client.report_event(
                event_type="user-utterance",
                session_id=session_id,
                order_id=bootstrap["order_id"],
                general_call_id=bootstrap.get("general_call_id"),
                payload={"text": utterance, "turn": index},
            )
        )
        response = client.continue_conversation(
            session_id=session_id,
            user_message=utterance,
        )
        assistant_reply = response["reply"]
        turns.append(
            {
                "turn": index,
                "user_message": utterance,
                "assistant_reply": assistant_reply,
                "suggested_action": response["suggested_action"],
            }
        )

        if synthesize_audio and save_audio_dir is not None:
            audio_files.append(
                save_audio_file(
                    save_audio_dir,
                    index,
                    client.synthesize_reply(
                        text=assistant_reply,
                        language=response["language"],
                        voice_id=(response.get("speech_config") or bootstrap["speech_config"]).get("tts_default_voice_id"),
                        voice_profile=(response.get("speech_config") or bootstrap["speech_config"]).get(
                            "tts_voice_profile"
                        ),
                    ),
                )
            )

    event_records.append(
        client.report_event(
            event_type="session-finished",
            session_id=session_id,
            order_id=bootstrap["order_id"],
            general_call_id=bootstrap.get("general_call_id"),
            payload={"turn_count": len(turns)},
        )
    )
    return RuntimeSessionArtifacts(
        bootstrap_payload=bootstrap,
        turns=turns,
        audio_files=audio_files,
        event_records=event_records,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a simulated Binotel SIP runtime session against the backend bridge endpoints."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8002", help="Base URL of the backend service.")
    parser.add_argument("--order-id", default=None, help="Order ID to bootstrap.")
    parser.add_argument("--general-call-id", default="gc-simulated-001", help="generalCallID for tracking.")
    parser.add_argument("--external-number", default=None, help="Customer phone for fallback matching.")
    parser.add_argument("--customer-name", default=None, help="Optional customer name from SIP runtime.")
    parser.add_argument("--campaign-id", default=None, help="Optional campaign identifier.")
    parser.add_argument("--session-id", default="sip-session-demo-001", help="Runtime session identifier.")
    parser.add_argument(
        "--utterance",
        action="append",
        default=[],
        help="User utterance to replay; can be provided multiple times.",
    )
    parser.add_argument(
        "--utterances-file",
        default=None,
        help="Optional text file with one user utterance per line.",
    )
    parser.add_argument(
        "--save-audio-dir",
        default=None,
        help="Directory to save synthesized assistant replies as mp3 files.",
    )
    parser.add_argument(
        "--synthesize-audio",
        action="store_true",
        help="Also call /api/audio/speak and save assistant audio to --save-audio-dir.",
    )
    parser.add_argument(
        "--print-runtime-config",
        action="store_true",
        help="Print /api/binotel/sip-runtime-config before starting the session.",
    )
    return parser


def load_utterances(args: argparse.Namespace) -> list[str]:
    utterances = list(args.utterance)
    if args.utterances_file:
        file_path = Path(args.utterances_file).resolve()
        utterances.extend([line.strip() for line in file_path.read_text(encoding="utf-8").splitlines() if line.strip()])
    return utterances


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    utterances = load_utterances(args)
    save_audio_dir = Path(args.save_audio_dir).resolve() if args.save_audio_dir else None

    with httpx.Client(base_url=args.base_url, timeout=90.0) as api_client:
        client = BinotelSipRuntimeClient(api_client)
        if args.print_runtime_config:
            print(json.dumps(client.get_runtime_config(), ensure_ascii=False, indent=2))

        artifacts = run_simulated_session(
            client,
            order_id=args.order_id,
            general_call_id=args.general_call_id,
            external_number=args.external_number,
            utterances=utterances,
            session_id=args.session_id,
            save_audio_dir=save_audio_dir,
            customer_name=args.customer_name,
            campaign_id=args.campaign_id,
            synthesize_audio=args.synthesize_audio,
        )

    print(json.dumps(
        {
            "order_id": artifacts.bootstrap_payload["order_id"],
            "general_call_id": artifacts.bootstrap_payload.get("general_call_id"),
            "turns": artifacts.turns,
            "audio_files": artifacts.audio_files,
            "event_records": artifacts.event_records,
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
