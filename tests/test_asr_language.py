import io
import unittest
import wave
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.config import Settings
from app.services.deepgram_service import DeepgramService
from app.text_normalizer import validate_transcript_text


class DeepgramLanguageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = DeepgramService(Settings(deepgram_api_key="test-key", _env_file=None))

    def _make_wav_bytes(self, duration_seconds: float, sample_rate: int = 8000) -> bytes:
        frames = max(1, int(duration_seconds * sample_rate))
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav_writer:
            wav_writer.setnchannels(1)
            wav_writer.setsampwidth(2)
            wav_writer.setframerate(sample_rate)
            wav_writer.writeframes(b"\x00\x00" * frames)
        return buffer.getvalue()

    def test_default_transcription_uses_auto_detection(self):
        params = self.service._build_transcription_params("uk")

        self.assertEqual(params["detect_language"], "false")
        self.assertEqual(params["language"], "uk")

    def test_explicit_russian_transcription_stays_russian(self):
        params = self.service._build_transcription_params("ru")

        self.assertEqual(params["detect_language"], "false")
        self.assertEqual(params["language"], "ru")

    def test_transcription_attempts_try_both_ukrainian_and_russian(self):
        attempts = self.service._build_transcription_attempts("uk")

        self.assertEqual(attempts[0]["language"], "uk")
        self.assertEqual(attempts[1]["language"], "ru")

    def test_detected_language_falls_back_to_requested_attempt_language(self):
        detected_language = self.service._resolve_detected_language(None, {"language": "ru"})

        self.assertEqual(detected_language, "ru")

    def test_delivery_capture_fast_accept_normalizes_soft_method_surface(self):
        self.assertEqual(
            self.service._maybe_fast_accept_short_stage_candidate(
                transcript="Мабуть, Новою поштою.",
                requested_language="uk",
                attempt_language="uk",
                stage_hint="delivery_capture",
                confidence=0.42,
            ),
            "Нова пошта.",
        )

    def test_short_phone_reply_is_not_rejected_on_low_confidence(self):
        should_reject = self.service._should_reject_low_confidence(
            transcript="Так, слухаю.",
            confidence=0.18,
            requested_language="uk",
            detected_language="uk",
        )

        self.assertFalse(should_reject)

    def test_latin_gibberish_scores_worse_than_cyrillic_reply(self):
        latin_score = self.service._score_transcription_attempt(
            transcript="Datenrutschen.",
            detected_language="de",
            confidence=0.42,
            requested_language="uk",
        )
        cyrillic_score = self.service._score_transcription_attempt(
            transcript="Так, актуально.",
            detected_language="uk",
            confidence=0.31,
            requested_language="uk",
        )

        self.assertGreater(cyrillic_score, latin_score)

    def test_long_confirmation_starting_with_tak_is_not_noise_or_backchannel(self):
        self.assertIsNone(
            validate_transcript_text(
                "Так, усе правильно, можете оформляти.",
                language="uk",
            )
        )

    def test_distorted_short_phone_reply_is_still_detected(self):
        self.assertTrue(self.service._looks_like_short_phone_reply("как актуально"))
        self.assertTrue(self.service._looks_like_short_phone_reply("как я вас слушаю"))

    def test_low_confidence_greeting_ack_is_accepted_on_early_stage(self):
        should_reject = self.service._should_reject_low_confidence(
            transcript="Алло, я вас слухаю.",
            confidence=0.12,
            requested_language="uk",
            detected_language="uk",
            stage_hint="order_confirmation",
        )

        self.assertFalse(should_reject)

    def test_early_stage_reevaluation_prefers_short_presence_check(self):
        attempts = [
            {
                "transcript": "ви тут",
                "detected_language": "uk",
                "confidence": 0.18,
                "score": self.service._score_transcription_attempt(
                    transcript="ви тут",
                    detected_language="uk",
                    confidence=0.18,
                    requested_language="uk",
                    stage_hint="order_confirmation",
                ),
            },
            {
                "transcript": "Datenrutschen",
                "detected_language": "de",
                "confidence": 0.31,
                "score": self.service._score_transcription_attempt(
                    transcript="Datenrutschen",
                    detected_language="de",
                    confidence=0.31,
                    requested_language="uk",
                    stage_hint="order_confirmation",
                ),
            },
        ]

        ranked = self.service._reevaluate_top_candidates(attempts, "order_confirmation")

        self.assertEqual(ranked[0]["transcript"], "ви тут")

    def test_order_confirmation_rescue_normalizes_only_distorted_yes_tails(self):
        self.assertEqual(
            self.service._normalize_order_confirmation_rescue_transcript("Так, я вас слухав.", language="uk"),
            "Так.",
        )
        self.assertEqual(
            self.service._normalize_order_confirmation_rescue_transcript("Так, я вас куплю.", language="uk"),
            "Так.",
        )
        self.assertIsNone(
            self.service._normalize_order_confirmation_rescue_transcript("Так, я вас слухаю.", language="uk")
        )

    def test_order_confirmation_head_transcript_normalizes_short_yes_fragments(self):
        self.assertEqual(
            self.service._normalize_order_confirmation_head_transcript("Так,", language="uk"),
            "Так.",
        )
        self.assertEqual(
            self.service._normalize_order_confirmation_head_transcript("Так, я", language="uk"),
            "Так.",
        )
        self.assertIsNone(
            self.service._normalize_order_confirmation_head_transcript("Здравствуйте, я вас слушаю.", language="ru")
        )

    def test_order_confirmation_head_transcript_normalizes_short_actuality_fragments(self):
        self.assertEqual(
            self.service._normalize_order_confirmation_head_transcript("Актуально", language="uk"),
            "Так, актуально.",
        )
        self.assertEqual(
            self.service._normalize_order_confirmation_head_transcript("Так, актуально", language="uk"),
            "Так, актуально.",
        )

    def test_order_confirmation_head_transcript_keeps_full_live_confirmation_phrase(self):
        self.assertEqual(
            self.service._normalize_order_confirmation_head_transcript(
                "Так, можу говорити, замовлення актуальне",
                language="uk",
            ),
            "Так, можу говорити, замовлення актуальне.",
        )
        self.assertEqual(
            self.service._normalize_order_confirmation_head_transcript(
                "Так, можу говорити, замовлення актуальне. Так, слухаю вас",
                language="uk",
            ),
            "Так, можу говорити, замовлення актуальне. Так, слухаю вас.",
        )

    def test_order_confirmation_ambiguity_uses_head_yes_for_ack_surface(self):
        self.assertEqual(
            self.service.resolve_order_confirmation_ambiguity(
                primary_transcript="Так, я вас слухаю.",
                head_transcripts=["Так, я", "Как я вас"],
                language="uk",
            ),
            "Так.",
        )
        self.assertIsNone(
            self.service.resolve_order_confirmation_ambiguity(
                primary_transcript="Здравствуйте, я вас слушаю.",
                head_transcripts=["Здравствуйте"],
                language="ru",
            )
        )

    def test_short_confirmation_is_resolved_from_head_transcripts_only(self):
        self.assertEqual(
            self.service.resolve_short_confirmation_from_head_transcripts(
                head_transcripts=["Так,", "Здравствуйте"],
                language="uk",
            ),
            "Так.",
        )
        self.assertIsNone(
            self.service.resolve_short_confirmation_from_head_transcripts(
                head_transcripts=["Ага", "Слухаю"],
                language="uk",
            )
        )

    def test_extract_wav_tail_keeps_whole_short_clip_for_fast_path(self):
        audio_bytes = self._make_wav_bytes(0.68)

        tail_audio = self.service._extract_wav_tail(audio_bytes, 1.2)

        self.assertEqual(tail_audio, audio_bytes)

    def test_postomat_merge_recovers_digit_by_digit_after_bad_keyword_attempt(self):
        attempts = [
            {
                "params": {"language": "uk"},
                "transcript": "Поштомат",
                "detected_language": "uk",
                "confidence": 0.41,
                "score": 0.0,
            },
            {
                "params": {"language": "uk"},
                "transcript": "6 4 2 6 8",
                "detected_language": "uk",
                "confidence": 0.55,
                "score": 0.0,
            },
        ]

        merged = self.service._maybe_merge_delivery_postomat_number_attempt(attempts, "uk", "delivery_capture")

        self.assertIsNotNone(merged)
        self.assertEqual(merged["transcript"], "Поштомат 64268")


class DeepgramRescueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.service = DeepgramService(Settings(deepgram_api_key="test-key", _env_file=None))

    def _make_wav_bytes(self, duration_seconds: float, sample_rate: int = 8000) -> bytes:
        frames = max(1, int(duration_seconds * sample_rate))
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav_writer:
            wav_writer.setnchannels(1)
            wav_writer.setsampwidth(2)
            wav_writer.setframerate(sample_rate)
            wav_writer.writeframes(b"\x00\x00" * frames)
        return buffer.getvalue()

    async def test_transcribe_fast_accepts_first_explicit_order_confirmation_yes(self):
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "Так.", "detected_language": "uk", "confidence": 0.91}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once):
            transcript, detected_language = await self.service.transcribe(
                audio_bytes=b"0" * 4096,
                mime_type="audio/wav",
                language="uk",
                stage_hint="order_confirmation",
            )

        self.assertEqual(transcript, "Так.")
        self.assertEqual(detected_language, "uk")
        self.assertEqual(transcribe_once.await_count, 1)


    async def test_transcribe_prefers_rescued_confirmation_tail_over_ack_surface(self):
        side_effect = [
            [{"transcript": "", "detected_language": "uk", "confidence": 0.0}],
            [{"transcript": "Так, я вас слушаю.", "detected_language": "ru", "confidence": 0.99}],
            [{"transcript": "", "detected_language": "uk", "confidence": 0.0}],
            [{"transcript": "", "detected_language": "ru", "confidence": 0.0}],
            [{"transcript": "", "detected_language": "uk", "confidence": 0.0}],
            [{"transcript": "Так, я вас куплю.", "detected_language": "ru", "confidence": 0.98}],
        ]
        with patch.object(self.service, "_transcribe_once", new=AsyncMock(side_effect=side_effect)), patch.object(
            self.service,
            "_extract_wav_tail",
            side_effect=[b"tail-1", b"tail-2"],
        ), patch.object(
            self.service,
            "_maybe_fast_stage_tail_transcript",
            new=AsyncMock(return_value=None),
        ):
            transcript, detected_language = await self.service.transcribe(
                audio_bytes=b"0" * 4096,
                mime_type="audio/wav",
                language="uk",
                stage_hint="order_confirmation",
            )

        self.assertEqual(transcript, "Так.")
        self.assertEqual(detected_language, "ru")

    async def test_transcribe_soft_retries_greeting_like_order_confirmation(self):
        audio_bytes = self._make_wav_bytes(1.6)
        with patch.object(
            self.service,
            "_select_best_transcript",
            new=AsyncMock(return_value=("Добрий день.", "uk", 0.92, "order_confirmation")),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await self.service.transcribe(
                    audio_bytes=audio_bytes,
                    mime_type="audio/wav",
                    language="uk",
                    stage_hint="order_confirmation",
                )

        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("Speech was not recognized", str(ctx.exception.detail))

    async def test_transcribe_fast_accepts_short_delivery_method_from_tail(self):
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "Нова пошта.", "detected_language": "uk", "confidence": 0.94}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once), patch.object(
            self.service,
            "_extract_wav_tail",
            return_value=b"tail-delivery",
        ):
            transcript, detected_language = await self.service.transcribe(
                audio_bytes=b"0" * 4096,
                mime_type="audio/wav",
                language="uk",
                stage_hint="delivery",
            )

        self.assertEqual(transcript, "Нова пошта.")
        self.assertEqual(detected_language, "uk")
        self.assertEqual(transcribe_once.await_count, 1)

    async def test_transcribe_fast_accepts_delivery_review_yes_from_tail(self):
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "Так, все вірно.", "detected_language": "uk", "confidence": 0.92}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once), patch.object(
            self.service,
            "_extract_wav_tail",
            return_value=b"tail-review",
        ):
            transcript, detected_language = await self.service.transcribe(
                audio_bytes=b"0" * 4096,
                mime_type="audio/wav",
                language="uk",
                stage_hint="delivery_review",
            )

        self.assertEqual(transcript, "Так, все вірно.")
        self.assertEqual(detected_language, "uk")
        self.assertEqual(transcribe_once.await_count, 1)

    async def test_transcribe_rescues_delivery_city_with_nova3_keyterms(self):
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "Вдома.", "detected_language": "uk", "confidence": 0.49}],
                [{"transcript": "Вы дома?", "detected_language": "ru", "confidence": 0.86}],
                [{"transcript": "Житомир.", "detected_language": "uk", "confidence": 0.94}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once), patch.object(
            self.service,
            "_maybe_fast_stage_tail_transcript",
            new=AsyncMock(return_value=None),
        ):
            transcript, detected_language = await self.service.transcribe(
                audio_bytes=b"0" * 4096,
                mime_type="audio/wav",
                language="uk",
                stage_hint="delivery_capture",
            )

        self.assertEqual(transcript, "Житомир.")
        self.assertEqual(detected_language, "uk")
        self.assertEqual(transcribe_once.await_count, 3)
        self.assertIn(
            ("keyterm", "Житомир"),
            transcribe_once.await_args_list[-1].kwargs["extra_query_params"],
        )


class DeepgramPostomatMultiAttemptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.service = DeepgramService(Settings(deepgram_api_key="test-key", _env_file=None))

    async def test_postomat_number_is_merged_from_multiple_attempts(self) -> None:
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "поштомарт 64", "detected_language": "uk", "confidence": 0.62}],
                [{"transcript": "268", "detected_language": "uk", "confidence": 0.62}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once):
            transcript, _ = await self.service.transcribe_best_effort(
                audio_bytes=b"0" * 4096,
                mime_type="audio/webm",
                language="uk",
                stage_hint="delivery",
            )

        self.assertEqual(transcript, "Поштомат 64268")

    async def test_postomat_number_merge_supports_overlap_fragments(self) -> None:
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "поштомат 642", "detected_language": "uk", "confidence": 0.62}],
                [{"transcript": "268", "detected_language": "uk", "confidence": 0.62}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once):
            transcript, _ = await self.service.transcribe_best_effort(
                audio_bytes=b"0" * 4096,
                mime_type="audio/webm",
                language="uk",
                stage_hint="delivery",
            )

        self.assertEqual(transcript, "Поштомат 64268")


class DeepgramCitySurfaceNormalizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.service = DeepgramService(Settings(deepgram_api_key="test-key", _env_file=None))

    async def test_kryvyi_rih_is_normalized_from_revyi_rih(self) -> None:
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "ревий ріг", "detected_language": "uk", "confidence": 0.78}],
                [{"transcript": "", "detected_language": "ru", "confidence": 0.0}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once):
            transcript, _ = await self.service.transcribe_best_effort(
                audio_bytes=b"0" * 4096,
                mime_type="audio/webm",
                language="uk",
                stage_hint="delivery_capture",
            )
        self.assertEqual(transcript, "Кривий Ріг")

    async def test_kryvyi_rih_is_normalized_from_kryvyi_ryk(self) -> None:
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "кривий рик", "detected_language": "uk", "confidence": 0.72}],
                [{"transcript": "", "detected_language": "ru", "confidence": 0.0}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once):
            transcript, _ = await self.service.transcribe_best_effort(
                audio_bytes=b"0" * 4096,
                mime_type="audio/webm",
                language="uk",
                stage_hint="delivery",
            )
        self.assertEqual(transcript, "Кривий Ріг")

    async def test_kryvyi_rih_is_normalized_from_kryvyi_rykh(self) -> None:
        transcribe_once = AsyncMock(
            side_effect=[
                [{"transcript": "кривий рих", "detected_language": "uk", "confidence": 0.74}],
                [{"transcript": "", "detected_language": "ru", "confidence": 0.0}],
            ]
        )
        with patch.object(self.service, "_transcribe_once", new=transcribe_once):
            transcript, _ = await self.service.transcribe_best_effort(
                audio_bytes=b"0" * 4096,
                mime_type="audio/webm",
                language="uk",
                stage_hint="delivery",
            )
        self.assertEqual(transcript, "Кривий Ріг")


if __name__ == "__main__":
    unittest.main()
