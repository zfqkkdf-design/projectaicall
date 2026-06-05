import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class _FailingBoundedFallbackClient:
    available = True

    def generate_text(self, *args, **kwargs):
        system_prompt = str(kwargs.get("system_prompt") or "").strip()
        if system_prompt == "Return exactly one value from the allowed list and nothing else.":
            raise RuntimeError("bounded-fallback-unavailable")
        return "garbage"


class BoundedFallbackUnavailableMidFlowTests(unittest.TestCase):
    def test_bounded_fallback_generate_text_exception_does_not_crash(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = _FailingBoundedFallbackClient()

        state = ConversationState(
            order_id="bounded-fallback-unavailable-1",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?"],
        )
        customer = CustomerContext(name="Тест", payment_method="cod")
        product = ProductContext(
            name="Фен",
            price_uah=1000,
            improved_model_name="AirStyle Pro",
            improved_model_description="потужніший і швидше сушить волосся",
            improved_model_price_uah=1200,
        )

        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=customer,
                product=product,
                user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
            )
        )

        self.assertTrue(resp.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(resp.state.bounded_llm_fallback_invoked_bucket, "upsell")
        self.assertIsNone(resp.state.bounded_llm_fallback_returned_route)
        self.assertIsNotNone(resp.bounded_llm_fallback_audit)
        assert resp.bounded_llm_fallback_audit is not None
        self.assertIn("bounded-fallback-unavailable", str(resp.bounded_llm_fallback_audit.get("error") or ""))


if __name__ == "__main__":
    unittest.main()

