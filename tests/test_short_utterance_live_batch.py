import unittest

from app.config import Settings
from app.services.deepgram_service import DeepgramService
from scripts.run_short_utterance_live_batch import classify_stage_semantic_validity


class ShortUtteranceLiveBatchSemanticTests(unittest.TestCase):
    def setUp(self):
        self.service = DeepgramService(Settings(deepgram_api_key="offline-test"))

    def test_order_confirmation_marks_explicit_yes_semantically_valid(self):
        result = classify_stage_semantic_validity(
            self.service,
            transcript="Так, актуально.",
            stage_hint="order_confirmation",
        )

        self.assertTrue(result["semantic_valid_for_stage"])
        self.assertEqual(result["semantic_label"], "stage_valid_confirmation")

    def test_order_confirmation_marks_greeting_ack_as_ack_only(self):
        result = classify_stage_semantic_validity(
            self.service,
            transcript="Так, я вас слухаю.",
            stage_hint="order_confirmation",
        )

        self.assertFalse(result["semantic_valid_for_stage"])
        self.assertEqual(result["semantic_label"], "ack_only")

    def test_order_confirmation_marks_suspicious_ack_as_doubtful(self):
        result = classify_stage_semantic_validity(
            self.service,
            transcript="Как я вас слушаю?",
            stage_hint="order_confirmation",
        )

        self.assertFalse(result["semantic_valid_for_stage"])
        self.assertTrue(result["doubtful_accepted"])
        self.assertEqual(result["semantic_label"], "doubtful_accepted")


if __name__ == "__main__":
    unittest.main()
