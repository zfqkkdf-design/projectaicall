import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationStartRequest, CustomerContext, ProductContext
from app.services.dialogue_engine import DialogueEngine


class Turn0StateSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = DialogueEngine(Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None))
        self.customer = CustomerContext(
            name="Тест",
            phone="+380000000000",
            payment_method="cod",
        )
        self.product = ProductContext(
            name="Фен AirStyle Basic",
            description="Базова модель",
            price_uah=1999,
            improved_model_name="AirStyle Pro",
            improved_model_description="Краща модель",
            improved_model_price_uah=2499,
        )

    def test_turn0_keeps_waiting_user_and_limits_retry_transcript(self) -> None:
        start = self.engine.start_conversation(
            ConversationStartRequest(
                order_id="turn0-001",
                language="uk",
                customer=self.customer,
                product=self.product,
            )
        )
        state = start.state
        self.assertFalse(state.order_confirmed)
        self.assertFalse(state.meaningful_user_turn_confirmed)
        self.assertEqual(state.pre_meaningful_retry_count, 0)
        self.assertEqual(len(state.transcript), 1)

        resp1 = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Здравствуйте, я вас слушаю.",
            )
        )
        self.assertFalse(resp1.state.order_confirmed)
        self.assertFalse(resp1.state.meaningful_user_turn_confirmed)
        self.assertEqual(resp1.state.pre_meaningful_retry_count, 1)
        self.assertEqual(len(resp1.state.transcript), 2)

        resp2 = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=resp1.state,
                customer=self.customer,
                product=self.product,
                user_message="Алло, я вас слухаю.",
            )
        )
        self.assertFalse(resp2.state.order_confirmed)
        self.assertFalse(resp2.state.meaningful_user_turn_confirmed)
        self.assertEqual(resp2.state.pre_meaningful_retry_count, 1)
        self.assertEqual(len(resp2.state.transcript), 2)

    def test_turn0_does_not_answer_service_question_without_confirmation(self) -> None:
        start = self.engine.start_conversation(
            ConversationStartRequest(
                order_id="turn0-002",
                language="uk",
                customer=self.customer,
                product=self.product,
            )
        )
        state = start.state

        resp = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="А приблизно за скільки днів дійде?",
            )
        )

        self.assertFalse(resp.state.order_confirmed)
        self.assertEqual(resp.state.pre_meaningful_retry_count, 1)
        transcript_text = "\n".join(resp.state.transcript).lower()
        self.assertNotIn("user:", transcript_text)
        self.assertEqual(len(resp.state.transcript), 2)

    def test_confirmed_upsell_cannot_be_cleared_by_close_without_upsell_tail(self) -> None:
        from app.models import ConversationState, DialogueStage

        state = ConversationState(
            order_id="turn0-003",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            upsell_accepted=True,
            selected_variant="pro",
            transcript=["assistant: test"],
        )
        updated = self.engine._advance_state(state, "ок", "close_without_upsell", None)

        self.assertTrue(updated.order_confirmed)
        self.assertTrue(updated.delivery_confirmed)
        self.assertTrue(updated.upsell_accepted)
        self.assertEqual(updated.selected_variant, "pro")

    def test_delivery_confirmed_can_be_reopened_only_on_explicit_negative_with_details(self) -> None:
        from app.models import ConversationReplyRequest, ConversationStartRequest, DialogueStage

        start = self.engine.start_conversation(
            ConversationStartRequest(
                order_id="turn0-004",
                language="uk",
                customer=self.customer,
                product=self.product,
            )
        )
        state = start.state
        state.stage = DialogueStage.DELIVERY
        state.order_confirmed = True
        state.delivery_confirmed = True
        state.delivery_method = "ukrposhta"
        state.delivery_city = "Тернопіль"
        state.delivery_address = "вул. Шевченка 1"

        resp = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Ні, інше місто: Львів.",
            )
        )
        self.assertFalse(resp.state.delivery_confirmed)
        self.assertEqual(resp.state.stage, DialogueStage.DELIVERY)
        self.assertEqual(resp.state.delivery_city, "Львів")


if __name__ == "__main__":
    unittest.main()
