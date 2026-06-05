import unittest

from scripts.binotel_baresip_media_bridge import _build_bootstrap_metadata, prepare_media_bridge_session


class TestLiveRunConfigS2Profile(unittest.TestCase):
    def test_runtime_profile_signature_exists(self) -> None:
        self.assertIn("runtime_profile", prepare_media_bridge_session.__kwdefaults__ or {})

    def test_default_profile_does_not_enable_bounded_fallback(self) -> None:
        metadata = _build_bootstrap_metadata("default")
        self.assertEqual(metadata.get("bounded_llm_fallback_enabled"), "false")
        self.assertEqual(metadata.get("fast_voice_policy"), "true")

    def test_s2_profile_enables_bounded_fallback_and_disables_fast_voice(self) -> None:
        metadata = _build_bootstrap_metadata("s2")
        self.assertEqual(metadata.get("bounded_llm_fallback_enabled"), "true")
        self.assertEqual(metadata.get("fast_voice_policy"), "false")

    def test_s3_profile_enables_bounded_fallback_and_sets_spoken_script(self) -> None:
        metadata = _build_bootstrap_metadata("s3")
        self.assertEqual(metadata.get("bounded_llm_fallback_enabled"), "true")
        self.assertEqual(metadata.get("fast_voice_policy"), "false")
        self.assertEqual(metadata.get("spoken_script_id"), "S3-UA-RESILIENCE-FALLBACK-BIG-001")


if __name__ == "__main__":
    unittest.main()
