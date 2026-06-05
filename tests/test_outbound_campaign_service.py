import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.models import OutboundCampaignCreateRequest
from app.services.conversation_store import ConversationStore
from app.services.outbound_campaign_service import OutboundCampaignService


class OutboundCampaignServiceTests(unittest.TestCase):
    def test_create_campaign_saves_manifest_csv_and_imported_context(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base_dir = Path(tmp_dir)
            conversation_store = ConversationStore(base_dir / "conversation_logs")
            service = OutboundCampaignService(base_dir / "campaigns", conversation_store)

            response = service.create_campaign(
                OutboundCampaignCreateRequest(
                    campaign_name="test-campaign",
                    source="unit-test",
                    customers=[
                        {
                            "order_id": "order-101",
                            "language": "ru",
                            "full_name": "Иван Петров",
                            "phone": "+38 (093) 111-22-33",
                            "product_name": "Фен AirStyle Basic",
                            "price_uah": 1999,
                            "product_description": "Базовая модель",
                            "improved_model_name": "AirStyle Pro",
                            "improved_model_description": "лучше укладывает волосы",
                            "improved_model_price_uah": 2499,
                            "city": "Киев",
                            "delivery_method": "nova_poshta",
                            "delivery_branch": "15",
                            "payment_method": "cod",
                        }
                    ],
                )
            )

            self.assertEqual(response.campaign_name, "test-campaign")
            self.assertEqual(response.customer_count, 1)
            self.assertEqual(len(response.leads), 1)
            self.assertTrue(Path(response.saved_to).exists())
            self.assertTrue(Path(response.export_csv_path).exists())

            manifest = json.loads(Path(response.saved_to).read_text(encoding="utf-8"))
            self.assertEqual(manifest["campaign_name"], "test-campaign")
            self.assertEqual(manifest["customers"][0]["order_id"], "order-101")
            self.assertEqual(manifest["customers"][0]["language"], "ru")

            with Path(response.export_csv_path).open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["order_id"], "order-101")
            self.assertEqual(rows[0]["delivery_branch"], "15")

            conversation_log_path = base_dir / "conversation_logs" / "order-101.jsonl"
            self.assertTrue(conversation_log_path.exists())
            records = [json.loads(line) for line in conversation_log_path.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(records[0]["event"], "campaign_customer_imported")
            self.assertEqual(records[0]["request"]["customer"]["phone"], "+38 (093) 111-22-33")

    def test_get_campaign_returns_saved_details(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base_dir = Path(tmp_dir)
            conversation_store = ConversationStore(base_dir / "conversation_logs")
            service = OutboundCampaignService(base_dir / "campaigns", conversation_store)

            created = service.create_campaign(
                OutboundCampaignCreateRequest(
                    campaign_name="batch-1",
                    customers=[
                        {
                            "order_id": "order-202",
                            "full_name": "Олена",
                            "phone": "0931660713",
                            "product_name": "Фен AirStyle Basic",
                            "price_uah": 1999,
                        }
                    ],
                )
            )

            details = service.get_campaign(created.campaign_id)

            self.assertEqual(details.campaign_id, created.campaign_id)
            self.assertEqual(details.campaign_name, "batch-1")
            self.assertEqual(details.status, "prepared")
            self.assertEqual(len(details.customers), 1)
            self.assertEqual(details.customers[0].order_id, "order-202")
            self.assertTrue(details.export_csv_path.endswith("customers.csv"))


if __name__ == "__main__":
    unittest.main()
