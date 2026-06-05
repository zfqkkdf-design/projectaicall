import json
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import scripts.binotel_baresip_audio_worker as audio_worker_module
from scripts.binotel_baresip_audio_worker import process_audio_dump


class _FakeHttpClient:
    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeBackendAudioWorkerClientOrderConfirmTail:
    def __init__(self, api_client) -> None:
        self.api_client = api_client
        self.session_reply_calls: list[str] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Можу говорити. Замовленняк актуальне.", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        self.session_reply_calls.append(user_message)
        raise AssertionError("session_reply must not be called for order-confirm carry-over tails")

    def synthesize(self, *, text: str, language: str, voice_id: str | None, voice_profile: str | None = None):
        raise AssertionError("synthesize must not be called for order-confirm carry-over tails")


class SecondTurnTailSafetyTests(unittest.TestCase):
    def _write_test_wav(self, path: Path, *, duration_frames: int = 16000) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(8000)
            wav_file.writeframes(b"\x00\x00" * duration_frames)

    def test_order_confirm_tail_is_ignored_before_session_reply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_id = "sip-gc-tail-safety-001"
            session_dir = Path(tmp_dir) / session_id
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_path)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": session_id,
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            project_root = Path(tmp_dir) / "project-root"
            session_store = project_root / "data" / "binotel_sip_bridge_sessions"
            session_store.mkdir(parents=True, exist_ok=True)
            (session_store / f"{session_id}.json").write_text(
                json.dumps(
                    {
                        "conversation_state": {
                            "stage": "delivery",
                            "order_confirmed": True,
                            "delivery_confirmed": False,
                            "delivery_method": None,
                            "delivery_city": None,
                            "delivery_branch": None,
                            "delivery_address": None,
                            "transcript": [
                                "assistant: test",
                                "user: Так.",
                                "assistant: Домовились. Ще буквально коротко по доставці: Нова пошта чи Укрпошта?",
                            ],
                        }
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch.object(audio_worker_module, "PROJECT_ROOT", project_root), patch(
                "scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient
            ), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientOrderConfirmTail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            turns_path = session_dir / "worker-turns.jsonl"
            self.assertTrue(turns_path.exists())
            rows = [json.loads(line) for line in turns_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(row.get("stage") == "order_confirm_carry_over_tail" and row.get("skipped") is True for row in rows))


if __name__ == "__main__":
    unittest.main()

