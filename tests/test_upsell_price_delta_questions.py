import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class UpsellPriceDeltaQuestionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(
            name="Фен",
            price_uah=1000,
            improved_model_name="AirStyle Pro",
            improved_model_description="потужніший і швидше сушить волосся",
            improved_model_price_uah=1200,
        )

    def test_upsell_price_question_ru_returns_delta_and_total(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=False, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-price-ru-1",
            language="ru",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: Есть улучшенная версия AirStyle Pro. Добавляем или нет?"],
        )

        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Сколько стоит AirStyle Pro?",
            )
        )

        self.assertIn("Доплата", resp.reply)
        self.assertIn("200", resp.reply)
        self.assertIn("1200", resp.reply)
        self.assertFalse(resp.state.upsell_accepted)

    def test_upsell_price_question_uk_returns_delta_and_total(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=False, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-price-uk-1",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?"],
        )

        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Скільки коштує AirStyle Pro?",
            )
        )

        self.assertIn("Доплата", resp.reply)
        self.assertIn("200", resp.reply)
        self.assertIn("1200", resp.reply)
        self.assertFalse(resp.state.upsell_accepted)


if __name__ == "__main__":
    unittest.main()

