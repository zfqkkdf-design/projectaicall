import unittest
from unittest.mock import patch

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class DeliveryCoreScenarioTests(unittest.TestCase):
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

    def test_mixed_phrase_nova_poshta_but_prefers_pickup_machine_does_not_autocommit_number(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-mixed-method-pickup-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Новою поштою, але краще поштомат.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_branch)
        self.assertFalse(response.state.delivery_confirmed)
        self.assertEqual(response.suggested_action, "ask_delivery")

    def test_pickup_machine_number_can_be_assembled_from_two_turns(self) -> None:
        first = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-pickup-digit-by-digit-1",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="nova_poshta",
                ),
                customer=self.customer,
                product=self.product,
                user_message="Львів, мабуть поштомат 64",
            )
        )

        self.assertEqual(first.state.delivery_city, "Львів")
        self.assertEqual(first.state.delivery_point_type, "pickup_machine")
        self.assertEqual(first.state.delivery_branch, "64")
        self.assertEqual(first.suggested_action, "ask_pickup_machine_number_full:64")

        second = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=first.state,
                customer=self.customer,
                product=self.product,
                user_message="2 6 8",
            )
        )

        self.assertIn(
            second.suggested_action,
            {"confirm_pickup_machine_number:64268", "ask_pickup_machine_number_full:64268"},
        )
        self.assertEqual(second.state.delivery_point_type, "pickup_machine")

    def test_method_switch_from_ukrposhta_address_to_nova_poshta_branch_clears_address(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-method-switch-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="ukrposhta",
                delivery_city="Київ",
                delivery_address="вулиця Січових Стрільців, будинок 10",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Нова пошта, Київ, відділення 15.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "15")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIsNone(response.state.delivery_address)

    def test_ukrposhta_address_parts_in_arbitrary_order_are_accumulated(self) -> None:
        first = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=ConversationState(
                    order_id="order-ukrposhta-address-order-1",
                    language="uk",
                    stage=DialogueStage.DELIVERY,
                    order_confirmed=True,
                    delivery_method="ukrposhta",
                    delivery_city="Київ",
                    delivery_address="будинок 10",
                ),
                customer=self.customer,
                product=self.product,
                user_message="вулиця Січових Стрільців",
            )
        )

        self.assertEqual(first.state.delivery_method, "ukrposhta")
        self.assertIn("вулиця", (first.state.delivery_address or "").lower())
        self.assertIn("будинок 10", (first.state.delivery_address or "").lower())

    def test_unique_pickup_number_ambiguity_does_not_autocommit_city(self) -> None:
        service_type = type(self.engine.nova_poshta_service)
        with patch.object(service_type, "available", new=property(lambda _: True)), patch.object(
            self.engine.nova_poshta_service, "find_pickup_machine", return_value=None
        ), patch.object(
            self.engine.nova_poshta_service, "find_pickup_machine_by_number", return_value=None
        ), patch.object(
            self.engine.nova_poshta_service,
            "find_pickup_machine_city_candidates_by_number",
            return_value=["Київ", "Львів"],
        ):
            response = self.engine.continue_conversation(
                ConversationReplyRequest(
                    state=ConversationState(
                        order_id="order-pickup-ambiguity-1",
                        language="uk",
                        stage=DialogueStage.DELIVERY,
                        order_confirmed=True,
                    ),
                    customer=self.customer,
                    product=self.product,
                    user_message="Поштомат 64268.",
                    metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
                )
            )

        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertIsNone(response.state.delivery_city)
        self.assertTrue(response.state.delivery_lookup_failed)
        self.assertGreaterEqual(len(response.state.delivery_lookup_suggestions), 1)
        self.assertEqual(response.suggested_action, "ask_delivery")


if __name__ == "__main__":
    unittest.main()
