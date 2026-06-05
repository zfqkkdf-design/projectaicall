import unittest

from app.text_normalizer import normalize_transcript_text, parse_spoken_digit_sequence, validate_transcript_text


class TextNormalizerTests(unittest.TestCase):
    def test_rejects_latin_noise_for_cyrillic_channel(self) -> None:
        self.assertEqual(
            validate_transcript_text("Paqui lo sufro.", "uk"),
            "Transcript language does not match the expected phone channel.",
        )

    def test_accepts_meaningful_cyrillic_transcript(self) -> None:
        self.assertIsNone(validate_transcript_text("Сколько стоит фен?", "ru"))

    def test_accepts_short_yes_for_order_confirmation_stage(self) -> None:
        self.assertIsNone(validate_transcript_text("Так.", "uk", stage_hint="order_confirmation"))
        self.assertIsNone(validate_transcript_text("Да.", "ru", stage_hint="order_confirmation"))
        self.assertIsNone(validate_transcript_text("Так.", "uk", stage_hint="delivery_confirmation"))
        self.assertIsNone(validate_transcript_text("Так.", "uk", stage_hint="upsell"))

    def test_short_backchannel_requires_stage_hint(self) -> None:
        self.assertEqual(
            validate_transcript_text("Так.", "uk"),
            "Transcript looks like noise or backchannel speech.",
        )
        self.assertEqual(
            validate_transcript_text("Ага.", "ru"),
            "Transcript looks like noise or backchannel speech.",
        )
        self.assertEqual(
            validate_transcript_text("Ага.", "ru", stage_hint="order_confirmation"),
            "Transcript looks like noise or backchannel speech.",
        )

    def test_normalizes_latin_delivery_transliteration(self) -> None:
        normalized = normalize_transcript_text("Nava postma.", "uk")
        self.assertEqual(normalized, "Нова пошта.")
        self.assertIsNone(validate_transcript_text(normalized, "uk"))

    def test_normalizes_distorted_nova_poshta_fillers(self) -> None:
        self.assertEqual(normalize_transcript_text("Ну а пошта.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Ну я пошта.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Нууу, поштооо.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Нова пошка.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Два пошка.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Ну, пошту.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Нова посту.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Мова пошта.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Ново пошло.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Новопоста.", "uk"), "Нова пошта.")
        self.assertEqual(normalize_transcript_text("Ну а пошука.", "uk"), "Нова пошта.")

    def test_normalizes_distorted_short_order_confirmation(self) -> None:
        self.assertEqual(normalize_transcript_text("Как актуально?", "uk"), "Так, актуально.")
        self.assertEqual(normalize_transcript_text("Так, атонно.", "uk"), "Так, актуально.")

    def test_normalizes_distorted_short_presence_replies(self) -> None:
        self.assertEqual(normalize_transcript_text("Как я вас слушаю?", "uk"), "Так, я вас слухаю.")
        self.assertEqual(normalize_transcript_text("А губи тут?", "ru"), "Вы тут?")
        self.assertEqual(normalize_transcript_text("Я вам скажу так, звучно.", "uk"), "Так, зручно.")
        self.assertEqual(normalize_transcript_text("Так, я вам плохо.", "ru"), "Я вас плохо слышу.")

    def test_rejects_sentence_like_noise_for_delivery_capture(self) -> None:
        self.assertEqual(
            validate_transcript_text("Мистер, вы сделали распродажу.", "uk", stage_hint="delivery_capture"),
            "Transcript does not contain enough delivery details.",
        )

    def test_accepts_city_like_reply_for_delivery_capture(self) -> None:
        self.assertIsNone(validate_transcript_text("Львів", "uk", stage_hint="delivery_capture"))
        self.assertIsNone(validate_transcript_text("Кривий Ріг", "uk", stage_hint="delivery_capture"))
        self.assertIsNone(validate_transcript_text("Місто Кривий Ріг.", "uk", stage_hint="delivery_capture"))
        self.assertIsNone(validate_transcript_text("смт Нова Галещина", "uk", stage_hint="delivery_capture"))

    def test_accepts_distorted_city_with_ordinal_branch_for_delivery_capture(self) -> None:
        normalized = normalize_transcript_text("Кривий рік п'ятнадцята.", "uk")
        self.assertEqual(normalized, "Кривий ріг п'ятнадцята.")
        self.assertIsNone(validate_transcript_text(normalized, "uk", stage_hint="delivery_capture"))

    def test_parse_spoken_digit_sequence_accepts_five_digit_sequence(self) -> None:
        self.assertEqual(parse_spoken_digit_sequence("6 4 2 6 8", "uk"), 64268)
        self.assertEqual(parse_spoken_digit_sequence("шість чотири два шість вісім", "uk"), 64268)

    def test_delivery_capture_rejects_currency_amount_as_branch_like_detail(self) -> None:
        self.assertEqual(
            validate_transcript_text("Тож томат — 64,260 грн.", "uk", stage_hint="delivery_capture"),
            "Transcript looks like a price amount, not a delivery detail.",
        )

    def test_delivery_capture_accepts_digit_by_digit_branch_candidate(self) -> None:
        self.assertIsNone(validate_transcript_text("6 4 2 6 8", "uk", stage_hint="delivery_capture"))

    def test_delivery_capture_accepts_soft_delivery_method_surface(self) -> None:
        self.assertIsNone(validate_transcript_text("Мабуть, Новою поштою.", "uk", stage_hint="delivery_capture"))


if __name__ == "__main__":
    unittest.main()
