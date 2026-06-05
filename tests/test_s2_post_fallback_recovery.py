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


class S2PostFallbackRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(name="Фен", price_uah=1)

    def test_upsell_grey_turn_bounded_fallback_then_explicit_accept_commits_upsell(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = _StubBoundedFallbackClient("accept_upsell_candidate")

        state = ConversationState(
            order_id="s2-upsell-fallback-1",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: Можу запропонувати покращену версію. Доплата 200 грн. Беремо?",
            ],
        )

        grey = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="угу",
            )
        )

        self.assertEqual(grey.suggested_action, "explain_upsell_short")
        self.assertTrue(grey.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(grey.state.bounded_llm_fallback_invoked_bucket, "upsell")
        self.assertEqual(grey.state.bounded_llm_fallback_returned_route, "accept_upsell_candidate")
        self.assertEqual(grey.state.bounded_llm_fallback_mapped_action, "explain_upsell_short")
        self.assertFalse(grey.state.upsell_accepted)
        self.assertEqual(grey.state.stage, DialogueStage.UPSELL)
        self.assertEqual(len(engine.client.calls), 1)

        accepted = engine.continue_conversation(
            ConversationReplyRequest(
                state=grey.state,
                customer=self.customer,
                product=self.product,
                user_message="Беру pro",
            )
        )

        self.assertEqual(accepted.suggested_action, "accept_upsell")
        self.assertTrue(accepted.state.upsell_accepted)
        self.assertEqual(accepted.state.selected_variant, "pro")
        self.assertEqual(accepted.state.stage, DialogueStage.CLOSING)
        self.assertFalse(accepted.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(len(engine.client.calls), 1)

    def test_bounded_fallback_override_does_not_block_next_explicit_accept(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = _StubBoundedFallbackClient("accept_upsell_candidate")

        state = ConversationState(
            order_id="s2-upsell-fallback-2",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: Можу запропонувати покращену версію. Доплата 200 грн. Беремо?",
            ],
        )

        grey = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="ммм",
            )
        )

        self.assertEqual(grey.suggested_action, "explain_upsell_short")
        self.assertTrue(grey.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(grey.state.bounded_llm_fallback_returned_route, "accept_upsell_candidate")
        self.assertEqual(grey.state.bounded_llm_fallback_mapped_action, "explain_upsell_short")
        self.assertEqual(grey.state.bounded_llm_fallback_last_bucket, "upsell")
        self.assertGreaterEqual(grey.state.bounded_llm_fallback_last_used_transcript_len, 0)
        self.assertEqual(len(engine.client.calls), 1)

        accepted = engine.continue_conversation(
            ConversationReplyRequest(
                state=grey.state,
                customer=self.customer,
                product=self.product,
                user_message="Беру pro",
            )
        )

        self.assertEqual(accepted.suggested_action, "accept_upsell")
        self.assertTrue(accepted.state.upsell_accepted)
        self.assertEqual(accepted.state.selected_variant, "pro")
        self.assertEqual(accepted.state.stage, DialogueStage.CLOSING)
        self.assertFalse(accepted.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(len(engine.client.calls), 1)


if __name__ == "__main__":
    unittest.main()

