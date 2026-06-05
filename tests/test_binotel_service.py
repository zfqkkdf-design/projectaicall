import json
import tempfile
import unittest
from pathlib import Path

from app.config import Settings
from app.models import ConversationStartRequest, CustomerContext, ProductContext
from app.services.binotel_call_store import BinotelCallStore
from app.services.binotel_service import BinotelService
from app.services.conversation_store import ConversationStore


class BinotelServiceTests(unittest.TestCase):
    def test_build_webhook_urls_uses_trimmed_base_url(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
                Settings(binotel_webhook_base_url="https://voice.example.com/"),
                Path(tmp_dir),
            )

            urls = service.build_webhook_urls()

            self.assertEqual(urls.push_url, "https://voice.example.com/api/binotel/webhooks/push")
            self.assertEqual(
                urls.call_settings_url,
                "https://voice.example.com/api/binotel/webhooks/call-settings",
            )
            self.assertEqual(
                urls.call_completed_url,
                "https://voice.example.com/api/binotel/webhooks/call-completed",
            )

    def test_integration_status_reflects_credentials_and_urls(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
                Settings(
                    binotel_api_key="key",
                    binotel_api_secret="secret",
                    binotel_webhook_base_url="https://voice.example.com",
                ),
                Path(tmp_dir),
            )

            status = service.integration_status()

            self.assertTrue(status.api_credentials_configured)
            self.assertTrue(status.webhook_base_url_configured)
            self.assertIsNotNone(status.webhook_urls)
            assert status.webhook_urls is not None
            self.assertEqual(
                status.webhook_urls.call_completed_url,
                "https://voice.example.com/api/binotel/webhooks/call-completed",
            )

    def test_save_webhook_event_extracts_basic_call_summary(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
                Settings(),
                Path(tmp_dir) / "webhooks",
                call_result_log_dir=Path(tmp_dir) / "call_results",
                order_status_log_dir=Path(tmp_dir) / "order_statuses",
            )

            result = service.save_webhook_event(
                event_type="call-completed",
                payload={
                    "callDetails": {
                        "generalCallID": "gc-123",
                        "externalNumber": "0931660713",
                        "disposition": "ANSWERED",
                    }
                },
                headers={"content-type": "application/json"},
            )

            self.assertTrue(result.ok)
            self.assertEqual(result.general_call_id, "gc-123")
            self.assertEqual(result.external_number, "0931660713")
            self.assertEqual(result.disposition, "ANSWERED")
            self.assertEqual(result.call_outcome, "answered")
            self.assertIsNotNone(result.call_result_saved_to)

            saved_path = Path(result.saved_to)
            self.assertTrue(saved_path.exists())
            payload = json.loads(saved_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["summary"]["general_call_id"], "gc-123")
            assert result.call_result_saved_to is not None
            self.assertTrue(Path(result.call_result_saved_to).exists())

    def test_save_webhook_event_matches_conversation_logs_by_phone(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            webhook_dir = Path(tmp_dir) / "webhooks"
            order_status_dir = Path(tmp_dir) / "order_statuses"
            conversation_dir = Path(tmp_dir) / "conversations"
            conversation_dir.mkdir(parents=True, exist_ok=True)
            (conversation_dir / "order-777.jsonl").write_text(
                json.dumps(
                    {
                        "event": "conversation_start",
                        "request": {
                            "customer": {
                                "phone": "+38 (093) 166-07-13",
                            }
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            service = BinotelService(
                Settings(),
                webhook_dir,
                order_status_log_dir=order_status_dir,
                conversation_log_dir=conversation_dir,
            )

            result = service.save_webhook_event(
                event_type="call-completed",
                payload={
                    "callDetails": {
                        "generalCallID": "gc-999",
                        "externalNumber": "0931660713",
                    }
                },
            )

            self.assertEqual(result.matched_order_ids, ["order-777"])
            self.assertEqual(len(result.order_status_saved_to), 1)
            order_status_path = Path(result.order_status_saved_to[0])
            self.assertTrue(order_status_path.exists())
            lines = order_status_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["order_id"], "order-777")
            self.assertEqual(record["source"], "binotel")
            self.assertEqual(record["event_type"], "call-completed")

    def test_save_webhook_event_classifies_busy_disposition(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
                Settings(),
                Path(tmp_dir) / "webhooks",
                call_result_log_dir=Path(tmp_dir) / "call_results",
                order_status_log_dir=Path(tmp_dir) / "order_statuses",
            )

            result = service.save_webhook_event(
                event_type="call-completed",
                payload={
                    "callDetails": {
                        "generalCallID": "gc-busy",
                        "externalNumber": "0931660713",
                        "disposition": "BUSY",
                    }
                },
            )

            self.assertEqual(result.call_outcome, "busy")

    def test_get_order_statuses_returns_saved_records(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
                Settings(),
                Path(tmp_dir) / "webhooks",
                order_status_log_dir=Path(tmp_dir) / "order_statuses",
            )
            order_status_dir = Path(tmp_dir) / "order_statuses"
            order_status_dir.mkdir(parents=True, exist_ok=True)
            (order_status_dir / "order-abc.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp_utc": "2026-05-17T12:00:00+00:00",
                        "source": "binotel",
                        "event_type": "call-completed",
                        "event_id": "evt-1",
                        "order_id": "order-abc",
                        "call_outcome": "answered",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            response = service.get_order_statuses("order-abc")

            self.assertEqual(response.order_id, "order-abc")
            self.assertEqual(len(response.statuses), 1)
            self.assertEqual(response.statuses[0].event_id, "evt-1")
            self.assertEqual(response.statuses[0].call_outcome, "answered")

    def test_build_setup_guide_includes_webhook_urls_and_email_template(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
                Settings(
                    binotel_webhook_base_url="https://voice.example.com",
                    binotel_api_key="key",
                    binotel_api_secret="secret",
                    binotel_internal_number="1000",
                    binotel_sip_line="1000",
                    binotel_sip_host="45.91.130.59",
                    binotel_sip_domain="sip9.binotel.com",
                    binotel_sip_username="bot",
                    binotel_sip_password="secret",
                    binotel_sip_server_country="UA",
                    binotel_sip_server_ip="185.203.116.12",
                ),
                Path(tmp_dir) / "webhooks",
            )

            guide = service.build_setup_guide()

            self.assertEqual(guide.support_email, "support@binotel.ua")
            self.assertEqual(guide.missing_requirements, [])
            self.assertIsNotNone(guide.webhook_urls)
            assert guide.webhook_urls is not None
            self.assertIn("https://voice.example.com/api/binotel/webhooks/push", guide.support_request_body)
            self.assertIn("API CALL COMPLETED", guide.support_request_body)

    def test_integration_status_accepts_sip_line_number_and_rtp_start_end_aliases(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = BinotelService(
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
                ),
                Path(tmp_dir) / "webhooks",
            )

            status = service.integration_status()

            self.assertTrue(status.sip_ready)
            self.assertEqual(status.sip_summary["line"], "1000")
            self.assertEqual(status.sip_summary["port"], "5060")

    def test_handle_call_settings_webhook_returns_customer_data_and_variables(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            conversation_store.save_imported_context(
                ConversationStartRequest(
                    order_id="order-101",
                    language="uk",
                    customer=CustomerContext(
                        name="Ірина",
                        phone="+380931660713",
                        city="Київ",
                        delivery_method="nova_poshta",
                        delivery_branch="12",
                    ),
                    product=ProductContext(
                        name="Тример",
                        description="Компактний тример",
                        price_uah=799,
                    ),
                ),
                campaign_id="campaign-1",
                campaign_name="Test",
                source="manual",
            )
            service = BinotelService(
                Settings(
                    binotel_call_settings_link_base_url="https://crm.example.com/orders",
                    binotel_assigned_employee_email="bot@example.com",
                ),
                Path(tmp_dir) / "webhooks",
                conversation_store=conversation_store,
                conversation_log_dir=conversation_store.base_dir,
            )

            response = service.handle_call_settings_webhook(
                payload={"externalNumber": "0931660713"},
            )

            self.assertIsNotNone(response.customerData)
            assert response.customerData is not None
            self.assertEqual(response.customerData.name, "Ірина")
            self.assertEqual(response.customerData.assignedToEmployeeEmail, "bot@example.com")
            self.assertEqual(response.customerData.linkToCrmUrl, "https://crm.example.com/orders/order-101")
            self.assertEqual(response.variables["orderId"], "order-101")
            self.assertEqual(response.variables["productName"], "Тример")
            self.assertNotIn("deliveryMethod", response.variables)
            self.assertNotIn("deliveryBranch", response.variables)
            self.assertNotIn("deliveryAddress", response.variables)
            self.assertNotIn("city", response.variables)

    def test_save_webhook_event_prefers_general_call_id_mapping(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            call_store = BinotelCallStore(Path(tmp_dir) / "call_tracking")
            call_store.save_call(
                general_call_id="gc-linked",
                order_id="order-linked",
                campaign_id="campaign-1",
                phone="+380931660713",
                formatted_phone="0931660713",
                internal_number="910",
                method="internal-number-to-external-number",
                request_payload={"internalNumber": "910", "externalNumber": "0931660713"},
                response_payload={"status": "success", "generalCallID": "gc-linked"},
            )
            service = BinotelService(
                Settings(),
                Path(tmp_dir) / "webhooks",
                call_store=call_store,
                order_status_log_dir=Path(tmp_dir) / "order_statuses",
            )

            result = service.save_webhook_event(
                event_type="call-completed",
                payload={
                    "callDetails": {
                        "generalCallID": "gc-linked",
                        "externalNumber": "0000000000",
                    }
                },
            )

            self.assertEqual(result.matched_order_ids, ["order-linked"])


if __name__ == "__main__":
    unittest.main()
