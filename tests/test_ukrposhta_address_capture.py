import json
import unittest
from types import SimpleNamespace

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class UkrposhtaAddressCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(name="Фен", price_uah=1)

    def test_ukrposhta_city_plus_implicit_address_is_kept_for_review(self) -> None:
        settings = Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None, nova_poshta_api_key=None)
        engine = DialogueEngine(settings)

        def fake_generate_text(**kwargs):
            return json.dumps(
                {
                    "delivery_method": "ukrposhta",
                    "delivery_city": "Кривий Ріг",
                    "delivery_branch": None,
                    "delivery_point_type": None,
                    "delivery_address": "Гагаріна 12",
                },
                ensure_ascii=False,
            )

        engine.client = SimpleNamespace(available=True, generate_text=fake_generate_text)

        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-ukrposhta-address-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="ukrposhta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Кривий Ріг, Гагаріна 12",
        )
        response = engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_point_type)
        self.assertIsNotNone(response.state.delivery_address)
        assert response.state.delivery_address is not None
        self.assertIn("гагар", response.state.delivery_address.lower())
        self.assertIn("гагар", response.reply.lower())
        self.assertNotIn("відділен", response.reply.lower())
        self.assertNotIn("поштомат", response.reply.lower())

    def test_pickup_machine_source_of_truth_does_not_override_ukrposhta_address(self) -> None:
        settings = Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None, nova_poshta_api_key="test-key")
        engine = DialogueEngine(settings)

        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-ukrposhta-address-2",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="ukrposhta",
                delivery_city="Кривий Ріг",
                delivery_address="вул Гагаріна 12",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Поштомат 64268",
            metadata={"runtime_channel": "sip_live", "stt_provider": "deepgram"},
        )
        response = engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_address, "вул Гагаріна 12")
        self.assertNotEqual(response.state.delivery_point_type, "pickup_machine")

    def test_numeric_address_tail_does_not_reopen_nova_poshta_delivery_capture(self) -> None:
        settings = Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None, nova_poshta_api_key=None)
        engine = DialogueEngine(settings)

        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-ukrposhta-address-3",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="ukrposhta",
                delivery_city="Кривий Ріг",
                delivery_address="вул Гагаріна 12",
                delivery_confirmation_pending=True,
                transcript=["assistant: Правильно почула: Укрпошта, Кривий Ріг, вул Гагаріна 12? Все вірно?"],
            ),
            customer=self.customer,
            product=self.product,
            user_message="64268",
        )
        response = engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_address, "вул Гагаріна 12")
        self.assertIsNone(response.state.delivery_branch)
        self.assertNotIn("нова пошта", response.reply.lower())


if __name__ == "__main__":
    unittest.main()
