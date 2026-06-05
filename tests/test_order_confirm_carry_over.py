import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class OrderConfirmCarryOverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = DialogueEngine(Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None))
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(name="Фен", price_uah=1)

    def test_order_confirmation_tail_does_not_populate_delivery_details(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(order_id="order-carry-1", language="uk", stage=DialogueStage.ORDER_CONFIRMATION),
                customer=self.customer,
                product=self.product,
                user_message="Так.",
            )
        )
        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)

        state = response.state
        carry_over = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Можу говорити, замовлення актуальне.",
            )
        )

        self.assertEqual(carry_over.state.stage, DialogueStage.DELIVERY)
        self.assertTrue(carry_over.state.order_confirmed)
        self.assertFalse(carry_over.state.delivery_confirmed)
        self.assertIsNone(carry_over.state.delivery_method)
        self.assertIsNone(carry_over.state.delivery_city)
        self.assertIsNone(carry_over.state.delivery_branch)
        self.assertIsNone(carry_over.state.delivery_address)

        next_step = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=carry_over.state,
                customer=self.customer,
                product=self.product,
                user_message="Нова пошта",
            )
        )
        self.assertEqual(next_step.state.stage, DialogueStage.DELIVERY)
        self.assertEqual(next_step.state.delivery_method, "nova_poshta")

    def test_delivery_entry_reasks_delivery_method_on_neutral_phrase(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(order_id="order-carry-2", language="uk", stage=DialogueStage.ORDER_CONFIRMATION),
                customer=self.customer,
                product=self.product,
                user_message="Так.",
            )
        )
        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)

        delivery_entry = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=response.state,
                customer=self.customer,
                product=self.product,
                user_message="Добре.",
            )
        )
        self.assertEqual(delivery_entry.suggested_action, "ask_delivery")
        self.assertEqual(delivery_entry.state.stage, DialogueStage.DELIVERY)
        self.assertIn("Нова пошта", delivery_entry.reply)
        self.assertIn("Укрпошта", delivery_entry.reply)

    def test_order_confirmation_tail_is_rejected_as_city_even_with_method_in_update(self) -> None:
        state = ConversationState(order_id="order-carry-3", language="uk", stage=DialogueStage.DELIVERY, order_confirmed=True)
        self.engine._advance_state(
            state,
            "Так, можу говорити, замовлення актуальне.",
            "ask_delivery",
            state_update={
                "delivery_method": "nova_poshta",
                "delivery_city": "Так, можу говорити, замовлення актуальне.",
            },
        )
        self.assertIsNone(state.delivery_city)


if __name__ == "__main__":
    unittest.main()
