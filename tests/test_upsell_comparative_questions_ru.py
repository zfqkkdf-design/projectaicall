import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class UpsellComparativeQuestionsRuTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(
            name="Фен",
            price_uah=1000,
            improved_model_name="AirStyle Pro",
            improved_model_description="мощнее и быстрее сушит волосы",
            improved_model_price_uah=1200,
        )

    def test_upsell_comparative_question_ru_kakaya_raznitsa(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=False, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-compare-ru-1",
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
                user_message="Какая разница?",
            )
        )

        self.assertEqual(resp.suggested_action, "handle_objection:need_details")
        self.assertEqual(resp.state.stage, DialogueStage.UPSELL)
        self.assertFalse(resp.state.upsell_accepted)

    def test_upsell_comparative_question_ru_v_chem_otlichie(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=False, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-compare-ru-2",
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
                user_message="В чем отличие?",
            )
        )

        self.assertEqual(resp.suggested_action, "handle_objection:need_details")
        self.assertEqual(resp.state.stage, DialogueStage.UPSELL)
        self.assertFalse(resp.state.upsell_accepted)


if __name__ == "__main__":
    unittest.main()

