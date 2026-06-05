import unittest
from types import SimpleNamespace

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class TestBoundedLlmFallback(unittest.TestCase):
    def test_metadata_can_disable_fast_voice_policy_for_bounded_fallback(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=False, fast_voice_policy=True)
        engine = DialogueEngine(settings)
        engine.client = SimpleNamespace(available=True, generate_text=lambda *args, **kwargs: "clarify_delivery_city")
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            transcript=["assistant: Підкажіть, будь ласка, доставку Новою поштою."],
        )
        customer = CustomerContext(name="Олена")
        product = ProductContext(name="Фен", price_uah=1)
        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=customer,
                product=product,
                user_message="угу",
                objection_examples=[],
                metadata={"fast_voice_policy": "false", "bounded_llm_fallback_enabled": "true"},
            )
        )
        self.assertTrue(resp.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(resp.state.bounded_llm_fallback_invoked_bucket, "delivery_capture")

    def test_s3_spoken_script_disables_bounded_fallback_before_step_10(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = SimpleNamespace(available=True, generate_text=lambda *args, **kwargs: "show_upsell_details")
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: тест",
                "user: u1",
                "assistant: тест",
                "user: u2",
                "assistant: тест",
                "user: u3",
                "assistant: тест",
                "user: u4",
                "assistant: тест",
                "user: u5",
                "assistant: тест",
                "user: u6",
                "assistant: тест",
                "user: u7",
                "assistant: тест",
                "user: u8",
                "assistant: Можна взяти покращену версію, але підкажіть, що важливо?",
            ],
        )
        customer = CustomerContext(name="Олена")
        product = ProductContext(name="Фен", price_uah=1)
        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=customer,
                product=product,
                user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
                objection_examples=[],
                metadata={"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
            )
        )
        self.assertFalse(resp.state.bounded_llm_fallback_invoked_last_turn)

    def test_s3_spoken_script_allows_bounded_fallback_on_step_10(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = SimpleNamespace(available=True, generate_text=lambda *args, **kwargs: "show_upsell_details")
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: тест",
                "user: u1",
                "assistant: тест",
                "user: u2",
                "assistant: тест",
                "user: u3",
                "assistant: тест",
                "user: u4",
                "assistant: тест",
                "user: u5",
                "assistant: тест",
                "user: u6",
                "assistant: тест",
                "user: u7",
                "assistant: тест",
                "user: u8",
                "assistant: тест",
                "user: u9",
                "assistant: Можна взяти покращену версію, але підкажіть, що важливо?",
            ],
        )
        customer = CustomerContext(name="Олена")
        product = ProductContext(name="Фен", price_uah=1)
        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=customer,
                product=product,
                user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
                objection_examples=[],
                metadata={"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
            )
        )
        self.assertTrue(resp.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(resp.state.bounded_llm_fallback_invoked_bucket, "upsell")

    def test_s4_spoken_script_allows_bounded_fallback_on_step_10(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = SimpleNamespace(available=True, generate_text=lambda *args, **kwargs: "show_upsell_details")
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=[
                "assistant: тест",
                "user: u1",
                "assistant: тест",
                "user: u2",
                "assistant: тест",
                "user: u3",
                "assistant: тест",
                "user: u4",
                "assistant: тест",
                "user: u5",
                "assistant: тест",
                "user: u6",
                "assistant: тест",
                "user: u7",
                "assistant: тест",
                "user: u8",
                "assistant: тест",
                "user: u9",
                "assistant: Можна взяти покращену версію, але підкажіть, що важливо?",
            ],
        )
        customer = CustomerContext(name="Олена")
        product = ProductContext(name="Фен", price_uah=1)
        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=customer,
                product=product,
                user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
                objection_examples=[],
                metadata={"spoken_script_id": "S4-UA-RESILIENCE-FALLBACK-BIG-001"},
            )
        )
        self.assertTrue(resp.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(resp.state.bounded_llm_fallback_invoked_bucket, "upsell")

    def test_upsell_invalid_route_is_ignored(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = SimpleNamespace(available=True, generate_text=lambda *args, **kwargs: "not_allowed")
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: Є покращена версія AirStyle Pro. Додаємо чи ні?"],
        )
        customer = CustomerContext(name="Олена")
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
                objection_examples=[],
            )
        )
        self.assertTrue(resp.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(resp.state.bounded_llm_fallback_invoked_bucket, "upsell")
        self.assertEqual(resp.state.bounded_llm_fallback_returned_raw_route, "not_allowed")
        self.assertIsNone(resp.state.bounded_llm_fallback_returned_route)
        self.assertEqual(resp.suggested_action, "explain_upsell")

    def test_invalid_route_is_ignored(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        engine.client = SimpleNamespace(available=True, generate_text=lambda *args, **kwargs: "not_allowed")
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            transcript=["assistant: Підкажіть, будь ласка, доставку Новою поштою."],
        )
        customer = CustomerContext(name="Олена")
        product = ProductContext(name="Фен", price_uah=1)
        resp = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=customer,
                product=product,
                user_message="угу",
                objection_examples=[],
            )
        )
        self.assertEqual(resp.suggested_action, "ask_delivery")
        self.assertTrue(resp.state.bounded_llm_fallback_invoked_last_turn)
        self.assertEqual(resp.state.bounded_llm_fallback_invoked_bucket, "delivery_capture")
        self.assertEqual(resp.state.bounded_llm_fallback_returned_raw_route, "not_allowed")
        self.assertIsNone(resp.state.bounded_llm_fallback_returned_route)

    def test_valid_route_is_parsed(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        allowed = engine._bounded_llm_allowed_routes("delivery_capture")
        self.assertIsNone(engine._parse_bounded_llm_route("not_allowed", allowed))
        self.assertEqual(engine._parse_bounded_llm_route("clarify_delivery_city", allowed), "clarify_delivery_city")

    def test_bounded_fallback_cannot_commit_delivery_city(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            transcript=["assistant: тест", "user: тест"],
        )
        state.bounded_llm_fallback_last_bucket = "delivery_capture"
        state.bounded_llm_fallback_last_used_transcript_len = len(state.transcript) - 1
        advanced = engine._advance_state(state, "угу", "set_delivery_city:Київ", None)
        self.assertIsNone(advanced.delivery_city)

    def test_bounded_fallback_cannot_commit_delivery_branch(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            transcript=["assistant: тест", "user: тест"],
        )
        state.bounded_llm_fallback_last_bucket = "delivery_capture"
        state.bounded_llm_fallback_last_used_transcript_len = len(state.transcript) - 1
        advanced = engine._advance_state(state, "угу", "confirm_pickup_machine_number:64268", None)
        self.assertIsNone(advanced.delivery_branch)

    def test_bounded_fallback_cannot_commit_upsell_accepted(self) -> None:
        settings = Settings(llm_provider="none", bounded_llm_fallback_enabled=True, fast_voice_policy=False)
        engine = DialogueEngine(settings)
        state = ConversationState(
            order_id="x",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            upsell_offered=True,
            transcript=["assistant: тест", "user: тест"],
        )
        state.bounded_llm_fallback_last_bucket = "upsell"
        state.bounded_llm_fallback_last_used_transcript_len = len(state.transcript) - 1
        advanced = engine._advance_state(state, "угу", "accept_upsell", None)
        self.assertFalse(advanced.upsell_accepted)
        self.assertEqual(advanced.selected_variant, "basic")
        self.assertEqual(advanced.stage, DialogueStage.UPSELL)


if __name__ == "__main__":
    unittest.main()
