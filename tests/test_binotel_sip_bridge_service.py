import json
import tempfile
import unittest
from pathlib import Path

from app.config import Settings
from app.models import (
    BinotelSipBridgeBootstrapRequest,
    BinotelSipBridgeEventRequest,
    BinotelSipBridgeSessionReplyRequest,
    ConversationStartRequest,
    CustomerContext,
    ProductContext,
)
from app.services.binotel_call_store import BinotelCallStore
from app.services.binotel_sip_bridge_service import BinotelSipBridgeService
from app.services.binotel_sip_bridge_session_store import BinotelSipBridgeSessionStore
from app.services.conversation_store import ConversationStore
from app.services.dialogue_engine import DialogueEngine


class BinotelSipBridgeServiceTests(unittest.TestCase):
    def test_runtime_config_uses_aliases_and_internal_number_fallback(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelSipBridgeService(
                Settings(
                    BINOTEL_SIP_LINE_NUMBER="1000",
                    binotel_sip_host="45.91.130.59",
                    binotel_sip_domain="sip9.binotel.com",
                    binotel_sip_username="bot",
                    binotel_sip_password="secret",
                    binotel_sip_server_country="UA",
                    binotel_sip_server_ip="185.203.116.12",
                    BINOTEL_RTP_PORT_START=10000,
                    BINOTEL_RTP_PORT_END=20000,
                    binotel_webhook_base_url="https://voice.example.com",
                ),
                ConversationStore(Path(tmp_dir) / "conversations"),
                BinotelCallStore(Path(tmp_dir) / "call_tracking"),
                DialogueEngine(Settings()),
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            config = service.runtime_config()

            self.assertTrue(config.ready)
            self.assertEqual(config.line_number, "1000")
            self.assertEqual(config.internal_number, "1000")
            self.assertEqual(config.rtp_port_range, "10000-20000")
            self.assertIn("/api/binotel/sip-bridge/bootstrap", config.api_urls["bootstrap_url"])

    def test_bootstrap_session_uses_order_context_and_tracks_general_call_id(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                binotel_sip_line="1000",
                binotel_internal_number="1000",
                binotel_webhook_base_url="https://voice.example.com",
                deepgram_model="nova-3",
                elevenlabs_default_voice_id="voice-123",
            )
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            start_request = ConversationStartRequest(
                order_id="order-101",
                language="uk",
                customer=CustomerContext(name="Ірина", phone="+380931660713"),
                product=ProductContext(name="Тример", description="Опис", price_uah=799),
            )
            conversation_store.save_imported_context(start_request, campaign_id="campaign-1")
            call_store = BinotelCallStore(Path(tmp_dir) / "call_tracking")
            service = BinotelSipBridgeService(
                settings,
                conversation_store,
                call_store,
                DialogueEngine(Settings()),
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            response = service.bootstrap_session(
                BinotelSipBridgeBootstrapRequest(
                    order_id="order-101",
                    general_call_id="gc-101",
                    external_number="+380931660713",
                )
            )

            self.assertEqual(response.order_id, "order-101")
            self.assertEqual(response.session_id, "sip-gc-101")
            self.assertEqual(response.line_number, "1000")
            self.assertEqual(response.formatted_phone, "0931660713")
            self.assertEqual(response.conversation_start.state.order_id, "order-101")
            self.assertTrue(response.api_urls["session_reply_url"].endswith("/api/binotel/sip-bridge/session-reply"))
            self.assertEqual(response.speech_config["tts_voice_profile"], "stable")
            self.assertEqual(response.speech_config["stt_provider"], "deepgram")
            tracked = call_store.get_call("gc-101")
            assert tracked is not None
            self.assertEqual(tracked["order_id"], "order-101")

            reply = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=response.session_id,
                    user_message="Так, актуально",
                )
            )
            self.assertEqual(reply.order_id, "order-101")
            self.assertEqual(reply.suggested_action, "confirm_order")
            self.assertEqual(reply.language, "uk")
            self.assertEqual(reply.speech_config["tts_voice_profile"], "natural")
            self.assertEqual(reply.speech_config["stt_provider"], "deepgram")

    def test_bootstrap_session_uses_configured_stt_provider_in_speech_config(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                binotel_sip_line="1000",
                binotel_internal_number="1000",
                binotel_webhook_base_url="https://voice.example.com",
                stt_provider="elevenlabs_realtime",
                elevenlabs_stt_model="scribe_v2_realtime",
                elevenlabs_default_voice_id="voice-123",
            )
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            start_request = ConversationStartRequest(
                order_id="order-111",
                language="uk",
                customer=CustomerContext(name="Ірина", phone="+380931660713"),
                product=ProductContext(name="Тример", description="Опис", price_uah=799),
            )
            conversation_store.save_imported_context(start_request, campaign_id="campaign-11")
            service = BinotelSipBridgeService(
                settings,
                conversation_store,
                BinotelCallStore(Path(tmp_dir) / "call_tracking"),
                DialogueEngine(Settings()),
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            response = service.bootstrap_session(
                BinotelSipBridgeBootstrapRequest(
                    order_id="order-111",
                    general_call_id="gc-111",
                    external_number="+380931660713",
                )
            )

            self.assertEqual(response.speech_config["stt_provider"], "elevenlabs_realtime")
            self.assertEqual(response.speech_config["stt_model"], "scribe_v2_realtime")

    def test_save_runtime_event_persists_payload(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelSipBridgeService(
                Settings(),
                ConversationStore(Path(tmp_dir) / "conversations"),
                BinotelCallStore(Path(tmp_dir) / "call_tracking"),
                DialogueEngine(Settings()),
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            response = service.save_runtime_event(
                BinotelSipBridgeEventRequest(
                    event_type="media-connected",
                    session_id="session-1",
                    general_call_id="gc-101",
                    payload={"codec": "G711A"},
                )
            )

            self.assertTrue(response.ok)
            saved = json.loads(Path(response.saved_to).read_text(encoding="utf-8"))
            self.assertEqual(saved["event_type"], "media-connected")
            self.assertEqual(saved["payload"]["codec"], "G711A")

    def test_continue_session_full_path_survives_openai_quota_errors(self):
        class FailingClient:
            def generate_text(self, **kwargs):
                raise RuntimeError("insufficient_quota")

        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                binotel_sip_line="1000",
                binotel_internal_number="1000",
                binotel_webhook_base_url="https://voice.example.com",
                deepgram_model="nova-3",
                elevenlabs_default_voice_id="voice-123",
            )
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            start_request = ConversationStartRequest(
                order_id="order-202",
                language="uk",
                customer=CustomerContext(name="Ірина", phone="+380931660713"),
                product=ProductContext(
                    name="Фен AirStyle Basic",
                    description="Базова модель",
                    price_uah=1999,
                    improved_model_name="AirStyle Pro",
                    improved_model_description="має потужніший мотор і кращу укладку",
                    improved_model_price_uah=2499,
                ),
            )
            conversation_store.save_imported_context(start_request, campaign_id="campaign-2")
            engine = DialogueEngine(Settings(openai_api_key="fake-key"))
            engine.client = FailingClient()
            service = BinotelSipBridgeService(
                settings,
                conversation_store,
                BinotelCallStore(Path(tmp_dir) / "call_tracking"),
                engine,
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            bootstrap = service.bootstrap_session(
                BinotelSipBridgeBootstrapRequest(
                    order_id="order-202",
                    general_call_id="gc-202",
                    external_number="+380931660713",
                )
            )

            turn1 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Так, актуально",
                )
            )
            turn2 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Нова пошта, Львів, поштомат 245",
                )
            )
            turn3 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Так, все вірно",
                )
            )
            turn4 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Що ще є по цій моделі?",
                )
            )

            self.assertEqual(turn1.suggested_action, "confirm_order")
            self.assertEqual(turn2.suggested_action, "review_delivery_details")
            self.assertIn("поштомат 245", turn2.reply)
            self.assertEqual(turn3.suggested_action, "confirm_delivery:nova_poshta")
            self.assertIn("AirStyle Pro", turn3.reply)
            self.assertEqual(turn3.speech_config["tts_voice_profile"], "sales-soft")
            self.assertEqual(turn4.suggested_action, "explain_upsell")
            self.assertIn("AirStyle Pro", turn4.reply)

    def test_continue_session_full_path_with_llm_provider_none(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                binotel_sip_line="1000",
                binotel_internal_number="1000",
                binotel_webhook_base_url="https://voice.example.com",
                deepgram_model="nova-3",
                elevenlabs_default_voice_id="voice-123",
            )
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            start_request = ConversationStartRequest(
                order_id="order-303",
                language="uk",
                customer=CustomerContext(name="Ірина", phone="+380931660713"),
                product=ProductContext(
                    name="Фен AirStyle Basic",
                    description="Базова модель",
                    price_uah=1999,
                    improved_model_name="AirStyle Pro",
                    improved_model_description="має потужніший мотор і кращу укладку",
                    improved_model_price_uah=2499,
                ),
            )
            conversation_store.save_imported_context(start_request, campaign_id="campaign-3")
            engine = DialogueEngine(Settings(llm_provider="none", openai_api_key=None))
            service = BinotelSipBridgeService(
                settings,
                conversation_store,
                BinotelCallStore(Path(tmp_dir) / "call_tracking"),
                engine,
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            bootstrap = service.bootstrap_session(
                BinotelSipBridgeBootstrapRequest(
                    order_id="order-303",
                    general_call_id="gc-303",
                    external_number="+380931660713",
                )
            )

            turn1 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Так, актуально",
                )
            )
            turn2 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Нова пошта, Львів, поштомат 245",
                )
            )
            turn3 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Так, все вірно",
                )
            )
            turn4 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Що ще є по цій моделі?",
                )
            )

            self.assertEqual(turn1.suggested_action, "confirm_order")
            self.assertEqual(turn1.speech_config["tts_voice_profile"], "natural")
            self.assertEqual(turn2.suggested_action, "review_delivery_details")
            self.assertEqual(turn3.suggested_action, "confirm_delivery:nova_poshta")
            self.assertEqual(turn3.speech_config["tts_voice_profile"], "sales-soft")
            self.assertEqual(turn4.suggested_action, "explain_upsell")
            self.assertIn("AirStyle Pro", turn4.reply)

    def test_fast_voice_policy_bypasses_sync_llm_for_live_sip_path(self):
        class ExplodingClient:
            def generate_text(self, **kwargs):
                raise AssertionError("LLM should be bypassed for fast voice live path")

        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                binotel_sip_line="1000",
                binotel_internal_number="1000",
                binotel_webhook_base_url="https://voice.example.com",
                deepgram_model="nova-3",
                elevenlabs_default_voice_id="voice-123",
                fast_voice_policy=True,
            )
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            start_request = ConversationStartRequest(
                order_id="order-fast-voice-1",
                language="uk",
                customer=CustomerContext(name="Ірина", phone="+380931660713"),
                product=ProductContext(
                    name="Фен AirStyle Basic",
                    description="Базова модель",
                    price_uah=1999,
                    improved_model_name="AirStyle Pro",
                    improved_model_description="має потужніший мотор і кращу укладку",
                    improved_model_price_uah=2499,
                ),
            )
            conversation_store.save_imported_context(start_request, campaign_id="campaign-fast-voice")
            engine = DialogueEngine(Settings(openai_api_key="fake-key", fast_voice_policy=True))
            engine.client = ExplodingClient()
            service = BinotelSipBridgeService(
                settings,
                conversation_store,
                BinotelCallStore(Path(tmp_dir) / "call_tracking"),
                engine,
                Path(tmp_dir) / "events",
                BinotelSipBridgeSessionStore(Path(tmp_dir) / "sessions"),
            )

            bootstrap = service.bootstrap_session(
                BinotelSipBridgeBootstrapRequest(
                    order_id="order-fast-voice-1",
                    general_call_id="gc-fast-voice-1",
                    external_number="+380931660713",
                )
            )
            self.assertEqual(bootstrap.metadata["fast_voice_policy"], "true")
            self.assertEqual(bootstrap.metadata["runtime_channel"], "sip_live")

            turn1 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Так, актуально",
                )
            )
            turn2 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Нова пошта, Львів, поштомат 245",
                )
            )
            turn3 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Так, все вірно",
                )
            )
            turn4 = service.continue_session(
                BinotelSipBridgeSessionReplyRequest(
                    session_id=bootstrap.session_id,
                    user_message="Що ще є по цій моделі?",
                )
            )

            self.assertEqual(turn1.suggested_action, "confirm_order")
            self.assertEqual(turn2.suggested_action, "review_delivery_details")
            self.assertIn("поштомат 245", turn2.reply)
            self.assertEqual(turn3.suggested_action, "confirm_delivery:nova_poshta")
            self.assertEqual(turn3.speech_config["tts_voice_profile"], "sales-soft")
            self.assertEqual(turn4.suggested_action, "explain_upsell")
            self.assertEqual(turn4.metadata["fast_voice_policy"], "true")


if __name__ == "__main__":
    unittest.main()
