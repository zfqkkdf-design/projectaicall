import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class S3UpsellReachabilityTests(unittest.TestCase):
    def test_delivery_method_and_pickup_machine_hint_commits_before_asking_details(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="s3-reach-1",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            transcript=[
                "assistant: Добре, дякую. Тоді коротко по доставці: Нова пошта чи Укрпошта?",
            ],
        )

        turn = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=CustomerContext(name="Тест", payment_method="cod"),
                product=ProductContext(name="Фен", price_uah=1000),
                user_message="Новою поштою, поштомат.",
            )
        )

        self.assertEqual(turn.suggested_action, "ask_delivery")
        self.assertEqual(turn.state.delivery_method, "nova_poshta")
        self.assertEqual(turn.state.delivery_point_type, "pickup_machine")
        self.assertEqual(turn.state.stage, DialogueStage.DELIVERY)
        self.assertIn("Нова пошта", turn.reply)
        self.assertIn("номер", turn.reply.lower())
        self.assertTrue("поштомат" in turn.reply.lower() or "поштом" in turn.reply.lower())


if __name__ == "__main__":
    unittest.main()
