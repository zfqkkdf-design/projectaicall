import unittest

from fastapi import HTTPException

from app.config import Settings
from app.sales_style import pick_phrase
from app.services.elevenlabs_service import ElevenLabsService


class VoiceNaturalnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ElevenLabsService(
            Settings(
                elevenlabs_api_key="test-key",
                elevenlabs_default_voice_profile="natural",
                elevenlabs_stability=0.4,
                elevenlabs_similarity_boost=0.85,
                elevenlabs_style=0.15,
                elevenlabs_use_speaker_boost=True,
            )
        )

    def test_elevenlabs_profiles_have_distinct_voice_settings(self):
        stable = self.service.get_voice_settings("stable")
        natural = self.service.get_voice_settings("natural")
        delivery_clear = self.service.get_voice_settings("delivery-clear")
        sales_soft = self.service.get_voice_settings("sales-soft")
        closing_warm = self.service.get_voice_settings("closing-warm")

        self.assertEqual(natural["stability"], 0.4)
        self.assertGreater(stable["stability"], natural["stability"])
        self.assertLessEqual(stable["style"], natural["style"])
        self.assertGreater(delivery_clear["stability"], natural["stability"])
        self.assertLessEqual(delivery_clear["style"], natural["style"])
        self.assertLessEqual(sales_soft["stability"], closing_warm["stability"])
        self.assertGreater(sales_soft["style"], natural["style"])
        self.assertGreaterEqual(closing_warm["similarity_boost"], natural["similarity_boost"])
        self.assertEqual(stable["use_speaker_boost"], natural["use_speaker_boost"])
        self.assertEqual(delivery_clear["use_speaker_boost"], natural["use_speaker_boost"])
        self.assertEqual(sales_soft["use_speaker_boost"], natural["use_speaker_boost"])
        self.assertEqual(closing_warm["use_speaker_boost"], natural["use_speaker_boost"])

    def test_unknown_voice_profile_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            self.service.get_voice_settings("cinematic")

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn(
            "stable, natural, delivery-clear, sales-soft, closing-warm",
            str(ctx.exception.detail),
        )

    def test_phrase_bank_is_deterministic_but_not_single_variant(self):
        same_seed_first = pick_phrase("uk", "delivery_reminder", "seed-1", city_suffix="")
        same_seed_second = pick_phrase("uk", "delivery_reminder", "seed-1", city_suffix="")
        variants = {
            pick_phrase("uk", "delivery_reminder", f"seed-{index}", city_suffix="")
            for index in range(12)
        }

        self.assertEqual(same_seed_first, same_seed_second)
        self.assertGreaterEqual(len(variants), 2)


if __name__ == "__main__":
    unittest.main()
