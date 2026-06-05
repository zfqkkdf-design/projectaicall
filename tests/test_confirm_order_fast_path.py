import unittest
from types import SimpleNamespace

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class ConfirmOrderFastPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(name="Фен", price_uah=1)

    def test_confirm_order_does_not_call_main_llm(self) -> None:
        settings = Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None)
        engine = DialogueEngine(settings)
        calls: list[dict[str, object]] = []

        def generate_text(**kwargs):
            calls.append(dict(kwargs))
            raise AssertionError("main LLM must not be called for confirm_order")

        engine.client = SimpleNamespace(available=True, generate_text=generate_text)
        response = engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(order_id="order-confirm-fast-1", language="uk", stage=DialogueStage.ORDER_CONFIRMATION),
                customer=self.customer,
                product=self.product,
                user_message="Так.",
            )
        )

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()

