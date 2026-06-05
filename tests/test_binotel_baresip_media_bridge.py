import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_baresip_media_bridge import convert_mp3_to_wav, prepare_media_bridge_session


class _FakeHttpClient:
    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeBackendBridgeClient:
    last_bootstrap_kwargs = None

    def __init__(self, api_client) -> None:
        self.api_client = api_client

    def get_runtime_config(self):
        return {
            "line_number": "1000",
            "internal_number": "1000",
            "sip_host": "45.91.130.59",
            "sip_domain": "sip9.binotel.com",
            "sip_port": 5060,
            "sip_username": "6jupwche",
            "password_configured": True,
            "transport": "UDP",
            "codec": "G711A",
            "rtp_port_range": "10000-20000",
        }

    def bootstrap_session(self, **kwargs):
        type(self).last_bootstrap_kwargs = dict(kwargs)
        return {
            "session_id": kwargs.get("session_id") or "sip-gc-media-001",
            "order_id": kwargs.get("order_id") or "order-smoke-001",
            "general_call_id": kwargs.get("general_call_id"),
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
            "conversation_start": {"reply": "Добрий день, це AI бот магазину."},
        }

    def synthesize(self, *, text, language, voice_id, voice_profile=None):
        return b"fake-mp3-bytes"


class BinotelBaresipMediaBridgeTests(unittest.TestCase):
    def test_convert_mp3_to_wav_raises_on_ffmpeg_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            mp3_path = Path(tmp_dir) / "input.mp3"
            wav_path = Path(tmp_dir) / "output.wav"
            mp3_path.write_bytes(b"not-real")

            with patch("scripts.binotel_baresip_media_bridge.subprocess.run") as mock_run:
                mock_run.return_value.returncode = 1
                mock_run.return_value.stderr = "boom"

                with self.assertRaises(RuntimeError):
                    convert_mp3_to_wav(mp3_path, wav_path)

    def test_prepare_media_bridge_session_writes_bridge_bundle(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_root = Path(tmp_dir) / "sessions"

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                with wave.open(str(wav_path), "wb") as wav_file:
                    wav_file.setnchannels(channels)
                    wav_file.setsampwidth(2)
                    wav_file.setframerate(sample_rate)
                    wav_file.writeframes(b"\x00\x00" * sample_rate)

            with patch("scripts.binotel_baresip_media_bridge.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_media_bridge.BackendBridgeClient", _FakeBackendBridgeClient
            ), patch("scripts.binotel_baresip_media_bridge.convert_mp3_to_wav", _fake_convert):
                artifacts = prepare_media_bridge_session(
                    base_url="http://127.0.0.1:8013",
                    session_root=session_root,
                    order_id="order-smoke-001",
                    general_call_id="gc-media-001",
                    external_number="+380931660713",
                    session_id=None,
                    customer_name=None,
                    campaign_id=None,
                    audio_player="aubridge,binotel-loop",
                    ctrl_tcp_listen="127.0.0.1:4444",
                    sip_password="test-sip-password",
                )

            self.assertTrue(artifacts.assistant_mp3_path.exists())
            self.assertTrue(artifacts.assistant_wav_path.exists())
            self.assertTrue(artifacts.latest_assistant_wav_path.exists())
            self.assertTrue(artifacts.hold_audio_source_path.exists())
            self.assertTrue(artifacts.tx_audio_source_path.exists())
            self.assertTrue((artifacts.profile_dir / "config").exists())
            self.assertTrue((artifacts.profile_dir / "accounts").exists())
            self.assertTrue(artifacts.metadata_path.exists())
            metadata = json.loads(artifacts.metadata_path.read_text(encoding="utf-8"))
            self.assertGreater(metadata["assistant_opening_duration_seconds"], 0)
            self.assertEqual(metadata["assistant_opening_guard_seconds"], 0.8)
            self.assertTrue(metadata["await_call_established_for_audio"])
            self.assertIsNone(metadata["call_established_ts"])
            self.assertIsNone(metadata["accept_audio_after_ts"])
            bootstrap_metadata = _FakeBackendBridgeClient.last_bootstrap_kwargs["metadata"]
            self.assertEqual(bootstrap_metadata["source"], "baresip-media-bridge")
            self.assertEqual(bootstrap_metadata["runtime_channel"], "sip_live")
            self.assertEqual(bootstrap_metadata["fast_voice_policy"], "true")

            config_text = (artifacts.profile_dir / "config").read_text(encoding="utf-8")
            self.assertIn(f"audio_source\t\taufile,{artifacts.hold_audio_source_path}", config_text)
            self.assertIn("module\t\t\taufile.so", config_text)
            self.assertIn("module\t\t\taubridge.so", config_text)
            self.assertIn("module\t\t\tsndfile.so", config_text)
            self.assertIn("snd_path\t\t", config_text)


if __name__ == "__main__":
    unittest.main()
