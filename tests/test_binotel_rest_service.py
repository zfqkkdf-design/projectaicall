import tempfile
import unittest
from pathlib import Path

from app.config import Settings
from app.models import ConversationStartRequest, CustomerContext, ProductContext, BinotelOutboundCallCreateRequest
from app.services.binotel_call_store import BinotelCallStore
from app.services.binotel_rest_service import BinotelRestService
from app.services.conversation_store import ConversationStore


class FakeBinotelRestService(BinotelRestService):
    def __init__(self, settings, call_store, conversation_store):
        super().__init__(settings, call_store, conversation_store)
        self.calls: list[tuple[str, dict]] = []

    async def _send_request(self, method_path: str, params: dict):
        self.calls.append((method_path, params))
        return {"status": "success", "generalCallID": "gc-12345"}


class BinotelRestServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_outbound_call_uses_imported_order_context_and_saves_tracking(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            conversation_store = ConversationStore(Path(tmp_dir) / "conversations")
            conversation_store.save_imported_context(
                ConversationStartRequest(
                    order_id="order-555",
                    language="uk",
                    customer=CustomerContext(name="Олена", phone="+380931660713"),
                    product=ProductContext(name="Тример", description="Опис", price_uah=599),
                ),
                campaign_id="campaign-123",
            )
            call_store = BinotelCallStore(Path(tmp_dir) / "call_tracking")
            service = FakeBinotelRestService(
                Settings(
                    binotel_api_key="key",
                    binotel_api_secret="secret",
                    binotel_internal_number="910",
                ),
                call_store,
                conversation_store,
            )

            response = await service.create_outbound_call(
                BinotelOutboundCallCreateRequest(
                    order_id="order-555",
                    campaign_id="campaign-123",
                )
            )

            self.assertEqual(response.general_call_id, "gc-12345")
            self.assertEqual(response.order_id, "order-555")
            self.assertEqual(response.formatted_phone, "0931660713")
            self.assertEqual(service.calls[0][0], "calls/internal-number-to-external-number")
            self.assertEqual(
                service.calls[0][1],
                {"internalNumber": "910", "externalNumber": "0931660713"},
            )
            self.assertIsNotNone(response.tracking_saved_to)
            assert response.tracking_saved_to is not None
            self.assertTrue(Path(response.tracking_saved_to).exists())


if __name__ == "__main__":
    unittest.main()
