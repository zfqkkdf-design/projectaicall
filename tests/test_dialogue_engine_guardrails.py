import unittest

from app.config import Settings
from app.models import ConversationReplyRequest, ConversationState, CustomerContext, DialogueStage, ProductContext
from app.services.dialogue_engine import DialogueEngine
from app.text_normalizer import normalize_tts_text


class DialogueEngineGuardrailsTests(unittest.TestCase):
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

    def test_short_ambiguous_yes_does_not_confirm_order(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-1",
                language="ru",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Так, грустно.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertFalse(response.state.order_confirmed)

    def test_listening_phrase_does_not_confirm_order(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-2",
                language="uk",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Так, я вас слухав.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertFalse(response.state.order_confirmed)
        self.assertIn("замовлення", response.reply.lower())
        self.assertNotIn("базова модель", response.reply.lower())

    def test_listening_phrase_reanchors_order_briefly(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-2a",
                language="ru",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Да, я вас слушаю.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)
        self.assertIn("достав", response.reply.lower())

    def test_availability_ack_reanchors_order_briefly(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-2b",
                language="uk",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Це зручно.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertIn("замовлення", response.reply.lower())
        self.assertNotIn("базова модель", response.reply.lower())
        self.assertIn("чудово", response.reply.lower())

    def test_short_yes_after_reanchor_confirms_order(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-2b-followup",
                language="uk",
                stage=DialogueStage.ORDER_CONFIRMATION,
                transcript=[
                    "assistant: Доброго дня, це інтернет-магазин. Підкажіть, будь ласка, можете зараз коротко підтвердити замовлення на Фен AirStyle Basic?",
                    "user: Да, я вас слушаю.",
                    "assistant: Чудово. Підкажіть, будь ласка, замовлення на Фен AirStyle Basic ще актуальне?",
                ],
            ),
            customer=self.customer,
            product=self.product,
            user_message="Так.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)

    def test_presence_check_reanchors_order_briefly(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-2c",
                language="ru",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Вы тут?",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertIn("заказ", response.reply.lower())
        self.assertNotIn("базовая модель", response.reply.lower())
        self.assertIn("я вас слышу", response.reply.lower())

    def test_hearing_issue_reanchors_order_briefly(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-2d",
                language="ru",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Я вас плохо слышу.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "clarify_order")
        self.assertIn("заказ", response.reply.lower())
        self.assertIn("я вас слышу", response.reply.lower())

    def test_start_conversation_does_not_preconfirm_delivery_details(self) -> None:
        from app.models import ConversationStartRequest

        response = self.engine.start_conversation(
            ConversationStartRequest(
                order_id="order-3",
                language="uk",
                customer=self.customer,
                product=self.product,
            )
        )

        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_method)
        self.assertIsNone(response.state.delivery_branch)

    def test_ukrposhta_method_is_committed_without_extra_confirmation(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-ukrposhta-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Укрпошта.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertNotEqual(response.suggested_action, "confirm_delivery_method:ukrposhta")

    def test_delivery_confirmation_rejection_can_switch_branch_to_pickup_machine(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-correction-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="13",
                delivery_point_type="branch",
                delivery_confirmation_pending=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Ні, краще поштомат 64268.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertFalse(response.state.delivery_confirmation_pending)

    def test_delivery_city_change_clears_branch_when_branch_not_repeated(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-city-correction-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Львів",
                delivery_branch="15",
                delivery_point_type="branch",
                delivery_confirmation_pending=False,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Київ",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_address)

    def test_ukrposhta_address_accumulates_house_number(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-ukrposhta-address-accum-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="ukrposhta",
                delivery_city="Київ",
                delivery_address="вулиця Січових Стрільців",
            ),
            customer=self.customer,
            product=self.product,
            user_message="будинок 10",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "ukrposhta")
        self.assertIn("вулиця", (response.state.delivery_address or "").lower())
        self.assertIn("10", (response.state.delivery_address or ""))
        self.assertFalse(response.state.delivery_confirmed)
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_point_type)

    def test_kryvyi_roh_is_normalized_and_pickup_machine_correction_is_not_lost(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-correction-2",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Кривий Рог.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.state.delivery_city, "Кривий Ріг")

        correction_request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-correction-2",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="13",
                delivery_point_type="branch",
                delivery_confirmation_pending=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Ні, краще не відділення, а поштомат.",
        )

        correction_response = self.engine.continue_conversation(correction_request)

        self.assertTrue(correction_response.suggested_action.startswith("ask_pickup_machine_number_full:"))
        self.assertEqual(correction_response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(correction_response.state.delivery_branch)
        self.assertIn("номер", correction_response.reply.lower())
        self.assertIn("поштомат", correction_response.reply.lower())

    def test_delivery_service_question_does_not_break_stage_and_returns_to_capture(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-service-question-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Скільки днів доставка?",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "explain_delivery_options")
        self.assertEqual(response.state.stage, DialogueStage.DELIVERY)
        self.assertFalse(response.state.delivery_confirmed)
        self.assertEqual(response.state.delivery_method, "nova_poshta")

        followup = ConversationReplyRequest(
            state=response.state,
            customer=self.customer,
            product=self.product,
            user_message="Кривий Ріг, поштомат 64268.",
        )

        followup_response = self.engine.continue_conversation(followup)

        self.assertIn(
            followup_response.suggested_action,
            {"review_delivery_details", "confirm_pickup_machine_number:64268"},
        )
        self.assertEqual(followup_response.state.delivery_city, "Кривий Ріг")

    def test_delivery_repeated_city_does_not_reset_capture_or_ask_city_again(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-repeat-city-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Кривий Ріг.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertIn("номер", response.reply.lower())
        self.assertNotIn("місто", response.reply.lower())

    def test_delivery_rejection_without_correction_prompts_for_correction_without_wiping_state(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-reject-no-correction-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="13",
                delivery_point_type="branch",
                delivery_confirmation_pending=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Ні, не так.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery_correction")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertEqual(response.state.delivery_branch, "13")
        self.assertEqual(response.state.delivery_point_type, "branch")
        self.assertFalse(response.state.delivery_confirmed)

    def test_delivery_customer_changes_mind_twice_about_method(self) -> None:
        first = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-mind-change-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Нова пошта.",
        )
        first_response = self.engine.continue_conversation(first)
        self.assertEqual(first_response.state.delivery_method, "nova_poshta")

        second = ConversationReplyRequest(
            state=first_response.state,
            customer=self.customer,
            product=self.product,
            user_message="Ні, краще Укрпошта.",
        )
        second_response = self.engine.continue_conversation(second)
        self.assertEqual(second_response.state.delivery_method, "ukrposhta")

        third = ConversationReplyRequest(
            state=second_response.state,
            customer=self.customer,
            product=self.product,
            user_message="Ні, все ж Нова пошта.",
        )
        third_response = self.engine.continue_conversation(third)
        self.assertEqual(third_response.state.delivery_method, "nova_poshta")

    def test_three_turn_correction_chain_to_pickup_machine_is_not_blocked(self) -> None:
        base_state = ConversationState(
            order_id="order-delivery-correction-chain-1",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="13",
            delivery_point_type="branch",
            delivery_confirmation_pending=True,
            transcript=[
                "assistant: Звірю доставку: Нова пошта (Кривий Ріг), відділення 13. Все правильно?",
            ],
        )
        first = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=base_state,
                customer=self.customer,
                product=self.product,
                user_message="Ні, краще поштомат.",
            )
        )
        self.assertTrue(first.suggested_action.startswith("ask_pickup_machine_number_full:"))
        self.assertEqual(first.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(first.state.delivery_branch)
        self.assertFalse(first.state.delivery_confirmation_pending)

        second = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=first.state,
                customer=self.customer,
                product=self.product,
                user_message="64268",
            )
        )
        self.assertEqual(second.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(second.state.delivery_point_type, "pickup_machine")
        self.assertEqual(second.state.delivery_branch, "64268")

        third = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=second.state,
                customer=self.customer,
                product=self.product,
                user_message="Так.",
            )
        )
        self.assertEqual(third.suggested_action, "set_pickup_machine_number:64268")
        self.assertEqual(third.state.delivery_point_type, "pickup_machine")
        self.assertEqual(third.state.delivery_branch, "64268")
        self.assertTrue(third.state.delivery_confirmation_pending)

    def test_negative_then_service_question_then_correction_is_applied(self) -> None:
        base_state = ConversationState(
            order_id="order-delivery-correction-chain-2",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="13",
            delivery_point_type="branch",
            delivery_confirmation_pending=True,
            transcript=[
                "assistant: Звірю доставку: Нова пошта (Кривий Ріг), відділення 13. Все правильно?",
            ],
        )
        first = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=base_state,
                customer=self.customer,
                product=self.product,
                user_message="Ні, не так.",
            )
        )
        self.assertEqual(first.suggested_action, "ask_delivery_correction")
        self.assertEqual(first.state.stage, DialogueStage.DELIVERY)
        self.assertTrue(first.state.delivery_details_uncertain)
        self.assertEqual(first.state.delivery_city, "Кривий Ріг")
        self.assertEqual(first.state.delivery_branch, "13")

        second = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=first.state,
                customer=self.customer,
                product=self.product,
                user_message="Скільки днів доставка?",
            )
        )
        self.assertEqual(second.suggested_action, "explain_delivery_options")
        self.assertEqual(second.state.stage, DialogueStage.DELIVERY)
        self.assertTrue(second.state.delivery_details_uncertain)
        self.assertEqual(second.state.delivery_city, "Кривий Ріг")

        third = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=second.state,
                customer=self.customer,
                product=self.product,
                user_message="Поштомат 64268.",
            )
        )
        self.assertIn(third.suggested_action, {"review_delivery_details", "confirm_pickup_machine_number:64268"})
        self.assertEqual(third.state.delivery_point_type, "pickup_machine")
        self.assertEqual(third.state.delivery_branch, "64268")

    def test_upsell_service_question_about_delivery_does_not_break_stage(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-upsell-service-question-1",
                language="uk",
                stage=DialogueStage.UPSELL,
                order_confirmed=True,
                delivery_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="15",
                delivery_point_type="branch",
                upsell_offered=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Скільки днів доставка?",
        )

        response = self.engine.continue_conversation(request)

        self.assertIn(response.suggested_action, {"explain_upsell", "explain_upsell_short"})
        self.assertEqual(response.state.stage, DialogueStage.UPSELL)
        self.assertTrue(response.state.delivery_confirmed)
        self.assertIn("достав", response.reply.lower())

    def test_repeating_city_after_delivery_confirmed_does_not_reopen_delivery_capture(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-upsell-repeat-city-1",
                language="uk",
                stage=DialogueStage.UPSELL,
                order_confirmed=True,
                delivery_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="15",
                delivery_point_type="branch",
                upsell_offered=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Кривий Ріг.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.state.stage, DialogueStage.UPSELL)
        self.assertTrue(response.state.delivery_confirmed)
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertFalse(response.state.delivery_confirmation_pending)

    def test_positive_price_question_does_not_auto_confirm_order(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-4",
                language="ru",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Да, сколько стоит?",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "answer_order_question")
        self.assertFalse(response.state.order_confirmed)

    def test_fuzzy_actuality_confirmation_is_treated_as_explicit(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-4a",
                language="uk",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Так, атонно.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertTrue(response.state.order_confirmed)
        self.assertIn("нова пошта", response.reply.lower())

    def test_delivery_confirmation_requires_explicit_confirmation(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-5",
                language="ru",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="13",
                delivery_confirmation_pending=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Да",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertFalse(response.state.delivery_confirmed)

    def test_delivery_turn_freshness_gate_ignores_older_partial_delivery_chunk(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-freshness-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Київ",
                delivery_branch="15",
                delivery_confirmation_pending=True,
                transcript=[
                    "assistant: Підкажіть, будь ласка, місто і номер відділення або поштомата.",
                    "user: Київ 15",
                    "assistant: Правильно? Нова пошта, Київ, відділення 15.",
                ],
            ),
            customer=self.customer,
            product=self.product,
            user_message="Київ",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "15")

    def test_unknown_short_city_noise_is_rejected(self) -> None:
        self.assertIsNone(self.engine._normalize_city_name("Триурок"))

    def test_known_city_alias_is_preserved(self) -> None:
        self.assertEqual(self.engine._normalize_city_name("кривой рог"), "Кривий Ріг")

    def test_fuzzy_city_candidate_prompts_short_confirmation(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-city-fuzzy-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Ревий ріг.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_delivery_city:Кривий Ріг")
        self.assertEqual(response.reply, "Правильно почула: Кривий Ріг?")
        self.assertIsNone(response.state.delivery_city)

    def test_fuzzy_city_confirmation_accepts_short_yes_and_moves_to_branch(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-city-fuzzy-2",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                transcript=[
                    "assistant: Підкажіть, будь ласка, місто і номер відділення або поштомата.",
                    "user: Ревий ріг.",
                    "assistant: Правильно почула: Кривий Ріг?",
                ],
            ),
            customer=self.customer,
            product=self.product,
            user_message="Так.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "set_delivery_city:Кривий Ріг")
        self.assertEqual(response.state.delivery_city, "Кривий Ріг")
        self.assertIn("поштомат", response.reply.lower())

    def test_unknown_explicit_settlement_is_extracted_from_delivery_phrase(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-settlement-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="смт Гостомель, поштомат 138",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_pickup_machine_number_full:138")
        self.assertEqual(response.state.delivery_city, "смт Гостомель")
        self.assertEqual(response.state.delivery_branch, "138")

    def test_unknown_city_is_extracted_only_in_branch_context(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-settlement-2",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Сергіївка, друге відділення",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_city, "Сергіївка")
        self.assertEqual(response.state.delivery_branch, "2")

    def test_delivery_city_capture_does_not_turn_actuality_into_unknown_settlement(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-settlement-3",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Актуально",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)

    def test_delivery_city_capture_does_not_turn_greeting_fragment_into_unknown_settlement(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-settlement-3b",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Добрый",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)

    def test_unknown_single_word_settlement_is_not_captured_before_delivery_method(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-settlement-4",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method=None,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Іванівка",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertIsNone(response.state.delivery_method)
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)

    def test_unknown_settlement_correction_updates_city_during_delivery_confirmation_review(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-settlement-4b",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="село Сергіївна",
                delivery_branch="44",
                delivery_confirmation_pending=True,
            ),
            customer=self.customer,
            product=self.product,
            user_message="село Сергіївка",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "село Сергіївка")
        self.assertEqual(response.state.delivery_branch, "44")
        self.assertIn("село Сергіївка", response.reply)

    def test_dirty_delivery_turn_does_not_pollute_state_before_carrier_selection(self) -> None:
        state = ConversationState(
            order_id="order-settlement-5",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method=None,
        )

        dirty_response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=state,
                customer=self.customer,
                product=self.product,
                user_message="Опашка",
            )
        )

        self.assertEqual(dirty_response.suggested_action, "ask_delivery")
        self.assertIsNone(dirty_response.state.delivery_method)
        self.assertIsNone(dirty_response.state.delivery_city)
        self.assertIsNone(dirty_response.state.delivery_branch)

        clean_response = self.engine.continue_conversation(
            ConversationReplyRequest(
                state=dirty_response.state,
                customer=self.customer,
                product=self.product,
                user_message="Нова пошта",
            )
        )

        self.assertEqual(clean_response.suggested_action, "ask_delivery")
        self.assertEqual(clean_response.state.delivery_method, "nova_poshta")
        self.assertIsNone(clean_response.state.delivery_city)
        self.assertIsNone(clean_response.state.delivery_branch)
        self.assertIn("Нова пошта", clean_response.reply)

    def test_fuzzy_nova_poshta_does_not_hard_reject_or_commit_garbage(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-fuzzy-np-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method=None,
            ),
            customer=self.customer,
            product=self.product,
            user_message="нова пошдпа",
        )

        response = self.engine.continue_conversation(request)

        self.assertIn(response.state.delivery_method, {None, "nova_poshta"})
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_address)
        self.assertNotIn("зафіксувала (", response.reply.lower())

    def test_garbage_token_does_not_commit_delivery_city_after_carrier_selected(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-garbage-city-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city=None,
                delivery_branch=None,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Ромааа",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertIsNone(response.state.delivery_city)
        self.assertIsNone(response.state.delivery_branch)
        self.assertIsNone(response.state.delivery_address)
        self.assertNotIn("зафіксувала (", response.reply.lower())

    def test_clear_delivery_entities_are_committed(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-clear-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
            ),
            customer=self.customer,
            product=self.product,
            user_message="Київ, відділення 15, 4564",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "review_delivery_details")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_city, "Київ")
        self.assertEqual(response.state.delivery_branch, "15")

    def test_pickup_machine_number_does_not_invent_city(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-postomat-nocity-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city=None,
                delivery_branch=None,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Поштомат 64268",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_pickup_machine_number:64268")
        self.assertEqual(response.state.delivery_method, "nova_poshta")
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertEqual(response.state.delivery_point_type, "pickup_machine")
        self.assertIsNone(response.state.delivery_city)
        self.assertNotIn("крив", response.reply.lower())

    def test_repeated_city_is_deduped_during_delivery_capture(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-dedupe-city-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                transcript=[
                    "assistant: Підкажіть, будь ласка, номер відділення або поштомата.",
                ],
            ),
            customer=self.customer,
            product=self.product,
            user_message="Кривий Ріг.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "ask_delivery")
        self.assertNotIn("крив", response.reply.lower())
        self.assertIn("номер", response.reply.lower())

    def test_duplicate_pickup_machine_digits_do_not_reopen_delivery_review(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-delivery-dedupe-pickup-1",
                language="uk",
                stage=DialogueStage.DELIVERY,
                order_confirmed=True,
                delivery_method="nova_poshta",
                delivery_city="Кривий Ріг",
                delivery_branch="64268",
                delivery_point_type="pickup_machine",
                delivery_confirmation_pending=True,
                transcript=[
                    "assistant: Звірю доставку: Нова пошта (Кривий Ріг), поштомат 64268. Все правильно?",
                ],
            ),
            customer=self.customer,
            product=self.product,
            user_message="268",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "await_delivery_confirmation")
        self.assertTrue(response.state.delivery_confirmation_pending)
        self.assertEqual(response.state.delivery_branch, "64268")
        self.assertIn("так", response.reply.lower())
        self.assertIn("ні", response.reply.lower())

    def test_pending_delivery_review_confirmation_phrases_commit_delivery(self) -> None:
        base_state = ConversationState(
            order_id="order-delivery-confirm-loop-breaker-1",
            language="uk",
            stage=DialogueStage.DELIVERY,
            order_confirmed=True,
            delivery_method="nova_poshta",
            delivery_city="Кривий Ріг",
            delivery_branch="64268",
            delivery_point_type="pickup_machine",
            delivery_confirmation_pending=True,
            delivery_details_uncertain=False,
            transcript=[
                "assistant: Звірю доставку: Нова пошта (Кривий Ріг), поштомат 64268. Все правильно?",
            ],
        )
        for message in ("Все правильно.", "Так, усе правильно.", "Так."):
            request = ConversationReplyRequest(
                state=base_state.model_copy(deep=True),
                customer=self.customer,
                product=self.product,
                user_message=message,
            )
            response = self.engine.continue_conversation(request)
            self.assertEqual(response.suggested_action, "confirm_delivery:nova_poshta")
            self.assertTrue(response.state.delivery_confirmed)
            self.assertFalse(response.state.delivery_confirmation_pending)
            self.assertEqual(response.state.stage.value, "upsell")

    def test_repeated_clarify_order_becomes_shorter(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-6",
                language="ru",
                stage=DialogueStage.ORDER_CONFIRMATION,
                transcript=[
                    "assistant: Добрый день. Звоню по вашему заказу.",
                    "user: Да.",
                    "assistant: Подскажите, пожалуйста, заказ ещё актуален?",
                ],
            ),
            customer=self.customer,
            product=self.product,
            user_message="Да.",
        )

        response = self.engine.continue_conversation(request)

        self.assertEqual(response.suggested_action, "confirm_order")
        self.assertIn("достав", response.reply.lower())
        self.assertNotIn("добрый день", response.reply.lower())

    def test_prompt_customer_context_hides_delivery_until_confirmed(self) -> None:
        request = ConversationReplyRequest(
            state=ConversationState(
                order_id="order-7",
                language="uk",
                stage=DialogueStage.ORDER_CONFIRMATION,
            ),
            customer=self.customer,
            product=self.product,
            user_message="Слухаю",
        )

        prompt_customer = self.engine._customer_context_for_prompt(request)

        self.assertIsNone(prompt_customer["city"])
        self.assertIsNone(prompt_customer["delivery_method"])
        self.assertIsNone(prompt_customer["delivery_branch"])

    def test_tts_normalizer_stabilizes_brand_words(self) -> None:
        normalized = normalize_tts_text("AI бот по AirStyle Pro и AirStyle Basic", "ru")
        self.assertIn("ей-ай", normalized.lower())
        self.assertIn("ЕйрСтайл", normalized)
        self.assertIn("Бейсік", normalized)
        self.assertIn("Про", normalized)


if __name__ == "__main__":
    unittest.main()
