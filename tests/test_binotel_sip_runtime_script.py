import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from scripts.binotel_sip_runtime import (
    BinotelSipRuntimeClient,
    load_utterances,
    run_simulated_session,
)


class _Args:
    def __init__(self, utterance: list[str], utterances_file: str | None) -> None:
        self.utterance = utterance
        self.utterances_file = utterances_file


class BinotelSipRuntimeScriptTests(unittest.TestCase):
    def test_load_utterances_merges_cli_and_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "utterances.txt"
            file_path.write_text("перша репліка\n\nдруга репліка\n", encoding="utf-8")

            utterances = load_utterances(_Args(["старт"], str(file_path)))

            self.assertEqual(utterances, ["старт", "перша репліка", "друга репліка"])

    def test_run_simulated_session_returns_turns_and_events(self):
        with TestClient(app) as api_client:
            client = BinotelSipRuntimeClient(api_client)

            artifacts = run_simulated_session(
                client,
                order_id="order-smoke-001",
                general_call_id="gc-script-001",
                external_number="+380931660713",
                utterances=["Так, актуально", "Нова пошта, Київ, відділення 15"],
                session_id="session-script-001",
                synthesize_audio=False,
            )

            self.assertEqual(artifacts.bootstrap_payload["order_id"], "order-smoke-001")
            self.assertEqual(len(artifacts.turns), 3)
            self.assertEqual(artifacts.turns[0]["suggested_action"], "opening")
            self.assertEqual(artifacts.turns[1]["user_message"], "Так, актуально")
            self.assertEqual(len(artifacts.event_records), 4)
            self.assertEqual(artifacts.event_records[0]["event_type"], "session-started")
            self.assertEqual(artifacts.event_records[-1]["event_type"], "session-finished")

    def test_run_simulated_session_uses_stage_specific_speech_profile_for_each_turn(self):
        class FakeClient:
            def __init__(self) -> None:
                self.synth_profiles: list[str | None] = []

            def bootstrap_session(self, **kwargs):
                return {
                    "provider": "binotel-sip-bridge",
                    "session_id": "session-fake-001",
                    "order_id": "order-fake-001",
                    "general_call_id": "gc-fake-001",
                    "language": "uk",
                    "conversation_start": {"reply": "Доброго дня"},
                    "speech_config": {
                        "tts_default_voice_id": "voice-123",
                        "tts_voice_profile": "stable",
                    },
                }

            def report_event(self, **kwargs):
                return {"event_type": kwargs["event_type"], "session_id": kwargs["session_id"]}

            def continue_conversation(self, **kwargs):
                turn_map = {
                    "Так, актуально": {
                        "reply": "Добре, тоді підкажіть по доставці: Нова пошта чи Укрпошта?",
                        "language": "uk",
                        "suggested_action": "confirm_order",
                        "speech_config": {
                            "tts_default_voice_id": "voice-123",
                            "tts_voice_profile": "delivery-clear",
                        },
                    },
                    "Так, все вірно": {
                        "reply": "Чудово, доставку вже зафіксувала. Ще є покращена версія AirStyle Pro. Хочете, додам?",
                        "language": "uk",
                        "suggested_action": "confirm_delivery:nova_poshta",
                        "speech_config": {
                            "tts_default_voice_id": "voice-123",
                            "tts_voice_profile": "sales-soft",
                        },
                    },
                }
                return turn_map[kwargs["user_message"]]

            def synthesize_reply(self, **kwargs):
                self.synth_profiles.append(kwargs.get("voice_profile"))
                return b"mp3"

        with tempfile.TemporaryDirectory() as tmp_dir:
            client = FakeClient()

            artifacts = run_simulated_session(
                client,
                order_id="order-fake-001",
                general_call_id="gc-fake-001",
                external_number="+380931660713",
                utterances=["Так, актуально", "Так, все вірно"],
                session_id="session-fake-001",
                synthesize_audio=True,
                save_audio_dir=Path(tmp_dir),
            )

            self.assertEqual(len(artifacts.audio_files), 3)
            self.assertEqual(client.synth_profiles, ["stable", "delivery-clear", "sales-soft"])


if __name__ == "__main__":
    unittest.main()
