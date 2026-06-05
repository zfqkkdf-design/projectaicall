import unittest
from pathlib import Path

from scripts.binotel_baresip_media_bridge import (
    _build_bootstrap_metadata,
    _build_session_bootstrap_payload,
    _normalize_runtime_profile,
)


class RuntimeProfilesTests(unittest.TestCase):
    def test_default_profile_metadata_is_explicit_and_safe(self) -> None:
        profile = _normalize_runtime_profile(None)
        self.assertEqual(profile, "default")
        metadata = _build_bootstrap_metadata(profile)
        self.assertEqual(metadata["runtime_profile"], "default")
        self.assertEqual(metadata["runtime_channel"], "sip_live")
        self.assertEqual(metadata["fast_voice_policy"], "true")
        self.assertEqual(metadata["bounded_llm_fallback_enabled"], "false")
        self.assertNotIn("spoken_script_id", metadata)

    def test_s2_profile_enables_bounded_fallback_and_disables_fast_voice(self) -> None:
        profile = _normalize_runtime_profile("s2")
        metadata = _build_bootstrap_metadata(profile)
        self.assertEqual(metadata["runtime_profile"], "s2")
        self.assertEqual(metadata["fast_voice_policy"], "false")
        self.assertEqual(metadata["bounded_llm_fallback_enabled"], "true")
        self.assertNotIn("spoken_script_id", metadata)

    def test_s3_profile_sets_spoken_script_id(self) -> None:
        profile = _normalize_runtime_profile("s3")
        metadata = _build_bootstrap_metadata(profile)
        self.assertEqual(metadata["runtime_profile"], "s3")
        self.assertEqual(metadata["fast_voice_policy"], "false")
        self.assertEqual(metadata["bounded_llm_fallback_enabled"], "true")
        self.assertEqual(metadata["spoken_script_id"], "S3-UA-RESILIENCE-FALLBACK-BIG-001")

    def test_unknown_profile_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _normalize_runtime_profile("prod-dangerous")

    def test_session_bootstrap_payload_contains_request_and_metadata(self) -> None:
        payload = _build_session_bootstrap_payload(
            runtime_profile="s2",
            base_url="http://127.0.0.1:8002",
            order_id="order-1",
            general_call_id="gc-1",
            external_number="0660000000",
            session_id=None,
            customer_name=None,
            campaign_id=None,
            bootstrap_metadata={"runtime_profile": "s2"},
            runtime_config={"server_ip": "127.0.0.1"},
            bootstrap={"session_id": "sip-1"},
            assistant_opening_mp3=Path("/tmp/a.mp3"),
            assistant_opening_wav=Path("/tmp/a.wav"),
            assistant_opening_duration_seconds=1.2,
            assistant_opening_guard_seconds=0.8,
            playback_spool_dir=Path("/tmp/spool"),
            latest_assistant_wav=Path("/tmp/latest.wav"),
            hold_audio_source_path=Path("/tmp/hold.wav"),
            tx_audio_source_path=Path("/tmp/tx.wav"),
            baresip_profile_dir=Path("/tmp/profile"),
            baresip_dumps_dir=Path("/tmp/dumps"),
        )
        self.assertEqual(payload["runtime_profile"], "s2")
        self.assertIn("bootstrap_request", payload)
        self.assertIn("bootstrap_metadata", payload)
        self.assertIn("bootstrap", payload)


if __name__ == "__main__":
    unittest.main()
