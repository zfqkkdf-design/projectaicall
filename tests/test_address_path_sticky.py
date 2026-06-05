import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine


class AddressPathStickyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.customer = CustomerContext(name="Тест", payment_method="cod")
        self.product = ProductContext(name="Фен", price_uah=1)

    def test_ukrposhta_address_path_ignores_bare_digits_without_branch_marker(self) -> None:
        settings = Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None, nova_poshta_api_key=None)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="order-address-sticky-1",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="ukrposhta",
            delivery_city="Кривий Ріг",
            delivery_address="вул Гагаріна 12",
        )

        response = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="134",
            )
        )

        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_address, "вул Гагаріна 12")
        self.assertIsNone(response.state.delivery_branch)
        self.assertNotEqual(response.state.delivery_point_type, "branch")

    def test_ukrposhta_address_path_allows_branch_switch_only_with_explicit_marker(self) -> None:
        settings = Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None, nova_poshta_api_key=None)
        engine = DialogueEngine(settings)

        state = ConversationState(
            order_id="order-address-sticky-2",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="ukrposhta",
            delivery_city="Кривий Ріг",
            delivery_address="вул Гагаріна 12",
        )

        response = engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="відділення 134",
            )
        )

        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "134")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertIsNone(response.state.delivery_address)


if __name__ == "__main__":
    unittest.main()

