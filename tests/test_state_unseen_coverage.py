import unittest

from app.config import Settings
from app.models import ConversationState, DialogueStage
from app.services.dialogue_engine import DialogueEngine


class StateUnseenCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = DialogueEngine(Settings(llm_provider="none", openai_api_key=None, anthropic_api_key=None))

    def test_repeated_same_fact_three_times_is_idempotent(self) -> None:
        state = ConversationState(order_id="u-001", language="uk", stage=DialogueStage.DELIVERY, order_confirmed=True)
        update = {"delivery_city": "Київ", "delivery_method": "nova_poshta"}
        for _ in range(3):
            state = self.engine._advance_state(state, "Київ", "ask_delivery", update)
        self.assertEqual(state.delivery_city, "Київ")
        self.assertEqual(state.delivery_method, "nova_poshta")
        self.assertFalse(state.delivery_confirmed)

    def test_contradictory_adjacent_updates_are_allowed_before_delivery_confirm(self) -> None:
        state = ConversationState(order_id="u-002", language="uk", stage=DialogueStage.DELIVERY, order_confirmed=True)
        state = self.engine._advance_state(state, "Київ", "ask_delivery", {"delivery_city": "Київ"})
        state = self.engine._advance_state(state, "Львів", "ask_delivery", {"delivery_city": "Львів"})
        self.assertEqual(state.delivery_city, "Львів")
        self.assertFalse(state.delivery_confirmed)

    def test_contradictory_delivery_updates_are_ignored_after_delivery_confirm(self) -> None:
        state = ConversationState(
            order_id="u-003",
            language="uk",
            stage=DialogueStage.UPSELL,
            order_confirmed=True,
            delivery_confirmed=True,
            delivery_method="ukrposhta",
            delivery_city="Тернопіль",
            delivery_address="вул. Шевченка 1",
        )
        updated = self.engine._advance_state(
            state,
            "Львів",
            "ask_delivery",
            {"delivery_city": "Львів", "delivery_address": "вул. Городоцька 2"},
        )
        self.assertTrue(updated.delivery_confirmed)
        self.assertEqual(updated.delivery_city, "Тернопіль")
        self.assertEqual(updated.delivery_address, "вул. Шевченка 1")


if __name__ == "__main__":
    unittest.main()
