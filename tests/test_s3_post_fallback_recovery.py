import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class _StubBoundedFallbackClient:
    def __init__(self, route: str) -> None:
        self.available = True
        self._route = route
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def generate_text(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self._route

    def bounded_fallback_calls(self) -> int:
        marker = "Return exactly one value from the allowed list and nothing else."
        total = 0
        for _, kwargs in self.calls:
            if str(kwargs.get("system_prompt") or "").strip() == marker:
                total += 1
        return total


class S3PostFallbackRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(
            name="Фен",
            price_uah=1000,
            improved_model_name="AirStyle Pro",
            improved_model_description="потужніший і швидше сушить волосся",
            improved_model_price_uah=1200,
        )

    def test_s3_upsell_step11_fallback_then_step12_accept_recovers(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = _StubBoundedFallbackClient("accept_upsell_candidate")

        state = ConversationState(
            order_id="s3-upsell-fallback-1",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?",
            ],
        )

        grey = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
            )
        )

        self.assertEqual(grey.suggested_action, "explain_upsell_short")
        self.assertTrue(grey.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(grey.state.bounded_llm_fallback_invoked_bucket, "upsell")
        self.assertEqual(grey.state.stage, DialogueStage.UPSELL)
        self.assertIn("AirStyle Pro", grey.reply)
        self.assertEqual(engine.client.bounded_fallback_calls(), 1)

        accepted = engine.continue_conversation(
            ConversationReplyRequest(
                state=grey.state,
                customer=self.customer,
                product=self.product,
                user_message="Добре, тоді давайте покращену версію.",
            )
        )

        self.assertEqual(accepted.suggested_action, "accept_upsell")
        self.assertTrue(accepted.state.upsell_accepted)
        self.assertEqual(accepted.state.selected_variant, "pro")
        self.assertEqual(accepted.state.stage, DialogueStage.CLOSING)
        self.assertFalse(accepted.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(engine.client.bounded_fallback_calls(), 1)

    def test_s3_explicit_accept_skips_bounded_fallback(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = _StubBoundedFallbackClient("decline_upsell")

        state = ConversationState(
            order_id="s3-upsell-fallback-explicit-accept",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?",
            ],
        )

        accepted = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Добре, тоді давайте покращену версію.",
            )
        )

        self.assertEqual(accepted.suggested_action, "accept_upsell")
        self.assertTrue(accepted.state.upsell_accepted)
        self.assertEqual(accepted.state.selected_variant, "pro")
        self.assertFalse(accepted.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(engine.client.bounded_fallback_calls(), 0)

    def test_s3_upsell_bounded_fallback_does_not_loop_when_route_keeps_stage(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = _StubBoundedFallbackClient("unclear_keep_stage")

        state = ConversationState(
            order_id="s3-upsell-fallback-no-loop",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?",
            ],
        )

        first = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
            )
        )
        self.assertTrue(first.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(engine.client.bounded_fallback_calls(), 1)

        second = engine.continue_conversation(
            ConversationReplyRequest(
                state=first.state,
                customer=self.customer,
                product=self.product,
                user_message="А якщо ще й феном користуюсь щодня, що краще?",
            )
        )
        self.assertFalse(second.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(engine.client.bounded_fallback_calls(), 1)


if __name__ == "__main__":
    unittest.main()
