import unittest
from types import SimpleNamespace

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class DeliveryDigitsRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = DialogueEngine(
            Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None, nova_poshta_api_key=None)
        )
        self.customer = CustomerContext(
            name="Тест",
            phone="+380000000000",
            city="Київ",
            delivery_method="nova_poshta",
            delivery_branch="15",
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

    def test_postomat_number_is_captured_but_city_not_invented(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-1",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомат 64268",
            )
        )

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_city)
        self.assertNotIn("крив", response.reply.lower())

    def test_spaced_postomat_number_is_compacted(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-2",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомат 64 268",
            )
        )

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertIsNone(response.state.delivery_city)

    def test_digit_by_digit_postomat_number_is_compacted(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-2b",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомат 6 4 2 6 8",
            )
        )

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_city)

    def test_misspelled_postomat_keyword_is_still_parsed(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-3",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомарт 64 268",
            )
        )

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_city)

    def test_garbage_name_like_token_is_not_used_as_city(self) -> None:
        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-4",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                    delivery_city=None,
                ),
                customer=self.customer,
                product=self.product,
                user_message="Ромааа",
            )
        )

        self.assertIn(response.suggested_action, {"ask_delivery", "confirm_delivery_city:Ромааа"})
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)

    def test_postomat_number_is_confirmed_after_initial_noise(self) -> None:
        state = ConversationState(
            order_id="order-postomat-retry-1",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
        )

        noise = self.engine.continue_conversation(
            ConversationReplyRequest(state=state, customer=self.customer, product=self.product, user_message="мм")
        )
        self.assertEqual(noise.suggested_action, "ask_delivery")
        self.assertIsNone(noise.state.delivery_branch)
        self.assertIsNone(noise.state.delivery_point_type)

        clean = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=noise.state, customer=self.customer, product=self.product, user_message="поштомат 64 268"
            )
        )
        self.assertEqual(clean.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(clean.state.delivery_branch, "64268")
        self.assertEqual(clean.state.delivery_point_type, "pickup_machine")

    def test_postomat_number_is_confirmed_after_digits_only_attempt(self) -> None:
        state = ConversationState(
            order_id="order-postomat-retry-2",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
        )

        digits_only = self.engine.continue_conversation(
            ConversationReplyRequest(state=state, customer=self.customer, product=self.product, user_message="64 268")
        )
        self.assertEqual(digits_only.suggested_action, "ask_delivery")

        clean = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=digits_only.state, customer=self.customer, product=self.product, user_message="поштомат 64 268"
            )
        )
        self.assertEqual(clean.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(clean.state.delivery_branch, "64268")
        self.assertEqual(clean.state.delivery_point_type, "pickup_machine")

    def test_postomat_number_is_confirmed_after_partial_repetition(self) -> None:
        state = ConversationState(
            order_id="order-postomat-retry-3",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
        )

        first_part = self.engine.continue_conversation(
            ConversationReplyRequest(state=state, customer=self.customer, product=self.product, user_message="поштомат 64")
        )
        self.assertEqual(first_part.suggested_action, "ask_delivery")

        second_part = self.engine.continue_conversation(
            ConversationReplyRequest(state=first_part.state, customer=self.customer, product=self.product, user_message="268")
        )
        self.assertEqual(second_part.suggested_action, "ask_delivery")

        clean = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=second_part.state, customer=self.customer, product=self.product, user_message="поштомат 64 268"
            )
        )
        self.assertEqual(clean.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(clean.state.delivery_branch, "64268")
        self.assertEqual(clean.state.delivery_point_type, "pickup_machine")

    def test_digit_by_digit_postomat_number_is_confirmed_after_full_number_prompt(self) -> None:
        state = ConversationState(
            order_id="order-postomat-retry-4",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_branch="64",
            delivery_point_type="pickup_machine",
            transcript=[
                "assistant: Почула 64, назвіть, будь ласка, номер поштомата повністю.",
            ],
        )

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="6 4 2 6 8",
            )
        )

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")

    def test_live_digit_by_digit_postomat_starts_from_empty_prompt(self) -> None:
        first = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-live-digit-1",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомат",
                metadata={"runtime_channel": "sip_live"},
            )
        )

        self.assertEqual(first.suggested_action, "ask_pickup_machine_number_full:")
        self.assertEqual(first.state.delivery_point_type, "pickup_machine")
        self.assertTrue(first.state.delivery_details_uncertain)
        self.assertIsNone(first.state.delivery_branch)

        second = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=first.state,
                customer=self.customer,
                product=self.product,
                user_message="шість",
                metadata={"runtime_channel": "sip_live"},
            )
        )

        self.assertEqual(second.suggested_action, "ask_pickup_machine_number_full:6")
        self.assertEqual(second.state.delivery_point_type, "pickup_machine")
        self.assertTrue(second.state.delivery_details_uncertain)
        self.assertEqual(second.state.delivery_branch, "6")

    def test_postomat_city_mismatch_falls_back_to_unique_number_match(self) -> None:
        def _fake_find_pickup_machine(city: str, number: str):
            if city.lower().startswith("крив") and number == "64268":
                return None
            if city.lower().startswith("ки") and number == "64268":
                return SimpleNamespace(city="Київ", branch="64268", point_type="pickup_machine")
            return None

        self.engine.nova_poshta_service.find_pickup_machine = _fake_find_pickup_machine  # type: ignore[assignment]
        self.engine.nova_poshta_service.find_pickup_machine_by_number = lambda number: None  # type: ignore[assignment]
        self.engine.nova_poshta_service.find_pickup_machine_city_candidates_by_number = (  # type: ignore[assignment]
            lambda number, limit=3: ["Київ"] if number == "64268" else []
        )
        self.engine.nova_poshta_service.settings.nova_poshta_api_key = "test"  # type: ignore[assignment]

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-unique-by-number-1",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                    delivery_city="Кривий Ріг",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомат 64268",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )
        )

        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertFalse(response.state.delivery_details_uncertain)

    def test_postomat_city_mismatch_with_multiple_number_matches_does_not_autocommit(self) -> None:
        self.engine.nova_poshta_service.find_pickup_machine = lambda city, number: None  # type: ignore[assignment]
        self.engine.nova_poshta_service.find_pickup_machine_by_number = lambda number: None  # type: ignore[assignment]
        self.engine.nova_poshta_service.find_pickup_machine_city_candidates_by_number = (  # type: ignore[assignment]
            lambda number, limit=3: ["Київ", "Львів"] if number == "64268" else []
        )
        self.engine.nova_poshta_service.settings.nova_poshta_api_key = "test"  # type: ignore[assignment]

        response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-postomat-unique-by-number-2",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                    delivery_city="Кривий Ріг",
                ),
                customer=self.customer,
                product=self.product,
                user_message="поштомат 64268",
                metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
            )
        )

        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertIsNone(response.state.delivery_city)
        self.assertTrue(response.state.delivery_details_uncertain)
        self.assertTrue(response.state.delivery_lookup_failed)
        self.assertEqual(response.state.delivery_lookup_requested_branch, "64268")
        self.assertEqual(response.state.delivery_lookup_suggestions, ["Київ", "Львів"])


if __name__ == "__main__":
    unittest.main()
