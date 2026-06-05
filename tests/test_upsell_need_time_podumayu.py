import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class UpsellNeedTimePodumayuTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(
            name="Фен",
            price_uah=1000,
            improved_model_name="AirStyle Pro",
            improved_model_description="потужніший і швидше сушить волосся",
            improved_model_price_uah=1200,
        )

    def test_upsell_need_time_podumayu_routes_to_handle_objection_need_time(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=False, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-podumayu-1",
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
                user_message="Я подумаю.",
            )
        )

        self.assertEqual(resp.suggested_action, "handle_objection:need_time")
        self.assertEqual(resp.state.stage, DialogueStage.UPSELL)
        self.assertFalse(resp.state.upsell_accepted)
        self.assertEqual(resp.state.selected_variant, "basic")
        self.assertFalse(resp.state.bounded_llm_fallback_invoked_last_turn)

    def test_explicit_decline_wins_over_consultative_followup(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-decline-consult-1",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?"],
        )

        declined = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Не потрібно, залишимо базову.",
            )
        )
        self.assertEqual(declined.suggested_action, "close_without_upsell")
        self.assertTrue(declined.state.upsell_declined)

        consult = engine.continue_conversation(
            ConversationReplyRequest(
                state=declined.state,
                customer=self.customer,
                product=self.product,
                user_message="А що практично дає покращена версія?",
            )
        )
        self.assertEqual(consult.suggested_action, "close_without_upsell")
        self.assertFalse(consult.state.bounded_llm_fallback_invoked_last_turn)

    def test_podumayu_then_explicit_accept_is_accepted(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="upsell-podumayu-accept-1",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?"],
        )

        first = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Я подумаю.",
            )
        )
        self.assertEqual(first.suggested_action, "handle_objection:need_time")
        self.assertFalse(first.state.upsell_accepted)

        second = engine.continue_conversation(
            ConversationReplyRequest(
                state=first.state,
                customer=self.customer,
                product=self.product,
                user_message="Добре, тоді давайте покращену версію.",
            )
        )
        self.assertEqual(second.suggested_action, "accept_upsell")
        self.assertTrue(second.state.upsell_accepted)
        self.assertEqual(second.state.selected_variant, "pro")


if __name__ == "__main__":
    unittest.main()
