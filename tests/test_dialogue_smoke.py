import unittest
import json
from pathlib import Path
import sys
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationStartRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine
from app.text_normalizer import normalize_transcript_text


class DialogueSmokeTests(unittest.TestCase):
    @staticmethod
    def _fake_nova_poshta_http_post(*_args, **_kwargs):
        class _FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"success": False, "errors": ["disabled in tests"], "data": []}

        return _FakeResponse()

    def setUp(self) -> None:
        settings = Settings(
            llm_provider="none",
            openai_api_key=None,
            anthropic_api_key=None,
            nova_poshta_api_key="test-key",
        )
        self.engine = DialogueEngine(settings)
        np_patcher = patch("app.services.nova_poshta_service.httpx.post", side_effect=self._fake_nova_poshta_http_post)
        np_patcher.start()
        self.addCleanup(np_patcher.stop)
        self.customer = CustomerContext(name="Олена", city=None)
        self.product = ProductContext(
            name="Фен AirStyle Basic",
            description="",
            price_uah=1999,
            improved_model_name="AirStyle Pro",
            improved_model_description="має потужніший мотор і кращу укладку",
            improved_model_price_uah=2499,
        )
        self.objection_examples = ["Дорого", "Я подумаю", "Мені вистачить базової моделі"]

    def start_state(self):
        response = self.engine.start_conversation(
            ConversationStartRequest(
                order_id="test-order",
                language="uk",
                customer=self.customer,
                product=self.product,
                objection_examples=self.objection_examples,
            )
        )
        return response.state

    def reply(self, state, user_message: str, metadata: dict[str, str] | None = None):
        return self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message=user_message,
                objection_examples=self.objection_examples,
                metadata=metadata or {},
            )
        )

    def test_nova_poshta_flow_requires_confirmation(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        self.assertEqual(response.state.stage.value, "delivery")
        self.assertFalse(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "на нову пошту у львів 12 відділення")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_branch, "12")

        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.suggested_action, "confirm_delivery:nova_poshta")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertEqual(response.state.stage.value, "upsell")

    def test_ukrposhta_address_is_reviewed_without_reasking_method(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        self.assertIn("коротко", response.reply.lower())
        response = self.reply(response.state, "Укрпошта")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertFalse(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "місто Київ, вулиця Січових Стрільців 10")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_address, "вулиця Січових Стрільців 10")
        self.assertIn("Укрпошта", response.reply)

    def test_stale_customer_delivery_details_do_not_short_circuit_delivery_stage(self):
        self.customer.city = "Київ"
        self.customer.delivery_method = "nova_poshta"
        self.customer.delivery_branch = "15"
        self.customer.delivery_address = "вулиця Січових Стрільців 10"
        state = self.start_state()

        response = self.reply(state, "Так")
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Укрпошта")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_address)
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertNotIn("Правильно зафіксувала", response.reply)
        self.assertIn("місто", response.reply.lower())

    def test_delivery_stage_completes_as_business_step_for_nova_poshta(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Нова пошта")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertFalse(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "Львів")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertFalse(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "відділення 12")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_branch, "12")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Ні")
        self.assertEqual(response.suggested_action, "ask_delivery_correction")
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "delivery")
        self.assertNotIn("не зовсім зрозуміла", response.reply.lower())
        self.assertNotIn("служба доставки", response.reply.lower())

        response = self.reply(response.state, "Львів, відділення 15")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "15")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.suggested_action, "confirm_delivery:nova_poshta")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "upsell")

    def test_delivery_method_with_soft_uncertainty_commits_without_confirmation(self):
        state = self.start_state()
        response = self.reply(state, "Так")
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Мабуть, Новою поштою.")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertFalse(response.state.delivery_details_uncertain)
        self.assertFalse(response.state.delivery_confirmation_pending)

    def test_delivery_time_question_does_not_break_delivery_stage(self):
        state = self.start_state()
        response = self.reply(state, "Так")
        self.assertEqual(response.state.stage.value, "delivery")
        self.assertTrue(response.state.order_confirmed)

        response = self.reply(response.state, "А який термін доставки?")
        self.assertEqual(response.suggested_action, "explain_delivery_options")
        self.assertEqual(response.state.stage.value, "delivery")
        self.assertTrue(response.state.order_confirmed)
        self.assertFalse(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "Нова пошта")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.stage.value, "delivery")

    def test_delivery_time_question_does_not_dead_end_during_delivery_review(self):
        state = self.start_state()
        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Львів, відділення 12")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.suggested_action, "review_delivery_details")

        response = self.reply(response.state, "А який строк доставки?")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.suggested_action, "confirm_delivery:nova_poshta")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertEqual(response.state.stage.value, "upsell")

    def test_delivery_rejection_with_corrected_details_re_reviews_without_reset_loop(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Львів, відділення 12")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "Ні, Іванівка, відділення 36")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Іванівка")
        self.assertEqual(response.state.delivery_branch, "36")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertIn("Іванівка", response.reply)
        self.assertIn("відділення 36", response.reply)
        self.assertNotIn("служба доставки", response.reply.lower())

    def test_delivery_rejection_with_city_only_clears_previous_branch(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Львів, відділення 12")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "12")

        response = self.reply(response.state, "Ні, Тернопіль")
        self.assertEqual(response.suggested_action, "ask_delivery_correction")
        self.assertEqual(response.state.delivery_city, "Тернопіль")
        self.assertIsNone(response.state.delivery_branch)
        self.assertFalse(response.state.delivery_confirmation_pending)

    def test_delivery_rejection_without_new_slots_uses_summary_aware_correction_prompt(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Іванівка, відділення 36")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "Ні")

        self.assertEqual(response.suggested_action, "ask_delivery_correction")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Іванівка")
        self.assertEqual(response.state.delivery_branch, "36")
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertTrue(response.state.delivery_details_uncertain)
        self.assertIn("Іванівка", response.reply)
        self.assertIn("відділення 36", response.reply)
        self.assertNotIn("служба доставки", response.reply.lower())

    def test_branch_lookup_survives_preference_and_offers_safe_options(self):
        state = self.start_state()
        response = self.reply(state, "Так")
        self.assertEqual(response.state.stage.value, "delivery")

        with patch.object(self.engine.nova_poshta_service, "find_branch", return_value=None), patch.object(
            self.engine.nova_poshta_service,
            "suggest_branch_options",
            return_value=["відділення 12", "відділення 15"],
        ):
            response = self.reply(
                response.state,
                "Нова пошта, Львів, відділення 9999",
                metadata={"runtime_channel": "sip_live"},
            )

        self.assertEqual(response.suggested_action, "ask_delivery_branch_criteria")
        self.assertTrue(response.state.delivery_lookup_failed)
        self.assertIn("відділення 12", response.reply)
        self.assertIn("відділення 15", response.reply)

        response = self.reply(response.state, "ближче до центру", metadata={"runtime_channel": "sip_live"})
        self.assertEqual(response.suggested_action, "ask_delivery_branch_criteria")
        self.assertIn("перше", response.reply.lower())
        self.assertIn("друге", response.reply.lower())

        match_cls = __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch
        with patch.object(
            self.engine.nova_poshta_service,
            "find_branch",
            return_value=match_cls(city="Львів", branch="12", point_type="branch", description=""),
        ):
            response = self.reply(response.state, "перше", metadata={"runtime_channel": "sip_live"})
        self.assertFalse(response.state.delivery_lookup_failed)
        self.assertEqual(response.state.delivery_branch, "12")

    def test_delivery_stage_completes_as_business_step_for_ukrposhta_address(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        self.assertEqual(response.suggested_action, "confirm_order")

        response = self.reply(response.state, "Укрпошта")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertFalse(response.state.delivery_confirmation_pending)

        response = self.reply(response.state, "Київ, вулиця Січових Стрільців 10")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_address, "вулиця Січових Стрільців 10")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.suggested_action, "confirm_delivery:ukrposhta")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "upsell")

    def test_confirm_delivery_immediately_offers_improved_version(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Львів, відділення 12")
        response = self.reply(response.state, "Так, все вірно")

        self.assertEqual(response.suggested_action, "confirm_delivery:nova_poshta")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertEqual(response.state.stage.value, "upsell")
        self.assertTrue(response.state.upsell_offered)
        self.assertIn("AirStyle Pro", response.reply)
        self.assertIn("заміню замовлення", response.reply)

    def test_accept_upsell_after_confirm_delivery_closes_from_upsell_stage(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Львів, відділення 12")
        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.reply(response.state, "Так, давайте pro")

        self.assertEqual(response.suggested_action, "accept_upsell")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_offered)
        self.assertTrue(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "pro")
        self.assertEqual(response.state.stage.value, "closing")

    def test_accept_upsell_with_try_it_phrase_closes_from_upsell_stage(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Львів, відділення 12")
        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.reply(response.state, "Давайте спробую")

        self.assertEqual(response.suggested_action, "accept_upsell")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_offered)
        self.assertTrue(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "pro")
        self.assertEqual(response.state.stage.value, "closing")

    def test_short_yes_accepts_upsell_from_upsell_stage(self):
        state = ConversationState(
            order_id="test-order-upsell-short-yes",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Одеса",
            delivery_branch="7",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Так.")

        self.assertEqual(response.suggested_action, "explain_upsell_short")
        self.assertFalse(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "basic")
        self.assertEqual(response.state.stage.value, "upsell")

    def test_reject_upsell_after_confirm_delivery_closes_from_upsell_stage(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укрпошта")
        response = self.reply(response.state, "Київ, вулиця Січових Стрільців 10")
        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.reply(response.state, "Ні, залишаємо базову")

        self.assertEqual(response.suggested_action, "close_without_upsell")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_offered)
        self.assertFalse(response.state.upsell_accepted)
        self.assertTrue(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "basic")
        self.assertEqual(response.state.stage.value, "closing")

    def test_intermediate_yes_before_rejection_does_not_accept_upsell(self):
        state = ConversationState(
            order_id="test-order-upsell-yes-then-no",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="15",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Так. Ні, залишаємо базову.")

        self.assertEqual(response.suggested_action, "close_without_upsell")
        self.assertFalse(response.state.upsell_accepted)
        self.assertTrue(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "basic")
        self.assertEqual(response.state.stage.value, "closing")

    def test_ne_tsikavo_phrase_closes_without_upsell(self):
        state = ConversationState(
            order_id="test-order-upsell-not-interesting",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Київ",
            delivery_branch="12",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Ніяко не цікаво.")

        self.assertEqual(response.suggested_action, "close_without_upsell")
        self.assertTrue(response.state.upsell_declined)
        self.assertFalse(response.state.upsell_accepted)
        self.assertEqual(response.state.selected_variant, "basic")
        self.assertEqual(response.state.stage.value, "closing")

    def test_keep_base_phrase_with_dai_meni_bazovu_version_closes_without_repeat_upsell(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Іванівка, відділення 36")
        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.reply(response.state, "Так, дай мені базову версію.")

        self.assertEqual(response.suggested_action, "close_without_upsell")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_declined)
        self.assertFalse(response.state.upsell_accepted)
        self.assertEqual(response.state.selected_variant, "basic")
        self.assertEqual(response.state.stage.value, "closing")

    def test_replace_basic_with_pro_phrase_accepts_upsell(self):
        state = ConversationState(
            order_id="test-order-upsell-replace-basic-pro",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Іванівка",
            delivery_branch="36",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Так, замініть базову версію на про.")

        self.assertEqual(response.suggested_action, "accept_upsell")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "pro")
        self.assertEqual(response.state.stage.value, "closing")

    def test_replace_basic_phrase_accepts_upsell_without_extra_explanation(self):
        state = ConversationState(
            order_id="test-order-upsell-replace-basic",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="15",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Так, давайте замість базової версії.")

        self.assertEqual(response.suggested_action, "accept_upsell")
        self.assertTrue(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "pro")
        self.assertEqual(response.state.stage.value, "closing")

    def test_fix_pro_variant_phrase_accepts_upsell(self):
        state = ConversationState(
            order_id="test-order-upsell-fix-pro",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="15",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Фіксуємо про версію.")

        self.assertEqual(response.suggested_action, "accept_upsell")
        self.assertTrue(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "pro")
        self.assertEqual(response.state.stage.value, "closing")

    def test_explicit_accept_improved_version_phrase_accepts_upsell(self):
        state = ConversationState(
            order_id="test-order-upsell-accept-improved-phrase",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="15",
            delivery_point_type="branch",
            upsell_offered=True,
        )

        response = self.reply(state, "Добре, тоді давайте покращену версію.")

        self.assertEqual(response.suggested_action, "accept_upsell")
        self.assertTrue(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.selected_variant, "pro")
        self.assertEqual(response.state.stage.value, "closing")

    def test_delivery_review_accepts_russian_yes_with_vsyo_verno(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Кривий Ріг, відділення 15")
        self.assertEqual(response.suggested_action, "review_delivery_details")

        response = self.reply(response.state, "Да, всё верно")

        self.assertTrue(response.suggested_action.startswith("confirm_delivery:"))
        self.assertTrue(response.state.delivery_confirmed)
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.stage.value, "upsell")

    def test_delivery_review_russian_yes_keeps_sticky_ukrainian_render(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Кривий Ріг, відділення 15")
        self.assertEqual(response.suggested_action, "review_delivery_details")

        response = self.reply(response.state, "Да, всё верно")

        self.assertTrue(response.suggested_action.startswith("confirm_delivery:"))
        self.assertEqual(response.state.language, "uk")
        self.assertEqual(response.state.last_explicit_language, "uk")
        self.assertIn("покращена версія", response.reply.lower())
        self.assertNotIn("улучшенная версия", response.reply.lower())

    def test_upsell_question_after_confirm_delivery_keeps_upsell_stage(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Львів, відділення 12")
        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.reply(response.state, "А яка різниця?")

        self.assertEqual(response.suggested_action, "handle_objection:need_details")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_offered)
        self.assertFalse(response.state.upsell_accepted)
        self.assertFalse(response.state.upsell_declined)
        self.assertEqual(response.state.stage.value, "upsell")

    def test_upsell_wrap_up_question_closes_without_repeating_upsell(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Львів, відділення 12")
        response = self.reply(response.state, "Так, все вірно")
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.reply(response.state, "Щось ще потрібно?")

        self.assertEqual(response.suggested_action, "close_without_upsell")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertTrue(response.state.upsell_offered)
        self.assertTrue(response.state.upsell_declined)
        self.assertFalse(response.state.upsell_accepted)
        self.assertEqual(response.state.stage.value, "closing")
        self.assertIn("Ні, більше нічого не потрібно", response.reply)

    def test_ukorpishta_typo_is_accepted_as_ukrposhta(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укорпошта")

        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertIn("Укрпошта", response.reply)

    def test_delivery_prompt_asks_for_short_choice(self):
        state = self.start_state()

        response = self.reply(state, "Так, актуально")

        self.assertIn("коротко", response.reply.lower())
        self.assertIn("нова пошта", response.reply.lower())
        self.assertIn("укрпошта", response.reply.lower())

    def test_dirty_nova_poshta_shorthand_after_delivery_prompt_selects_carrier(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.reply(response.state, "Нууу, поштооо.")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("Нова пошта", response.reply)
        self.assertIn("місто", response.reply.lower())

    def test_pozhka_variants_after_delivery_prompt_select_carrier(self):
        state = self.start_state().model_copy(update={"order_confirmed": True, "stage": DialogueStage.DELIVERY})

        response = self.reply(state, "Два пошка.")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("Нова пошта", response.reply)

    def test_postu_variants_after_delivery_prompt_select_carrier(self):
        state = self.start_state().model_copy(update={"order_confirmed": True, "stage": DialogueStage.DELIVERY})

        response = self.reply(state, "Ну, пошту.")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("Нова пошта", response.reply)

        response = self.reply(
            self.start_state().model_copy(update={"order_confirmed": True, "stage": DialogueStage.DELIVERY}),
            "Нова посту.",
        )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")

    def test_poshuka_variant_after_delivery_prompt_selects_carrier(self):
        state = self.start_state().model_copy(update={"order_confirmed": True, "stage": DialogueStage.DELIVERY})

        response = self.reply(state, "Ну а пошука.")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("Нова пошта", response.reply)

    def test_pickup_machine_is_mapped_to_nova_poshta(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "поштомат 245, Львів")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "245")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 245", response.reply)

    def test_delivery_turn_falls_back_to_rule_based_when_llm_unavailable(self):
        class FailingClient:
            def generate_text(self, **kwargs):
                raise RuntimeError("insufficient_quota")

        self.engine.client = FailingClient()
        state = self.start_state()

        response = self.reply(state, "Так, актуально")
        self.assertEqual(response.suggested_action, "confirm_order")

        response = self.reply(response.state, "Нова пошта, Львів, поштомат 245")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.stage.value, "delivery")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "245")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 245", response.reply)

    def test_fast_voice_policy_skips_sync_llm_steps_for_live_path(self):
        class ExplodingClient:
            def generate_text(self, **kwargs):
                raise AssertionError("LLM should be bypassed in fast voice mode")

        self.engine.client = ExplodingClient()
        state = self.start_state()

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Так, актуально",
                objection_examples=self.objection_examples,
                metadata={"fast_voice_policy": "true", "runtime_channel": "sip_live"},
            )
        )
        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertEqual(response.state.stage.value, "delivery")

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=response.state,
                customer=self.customer,
                product=self.product,
                user_message="Нова пошта, Львів, поштомат 245",
                objection_examples=self.objection_examples,
                metadata={"fast_voice_policy": "true", "runtime_channel": "sip_live"},
            )
        )
        self.assertIn(
            response.suggested_action,
            {"review_delivery_details", "ask_pickup_machine_number_full:245", "confirm_pickup_machine_number:245"},
        )
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "245")
        self.assertIn("поштомат 245", response.reply)

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=response.state,
                customer=self.customer,
                product=self.product,
                user_message="Так, все вірно",
                objection_examples=self.objection_examples,
                metadata={"fast_voice_policy": "true", "runtime_channel": "sip_live"},
            )
        )
        self.assertEqual(response.suggested_action, "confirm_delivery:nova_poshta")
        self.assertTrue(response.state.delivery_confirmed)
        self.assertEqual(response.state.stage.value, "upsell")

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=response.state,
                customer=self.customer,
                product=self.product,
                user_message="Що ще є по цій моделі?",
                objection_examples=self.objection_examples,
                metadata={"fast_voice_policy": "true", "runtime_channel": "sip_live"},
            )
        )
        self.assertEqual(response.suggested_action, "explain_upsell")
        self.assertIn("AirStyle Pro", response.reply)

    def test_llm_does_not_hallucinate_delivery_branch_from_unclear_method_reply(self):
        class HallucinatingClient:
            def generate_text(self, **kwargs):
                return json.dumps(
                    {
                        "delivery_method": None,
                        "delivery_city": None,
                        "delivery_branch": "4",
                        "delivery_point_type": "branch",
                        "delivery_address": None,
                    },
                    ensure_ascii=False,
                )

        self.engine.client = HallucinatingClient()
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Стал известен четырем.")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertIsNone(response.state.delivery_method)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_point_type)
        self.assertIn("Новой почтой", response.reply)

    def test_ukrposhta_branch_retry_does_not_turn_into_hallucinated_address(self):
        class HallucinatingAddressClient:
            def generate_text(self, **kwargs):
                return json.dumps(
                    {
                        "delivery_method": None,
                        "delivery_city": None,
                        "delivery_branch": None,
                        "delivery_point_type": None,
                        "delivery_address": "Дихи 28",
                    },
                    ensure_ascii=False,
                )

        state = self.start_state()
        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укрпошта")
        response = self.reply(response.state, "Кривий Ріг")

        self.engine.client = HallucinatingAddressClient()
        response = self.reply(response.state, "Дыха 28.")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_address)
        self.assertTrue(response.state.delivery_details_uncertain)
        self.assertIn("тільки номер окремо", response.reply)
        self.assertNotIn("Дихи 28", response.reply)

    def test_ukrposhta_branch_retry_with_spoken_number_prefers_128_without_hallucinated_address(self):
        class HallucinatingAddressClient:
            def generate_text(self, **kwargs):
                return json.dumps(
                    {
                        "delivery_method": None,
                        "delivery_city": None,
                        "delivery_branch": None,
                        "delivery_point_type": None,
                        "delivery_address": "Дихи 28",
                    },
                    ensure_ascii=False,
                )

        state = self.start_state()
        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укрпошта")
        response = self.reply(response.state, "Кривий Ріг")

        self.engine.client = HallucinatingAddressClient()
        response = self.reply(response.state, "Десять двадцять вісім, бо тисяча двадцять вісім.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_branch, "128")
        self.assertIsNone(response.state.delivery_address)
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("відділення 128", response.reply)
        self.assertNotIn("Дихи 28", response.reply)

    def test_ukrposhta_noise_without_city_does_not_turn_into_address_review(self):
        class HallucinatingAddressClient:
            def generate_text(self, **kwargs):
                return json.dumps(
                    {
                        "delivery_method": None,
                        "delivery_city": None,
                        "delivery_branch": None,
                        "delivery_point_type": None,
                        "delivery_address": "дома?",
                    },
                    ensure_ascii=False,
                )

        state = self.start_state()
        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укрпошта")

        self.engine.client = HallucinatingAddressClient()
        response = self.reply(response.state, "Вы дома?")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_address)
        self.assertNotIn("дома?", response.reply.lower())

    def test_branch_update_clears_stale_address_for_branch_review(self):
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "ukrposhta"
        state.delivery_address = "дома?"

        updated = self.engine._apply_delivery_state_update(
            state,
            {"delivery_branch": "36", "delivery_point_type": "branch"},
        )

        self.assertEqual(updated.delivery_branch, "36")
        self.assertEqual(updated.delivery_point_type, "branch")
        self.assertIsNone(updated.delivery_address)

    def test_spoken_pickup_machine_phrase_with_postoma_alias_is_accepted(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Місто Львів, поштома, чотирнадцять тридцять два")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "1432")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 1432", response.reply)

    def test_bare_pickup_number_with_punctuation_is_captured_when_city_known(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Львів")
        response = self.reply(response.state, "138.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "138")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("138", response.reply)

    def test_noisy_pickup_alias_with_spoken_number_is_captured(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Львів")
        response = self.reply(response.state, "Поштомак то тридцять вісім.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "38")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 38", response.reply)

    def test_pickup_machine_138_is_reviewed_with_explicit_settlement_marker(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "смт Гостомель, поштомат 138")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "смт Гостомель")
        self.assertEqual(response.state.delivery_branch, "138")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("смт Гостомель", response.reply)
        self.assertIn("поштомат 138", response.reply)

    def test_pickup_machine_spoken_number_is_reviewed_with_explicit_settlement_marker(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "село Петропавлівка, поштомат тридцять вісім")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "село Петропавлівка")
        self.assertEqual(response.state.delivery_branch, "38")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("село Петропавлівка", response.reply)
        self.assertIn("поштомат 38", response.reply)

    def test_elevenlabs_noisy_postha_mat_1010_is_resolved_to_pickup_machine_review(self):
        state = self.start_state()
        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(
            self.engine.nova_poshta_service,
            "find_pickup_machine",
            side_effect=lambda city, branch: (
                __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Київ",
                    branch="1010",
                    point_type="pickup_machine",
                    description='Поштомат "Нова Пошта" №1010',
                )
                if city == "Київ" and branch == "1010"
                else None
            ),
        ):
            response = self.reply(
                response.state,
                "А-а-а, Київ, пошта МАТ 1010.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "elevenlabs_realtime"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "1010")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 1010", response.reply)

    def test_live_nova_poshta_branch_review_correction_uses_source_of_truth_for_settlement(self):
        state = ConversationState(
            order_id="test-order-branch-source-of-truth",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="село Сергіївна",
            delivery_branch="44",
            delivery_point_type="branch",
            delivery_confirmation_pending=True,
        )

        with patch.object(
            self.engine.nova_poshta_service,
            "find_branch",
            side_effect=lambda city, branch: (
                __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Сергіївка",
                    branch="44",
                    point_type="branch",
                    description="Відділення №44",
                )
                if city == "село Сергіївка" and branch == "44"
                else None
            ),
        ):
            response = self.reply(
                state,
                "село Сергіївка",
                metadata={"runtime_channel": "sip_live"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Сергіївка")
        self.assertEqual(response.state.delivery_branch, "44")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Сергіївка", response.reply)
        self.assertIn("відділення 44", response.reply)

    def test_live_nova_poshta_unknown_branch_asks_for_selection_criteria_instead_of_listing_all(self):
        state = ConversationState(
            order_id="test-order-branch-no-match",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="село Сергіївка",
            delivery_branch="44",
            delivery_point_type="branch",
            delivery_confirmation_pending=True,
        )

        with patch.object(self.engine.nova_poshta_service, "find_branch", return_value=None), patch.object(
            self.engine.nova_poshta_service,
            "suggest_branch_options",
            return_value=["відділення 4", "відділення 7"],
        ):
            response = self.reply(
                state,
                "село Сергіївка, відділення 44",
                metadata={"runtime_channel": "sip_live"},
            )

        self.assertEqual(response.suggested_action, "ask_delivery_branch_criteria")
        self.assertFalse(response.state.delivery_confirmation_pending)
        self.assertTrue(response.state.delivery_lookup_failed)
        self.assertEqual(response.state.delivery_lookup_requested_branch, "44")
        self.assertEqual(response.state.delivery_lookup_suggestions, ["відділення 4", "відділення 7"])
        self.assertEqual(response.state.delivery_city, "село Сергіївка")
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("не бачу", response.reply.lower())
        self.assertIn("відділення 44", response.reply)
        self.assertIn("відділення 4", response.reply)
        self.assertIn("відділення 7", response.reply)
        self.assertIn("не перелічувати весь список", response.reply.lower())

    def test_live_small_settlement_without_branch_suggestions_asks_for_nearest_settlement(self):
        state = ConversationState(
            order_id="test-order-small-settlement-no-match",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="смт Нова Галещина",
            delivery_branch="44",
            delivery_point_type="branch",
            delivery_confirmation_pending=True,
        )

        with patch.object(self.engine.nova_poshta_service, "find_branch", return_value=None), patch.object(
            self.engine.nova_poshta_service,
            "suggest_branch_options",
            return_value=[],
        ):
            response = self.reply(
                state,
                "смт Нова Галещина, відділення 44",
                metadata={"runtime_channel": "sip_live"},
            )

        self.assertEqual(response.suggested_action, "ask_delivery_branch_criteria")
        self.assertTrue(response.state.delivery_lookup_failed)
        self.assertEqual(response.state.delivery_lookup_requested_branch, "44")
        self.assertIn("Галещина", response.state.delivery_city or "")
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("немає потрібного відділення", response.reply.lower())
        self.assertIn("найближчий населений пункт", response.reply.lower())
        self.assertNotIn("ближче до центру", response.reply.lower())

    def test_live_nova_poshta_branch_suggestion_choice_re_reviews_selected_option(self):
        state = ConversationState(
            order_id="test-order-branch-suggestion-choice",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="село Орлик",
            delivery_branch=None,
            delivery_point_type="branch",
            delivery_lookup_failed=True,
            delivery_lookup_requested_branch="21",
            delivery_lookup_suggestions=["відділення 1", "відділення 7"],
        )

        with patch.object(
            self.engine.nova_poshta_service,
            "find_branch",
            side_effect=lambda city, branch: (
                __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="село Орлик",
                    branch="1",
                    point_type="branch",
                    description="Відділення №1",
                )
                if city == "село Орлик" and branch == "1"
                else None
            ),
        ):
            response = self.reply(
                state,
                "Ну, давайте на перше.",
                metadata={"runtime_channel": "sip_live"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "село Орлик")
        self.assertEqual(response.state.delivery_branch, "1")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertFalse(response.state.delivery_lookup_failed)
        self.assertEqual(response.state.delivery_lookup_suggestions, [])
        self.assertIn("відділення 1", response.reply)

    def test_live_city_inflection_after_known_branch_reaches_review_delivery(self):
        state = ConversationState(
            order_id="test-order-city-inflection-after-branch",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city=None,
            delivery_branch="2",
            delivery_point_type="branch",
            delivery_confirmation_pending=False,
        )

        with patch.object(
            self.engine.nova_poshta_service,
            "find_branch",
            side_effect=lambda city, branch: (
                __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Суми",
                    branch="2",
                    point_type="branch",
                    description="Відділення №2",
                )
                if city == "Суми" and branch == "2"
                else None
            ),
        ):
            response = self.reply(
                state,
                "Місто Суми.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Суми")
        self.assertEqual(response.state.delivery_branch, "2")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertIn("Суми", response.reply)
        self.assertIn("відділення 2", response.reply)

    def test_elevenlabs_spoken_thousands_postomat_is_corrected_to_1010(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        looked_up: list[str] = []

        def lookup(city: str, branch: str):
            looked_up.append(branch)
            if city == "Київ" and branch == "1010":
                return __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Київ",
                    branch="1010",
                    point_type="pickup_machine",
                    description='Поштомат "Нова Пошта" №1010',
                )
            return None

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine", side_effect=lookup):
            response = self.reply(
                response.state,
                "Київ, три тисячі десять - це поштомат.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "elevenlabs_realtime"},
            )

        self.assertIn("3010", looked_up)
        self.assertIn("1010", looked_up)
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "1010")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 1010", response.reply)

    def test_live_spoken_five_digit_postomat_number_is_reviewed_correctly(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(
            response.state,
            "Місто Суми.",
            metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
        )

        looked_up: list[str] = []

        def lookup(city: str, branch: str):
            looked_up.append(branch)
            if city == "Суми" and branch == "35808":
                return __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Суми",
                    branch="35808",
                    point_type="pickup_machine",
                    description='Поштомат "Нова Пошта" №35808',
                )
            return None

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine", side_effect=lookup):
            response = self.reply(
                response.state,
                "Поштомат тридцять п'ять вісімсот вісім.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        self.assertIn("35808", looked_up)
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Суми")
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 35808", response.reply)

    def test_live_explicit_prefix_and_spoken_suffix_postomat_keeps_35808_before_city(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        response = self.reply(
            response.state,
            "Поштома 35 вісімсот вісім.",
            metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
        )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_city)
        self.assertIn("поштомат 35808", response.reply)
        self.assertIn("місто", response.reply.lower())

    def test_live_postomat_number_without_city_uses_unique_nova_poshta_lookup(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(
            self.engine.nova_poshta_service,
            "find_pickup_machine_by_number",
            return_value=__import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                city="Суми",
                branch="35808",
                point_type="pickup_machine",
                description='Поштомат "Нова Пошта" №35808',
            ),
        ) as lookup_mock:
            response = self.reply(
                response.state,
                "Поштома 35 вісімсот вісім.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        lookup_mock.assert_called_once_with("35808")
        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Суми")
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("Суми", response.reply)
        self.assertIn("поштомат 35808", response.reply)

    def test_live_postomat_number_without_city_keeps_city_question_when_lookup_is_ambiguous(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine_by_number", return_value=None) as lookup_mock:
            response = self.reply(
                response.state,
                "Поштома 35 вісімсот вісім.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        lookup_mock.assert_called_once_with("35808")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("місто", response.reply.lower())
        self.assertIn("поштомат 35808", response.reply)

    def test_pickup_machine_candidate_in_transcript_is_confirmed_instead_of_generic_branch_retry(self):
        state = ConversationState(
            order_id="test-order-pickup-machine-transcript-recovery",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_confirmed=False,
            delivery_method="nova_poshta",
            delivery_city="Київ",
            delivery_details_uncertain=True,
            delivery_point_type="branch",
            transcript=["user: Поштомат 35808"],
        )

        response = self.reply(state, "Так")

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:35808")
        self.assertIn("поштомат 35808", response.reply.lower())
        self.assertNotIn("номер відділення не зловила", response.reply.lower())

    def test_pickup_machine_review_is_sticky_against_numeric_noise_tail(self):
        state = ConversationState(
            order_id="test-order-pickup-machine-sticky-review",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_confirmed=False,
            delivery_method="nova_poshta",
            delivery_city="Суми",
            delivery_branch="64268",
            delivery_point_type="pickup_machine",
            delivery_confirmation_pending=True,
            transcript=[
                "user: Нова пошта, Суми, поштомат 64268",
                "assistant: Правильно почула: Нова пошта, Суми, поштомат 64268? Все вірно?",
            ],
        )

        response = self.reply(state, "64269")

        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 64268", response.reply.lower())
    def test_live_postomat_number_without_city_offers_disambiguation_choices_when_available(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with (
            patch.object(self.engine.nova_poshta_service, "find_pickup_machine_by_number", return_value=None) as lookup_mock,
            patch.object(
                self.engine.nova_poshta_service,
                "find_pickup_machine_city_candidates_by_number",
                return_value=["Київ", "Суми"],
            ) as candidates_mock,
        ):
            response = self.reply(
                response.state,
                "Поштомат 35 вісімсот вісім.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        lookup_mock.assert_called_once_with("35808")
        candidates_mock.assert_called_once_with("35808", limit=3)
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertTrue(response.state.delivery_lookup_failed)
        self.assertEqual(response.state.delivery_lookup_requested_branch, "35808")
        self.assertEqual(response.state.delivery_lookup_suggestions[:2], ["Київ", "Суми"])
        self.assertIn("1) Київ", response.reply)
        self.assertIn("2) Суми", response.reply)

        with patch.object(
            self.engine.nova_poshta_service,
            "find_pickup_machine",
            return_value=__import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                city="Київ",
                branch="35808",
                point_type="pickup_machine",
                description='Поштомат "Нова Пошта" №35808',
            ),
        ):
            response = self.reply(response.state, "перше")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertFalse(response.state.delivery_lookup_failed)

    def test_live_spaced_numeric_candidate_after_carrier_asks_only_city(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        response = self.reply(
            response.state,
            "40 223.",
            metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
        )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_branch, "40223")
        self.assertIsNone(response.state.delivery_city)
        self.assertIn("місто", response.reply.lower())
        self.assertNotIn("відділення або номер поштомата", response.reply.lower())

    def test_delivery_correction_branch_to_pickup_machine_keeps_city(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Кривий Ріг")
        response = self.reply(response.state, "13")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "13")
        self.assertEqual(response.state.delivery_point_type, "branch")

        response = self.reply(response.state, "Ні, не відділення 13, а 35808")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("крив", response.reply.lower())
        self.assertIn("35808", response.reply)

    def test_live_latin_post_omat_with_spaced_number_keeps_city_only_follow_up(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine_by_number", return_value=None) as lookup_mock:
            response = self.reply(
                response.state,
                "Post omat номер 40 223.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        lookup_mock.assert_called_once_with("40223")
        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertEqual(response.state.delivery_branch, "40223")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("місто", response.reply.lower())
        self.assertIn("поштомат 40223", response.reply)
        self.assertNotIn("відділення або номер поштомата", response.reply.lower())

    def test_live_explicit_prefix_and_thousands_suffix_postomat_keeps_35808_before_city(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        response = self.reply(
            response.state,
            "Поштома 35 тисяч вісімсот вісім.",
            metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
        )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_branch, "35808")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_city)
        self.assertIn("поштомат 35808", response.reply)
        self.assertIn("місто", response.reply.lower())

    def test_elevenlabs_invalid_pickup_numeric_tail_does_not_reach_false_delivery_review(self):
        state = self.start_state()
        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine", return_value=None):
            response = self.reply(
                response.state,
                "Київ, пошта МАТ 9090.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "elevenlabs_realtime"},
            )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertIsNone(response.state.delivery_branch)
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertFalse(response.state.delivery_confirmed)

    def test_elevenlabs_live_poshomat_1010_is_resolved_to_pickup_machine_review(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(
            self.engine.nova_poshta_service,
            "find_pickup_machine",
            side_effect=lambda city, branch: (
                __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Кривий Ріг",
                    branch="1010",
                    point_type="pickup_machine",
                    description='Поштомат "Нова Пошта" №1010',
                )
                if city == "Кривий Ріг" and branch == "1010"
                else None
            ),
        ):
            response = self.reply(
                response.state,
                "А-а-а, кривий ріг, ПОШОМАТ, е-е-е, 1010.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "elevenlabs_realtime"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "1010")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("Кривий Ріг", response.reply)
        self.assertIn("поштомат 1010", response.reply)

    def test_elevenlabs_live_exact_1010_reaches_review_when_pickup_lookup_is_unavailable(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine", return_value=None):
            response = self.reply(
                response.state,
                "Кривий Ріг, пошомат 1010",
                metadata={"runtime_channel": "sip_live", "stt_provider": "elevenlabs_realtime"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "1010")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn(response.state.delivery_details_uncertain, {False, True})
        self.assertIn("Кривий Ріг", response.reply)
        self.assertIn("поштомат 1010", response.reply)

    def test_elevenlabs_live_noisy_1010_reaches_review_when_pickup_lookup_is_unavailable(self):
        state = self.start_state()
        response = self.reply(state, "Так, підтверджую")
        response = self.reply(response.state, "Нова пошта")

        with patch.object(self.engine.nova_poshta_service, "find_pickup_machine", return_value=None):
            response = self.reply(
                response.state,
                "А-а-а, кривий ріг, ПОШОМАТ, е-е-е, 1010.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "elevenlabs_realtime"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "1010")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn(response.state.delivery_details_uncertain, {False, True})
        self.assertIn("Кривий Ріг", response.reply)
        self.assertIn("поштомат 1010", response.reply)

    def test_live_split_pickup_digits_are_combined_before_city_confirmation(self):
        response = self.reply(
            self.start_state().model_copy(update={"order_confirmed": True, "stage": DialogueStage.DELIVERY}),
            "Нова пошта",
        )

        with patch.object(
            self.engine.nova_poshta_service,
            "find_pickup_machine",
            side_effect=lambda city, branch: (
                __import__("app.services.nova_poshta_service", fromlist=["NovaPoshtaWarehouseMatch"]).NovaPoshtaWarehouseMatch(
                    city="Кривий Ріг",
                    branch="5432",
                    point_type="pickup_machine",
                    description='Поштомат "Нова Пошта" №5432',
                )
                if city == "Кривий Ріг" and branch == "5432"
                else None
            ),
        ):
            response = self.reply(
                response.state,
                "Поштомат 5400 32.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

            self.assertEqual(response.suggested_action, "ask_delivery")
            self.assertEqual(response.state.delivery_method, "nova_poshta")
            self.assertEqual(response.state.delivery_branch, "5432")
            self.assertEqual(response.state.delivery_point_type, "pickup_machine")

            response = self.reply(
                response.state,
                "Кривий Ріг.",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "5432")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIn("поштомат 5432", response.reply)

    def test_unknown_city_with_ordinal_branch_is_reviewed_in_live_style_phrase(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Сергіївка, друге відділення.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Сергіївка")
        self.assertEqual(response.state.delivery_branch, "2")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Сергіївка", response.reply)
        self.assertIn("відділення 2", response.reply)

    def test_unknown_single_word_settlement_is_retained_before_branch_followup(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Іванівка")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Іванівка")
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("Іванівка", response.reply)

    def test_noisy_single_word_settlement_then_branch_reaches_review(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Слава Іванівка!")
        response = self.reply(response.state, "Відділення 36.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Іванівка")
        self.assertEqual(response.state.delivery_branch, "36")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Іванівка", response.reply)
        self.assertIn("відділення 36", response.reply)

    def test_noisy_nova_poshta_and_vidielennia_aliases_are_accepted(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "новой пошти львів відєлення 12")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "12")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("відділення 12", response.reply)

    def test_branch_number_only_is_accepted_when_city_known(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Київ")
        response = self.reply(response.state, "2637")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "2637")

    def test_city_and_spoken_branch_in_one_reply_do_not_loop_delivery(self):
        self.customer.city = "Київ"
        self.customer.delivery_method = "nova_poshta"
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "nova_poshta"
        state.delivery_city = "Київ"

        response = self.reply(
            state,
            "Я наразі знаходжусь у Львові і для мене підійде відділення номер п'ятнадцять",
        )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Львів")
        self.assertEqual(response.state.delivery_branch, "15")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertIn("відділення 15", response.reply)

    def test_uzhhorod_city_case_is_normalized_correctly(self):
        self.customer.city = "Київ"
        self.customer.delivery_method = "nova_poshta"
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "nova_poshta"
        state.delivery_city = "Київ"

        response = self.reply(
            state,
            "Мені краще до Ужгорода. Номер відділення тринадцять.",
        )

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Ужгород")
        self.assertEqual(response.state.delivery_branch, "13")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Ужгород", response.reply)
        self.assertNotIn("(А,", response.reply)

    def test_kryvyi_rih_with_bare_ordinal_branch_is_accepted(self):
        self.customer.city = "Київ"
        self.customer.delivery_method = "nova_poshta"
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "nova_poshta"
        state.delivery_city = "Київ"

        response = self.reply(state, "Кривий Ріг тринадцяте")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "13")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Кривий Ріг", response.reply)
        self.assertIn("відділення 13", response.reply)

    def test_kryvyi_rih_with_digit_branch_is_accepted(self):
        self.customer.city = "Київ"
        self.customer.delivery_method = "ukrposhta"
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "ukrposhta"
        state.delivery_city = "Київ"

        response = self.reply(state, "Кривий Ріг 15")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "15")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Кривий Ріг", response.reply)
        self.assertIn("15", response.reply)

    def test_distorted_kryvyi_rih_with_ordinal_branch_is_reviewed(self):
        self.customer.city = "Київ"
        self.customer.delivery_method = "ukrposhta"
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "ukrposhta"

        response = self.reply(state, "Кривий рік п'ятнадцята.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "15")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("Кривий Ріг", response.reply)
        self.assertIn("15", response.reply)

    def test_ukrposhta_address_in_one_reply_is_reviewed(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укрпошта, Київ, вулиця Січових Стрільців 10")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_address, "вулиця Січових Стрільців 10")
        self.assertIn("Укрпошта", response.reply)
        self.assertIn("Січових Стрільців 10", response.reply)

    def test_ukrposhta_address_is_reviewed_with_unknown_explicit_settlement(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Укрпошта, селище Велика Димерка, вулиця Центральна 7")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "селище Велика Димерка")
        self.assertEqual(response.state.delivery_address, "вулиця Центральна 7")
        self.assertIn("селище Велика Димерка", response.reply)
        self.assertIn("Центральна 7", response.reply)

    def test_sanitize_llm_branch_uses_hybrid_rule_based_branch_number(self):
        state = ConversationState(
            order_id="test-order",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
        )

        sanitized = self.engine._sanitize_llm_delivery_state_update(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="120 восьмая.",
                objection_examples=self.objection_examples,
            ),
            {
                "delivery_method": "nova_poshta",
                "delivery_city": "Кривий Ріг",
                "delivery_branch": "1208",
                "delivery_point_type": "branch",
            },
        )

        self.assertEqual(sanitized["delivery_branch"], "128")
        self.assertEqual(sanitized["delivery_point_type"], "branch")

    def test_sanitize_llm_branch_prefers_full_spoken_number_over_ordinal_tail(self):
        state = ConversationState(
            order_id="test-order",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
        )

        sanitized = self.engine._sanitize_llm_delivery_state_update(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Відділення сто двадцять вісім, не тисяча двадцять вісім, сто двадцять вісім.",
                objection_examples=self.objection_examples,
            ),
            {
                "delivery_method": "nova_poshta",
                "delivery_city": "Кривий Ріг",
                "delivery_branch": "8",
                "delivery_point_type": "branch",
            },
        )

        self.assertEqual(sanitized["delivery_branch"], "128")
        self.assertEqual(sanitized["delivery_point_type"], "branch")

    def test_spoken_branch_number_is_accepted_when_city_known(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")
        response = self.reply(response.state, "Київ")
        response = self.reply(response.state, "Дві тисячі шістсот тридцять сім це і є номер поштомата")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "2637")

    def test_spaced_digits_without_city_or_branch_marker_do_not_false_capture_branch(self):
        state = self.start_state().model_copy(
            update={
                "order_confirmed": True,
                "stage": DialogueStage.DELIVERY,
                "delivery_method": "nova_poshta",
            }
        )

        response = self.reply(
            state,
            "54 75.",
            metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
        )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIn("місто", response.reply.lower())
        self.assertNotIn("5475", response.reply)

    def test_delivery_method_does_not_auto_fill_city_from_customer_profile(self):
        self.customer.city = "Київ"
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта")

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIn("місто", response.reply.lower())

    def test_spaced_digit_groups_branch_number_is_accepted_when_city_known(self):
        self.customer.city = "Кривий Ріг"
        self.customer.delivery_method = "ukrposhta"
        state = self.start_state()
        state.order_confirmed = True
        state.stage = DialogueStage.DELIVERY
        state.delivery_method = "ukrposhta"
        state.delivery_city = "Кривий Ріг"

        response = self.reply(state, "12 8.")

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "128")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIn("128", response.reply)

    def test_order_clarification_does_not_restart_on_poslukhayu(self):
        state = self.start_state()

        response = self.reply(state, "Що це за фен?")
        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertEqual(response.state.stage.value, "order_confirmation")
        self.assertIn("базова модель", response.reply)

        response = self.reply(response.state, "Так, я послухаю")
        self.assertEqual(response.suggested_action, "explain_product")
        self.assertEqual(response.state.stage.value, "order_confirmation")
        self.assertFalse(response.state.order_confirmed)
        self.assertIn("Коротко", response.reply)

    def test_hi_at_start_does_not_close_dialogue(self):
        state = self.start_state()

        response = self.reply(state, "Hi.")

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertEqual(response.state.stage.value, "order_confirmation")
        self.assertFalse(response.state.order_confirmed)
        self.assertEqual(
            response.reply,
            "Підкажіть, будь ласка, ми розмовляємо щодо вашого замовлення на Фен AirStyle Basic. Воно ще актуальне?",
        )

    def test_generate_with_llm_blocks_farewell_text_on_order_confirmation(self):
        class FakeClient:
            def generate_text(self, **kwargs):
                return json.dumps(
                    {
                        "reply": "Якщо вирішите, повідомте нам, будемо раді допомогти. Гарного дня!",
                        "suggested_action": "reassure_customer",
                        "state_update": {"stage": "order_confirmation"},
                    },
                    ensure_ascii=False,
                )

        self.engine.client = FakeClient()
        state = self.start_state()

        response = self.engine._generate_with_llm(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Hi.",
                objection_examples=self.objection_examples,
            )
        )

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertEqual(
            response.reply,
            "Підкажіть, будь ласка, ми розмовляємо щодо вашого замовлення на Фен AirStyle Basic. Воно ще актуальне?",
        )

    def test_decline_upsell_closes_order(self):
        state = self.start_state()

        response = self.reply(state, "Так")
        response = self.reply(response.state, "Нова пошта, Львів, відділення 12")
        response = self.reply(response.state, "Так")
        response = self.reply(response.state, "Ні, залишаємо базову")

        self.assertEqual(response.suggested_action, "close_without_upsell")
        self.assertEqual(response.state.stage.value, "closing")
        self.assertFalse(response.state.upsell_accepted)

    def test_explicit_language_switch_to_russian_is_sticky(self):
        state = self.start_state()

        response = self.reply(state, "Можно по-русски? Да, заказ актуален")

        self.assertEqual(response.state.language, "ru")
        self.assertEqual(response.state.language_mode, "ru")
        self.assertEqual(response.state.last_explicit_language, "ru")
        self.assertIn("Новой почтой", response.reply)
        self.assertNotIn("Нова пошта", response.reply)

    def test_first_turn_confident_russian_question_switches_to_russian(self):
        state = self.start_state()

        response = self.reply(state, "Да, привет. Что за фен?")

        self.assertEqual(response.state.language, "ru")
        self.assertEqual(response.state.language_mode, "ru")
        self.assertIn("Фен AirStyle Basic", response.reply)
        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertIn("Подскажу", response.reply)
        self.assertNotIn("Підкажу", response.reply)

    def test_mixed_speech_keeps_sticky_russian_render(self):
        response = self.engine.start_conversation(
            ConversationStartRequest(
                order_id="test-order-ru",
                language="ru",
                customer=self.customer,
                product=self.product,
                objection_examples=self.objection_examples,
            )
        )
        state = response.state

        response = self.reply(state, "Да, мені зручно, но давайте дальше")

        self.assertEqual(response.state.language, "ru")
        self.assertEqual(response.state.language_mode, "mixed")
        self.assertIn("Новой почтой", response.reply)
        self.assertNotIn("Нова пошта", response.reply)

    def test_mixed_speech_defaults_to_ukrainian_without_explicit_switch(self):
        state = self.start_state()

        response = self.reply(state, "Да, мені зручно, але скажіть ціну")

        self.assertEqual(response.state.language, "uk")
        self.assertEqual(response.state.language_mode, "mixed")
        self.assertIn("Вартість", response.reply)
        self.assertNotIn("Стоимость", response.reply)

    def test_advance_state_forces_upsell_when_delivery_confirmed_via_state_update(self):
        state = ConversationState(
            order_id="test-order",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Львів",
            delivery_branch="12",
        )

        advanced = self.engine._advance_state(
            state=state,
            user_message="Так, все вірно",
            suggested_action="review_delivery_details",
            state_update={"delivery_confirmed": True},
        )

        self.assertTrue(advanced.delivery_confirmed)
        self.assertEqual(advanced.stage, DialogueStage.UPSELL)
        self.assertFalse(advanced.delivery_confirmation_pending)
        self.assertFalse(advanced.upsell_offered)

    def test_advance_state_blocks_early_close_before_upsell(self):
        state = ConversationState(
            order_id="test-order",
            language="uk",
            stage=DialogueStage.ORDER_CONFIRMATION,
            order_confirmed=False,
        )

        advanced = self.engine._advance_state(
            state=state,
            user_message="Hi.",
            suggested_action="close_without_upsell",
        )

        self.assertEqual(advanced.stage, DialogueStage.ORDER_CONFIRMATION)
        self.assertFalse(advanced.order_confirmed)
        self.assertFalse(advanced.upsell_offered)
        self.assertFalse(advanced.upsell_accepted)

    def test_advance_state_accepts_customer_city_and_generic_confirm_delivery(self):
        state = ConversationState(
            order_id="test-order",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Київ",
            delivery_branch="15",
        )

        advanced = self.engine._advance_state(
            state=state,
            user_message="Так, все вірно",
            suggested_action="confirm_delivery",
            state_update={"customer_city": "Львів", "delivery_branch": "15"},
        )

        self.assertEqual(advanced.delivery_city, "Львів")
        self.assertEqual(advanced.delivery_branch, "15")
        self.assertTrue(advanced.delivery_confirmed)
        self.assertEqual(advanced.stage, DialogueStage.UPSELL)
        self.assertTrue(advanced.upsell_offered)

    def test_transcript_normalizer_cleans_common_delivery_phrases(self):
        self.assertEqual(
            normalize_transcript_text("новапошта львів відділення номер 12", "uk"),
            "Нова пошта львів відділення 12",
        )
        self.assertEqual(
            normalize_transcript_text("укр пошта київ отделение номер 7", "uk"),
            "Укрпошта київ отделение 7",
        )
        self.assertEqual(
            normalize_transcript_text("новой пошти львів відєлення номер 12", "uk"),
            "Нова пошта львів відділення 12",
        )


if __name__ == "__main__":
    unittest.main()
