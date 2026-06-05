import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class OrderConfirmationFirstTurnSemanticTests(unittest.TestCase):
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

    def _interpret(self, message: str):
        state = ConversationState(order_id="order-1", language="uk", stage=DialogueStage.ORDER_CONFIRMATION)
        return self.engine._interpret_user_turn(state, message)

    def test_classifies_yes_prefixed_listening_ack_as_confirmed_order_relevant(self) -> None:
        interpreted = self._interpret("Так, я вас слухаю.")

        self.assertEqual(interpreted.order_confirmation_class, "confirmed_order_relevant")

    def test_classifies_doubtful_asr_greeting(self) -> None:
        interpreted = self._interpret("Как я вас слушаю?")

        self.assertEqual(interpreted.order_confirmation_class, "doubtful_asr_greeting")

    def test_classifies_confirmed_order_relevant(self) -> None:
        interpreted = self._interpret("Так, актуально.")

        self.assertEqual(interpreted.order_confirmation_class, "confirmed_order_relevant")

    def test_classifies_short_yes_as_confirmed_order_relevant(self) -> None:
        interpreted = self._interpret("Так.")

        self.assertEqual(interpreted.order_confirmation_class, "confirmed_order_relevant")

    def test_yes_prefixed_listening_ack_progresses_to_delivery(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(order_id="order-2", language="ru", stage=DialogueStage.ORDER_CONFIRMATION),
            customer=self.customer,
            product=self.product,
            user_message="Так, я вас слушаю.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)

    def test_doubtful_greeting_follow_up_keeps_order_confirmation_open(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(order_id="order-3", language="ru", stage=DialogueStage.ORDER_CONFIRMATION),
            customer=self.customer,
            product=self.product,
            user_message="Как я вас слушаю?",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertFalse(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.ORDER_CONFIRMATION)
        self.assertIn("актуален", response.reply.lower())

    def test_greeting_ack_follow_up_keeps_order_confirmation_open(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(order_id="order-4", language="ru", stage=DialogueStage.ORDER_CONFIRMATION),
            customer=self.customer,
            product=self.product,
            user_message="Здравствуйте, я вас слушаю.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertFalse(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.ORDER_CONFIRMATION)
        self.assertIn("актуален", response.reply.lower())

    def test_short_yes_progresses_to_delivery(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(order_id="order-5", language="uk", stage=DialogueStage.ORDER_CONFIRMATION),
            customer=self.customer,
            product=self.product,
            user_message="Так.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)

    def test_short_yes_keeps_order_confirmed_through_full_flow(self) -> None:
        # Start conversation
        from app.models import ConversationStartRequest
        start_req = ConversationStartRequest(
            order_id="regression-001",
            language="uk",
            customer=self.customer,
            product=self.product,
        )
        start_resp = self.engine.start_conversation(start_req)
        state = start_resp.state

        # First user reply: short "Так"
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Так.",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertEqual(reply_resp.state.stage, DialogueStage.DELIVERY)
        state = reply_resp.state

        # Step 1: Nova poshta
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Нова пошта",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertEqual(reply_resp.state.stage, DialogueStage.DELIVERY)
        state = reply_resp.state

        # Step 2: City
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Львів",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertEqual(reply_resp.state.stage, DialogueStage.DELIVERY)
        state = reply_resp.state

        # Step 3: Branch → review
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Відділення 12",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertTrue(reply_resp.state.delivery_confirmation_pending)
        state = reply_resp.state

        # Confirm delivery review
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Так, все вірно",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertTrue(reply_resp.state.delivery_confirmed)
        self.assertEqual(reply_resp.state.stage, DialogueStage.UPSELL)
        state = reply_resp.state

        # Reject upsell, close call
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Ні, залишаємо базову",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertEqual(reply_resp.state.stage, DialogueStage.CLOSING)

    def test_short_yes_keeps_order_confirmed_with_ukrposhta_flow(self) -> None:
        from app.models import ConversationStartRequest
        start_req = ConversationStartRequest(
            order_id="regression-002",
            language="uk",
            customer=self.customer,
            product=self.product,
        )
        start_resp = self.engine.start_conversation(start_req)
        state = start_resp.state

        # Short yes
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Так",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        state = reply_resp.state

        # Ukrposhta
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Укрпошта",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        state = reply_resp.state

        # Address
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Київ, вулиця Січових Стрільців 10",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        state = reply_resp.state

        # Confirm delivery
        reply_req = ConversationReplyRequest(
            state=state,
            customer=self.customer,
            product=self.product,
            user_message="Так",
        )
        reply_resp = self.engine.continue_conversation(reply_req)
        self.assertTrue(reply_resp.state.order_confirmed)
        self.assertEqual(reply_resp.state.stage, DialogueStage.UPSELL)


if __name__ == "__main__":
    unittest.main()
