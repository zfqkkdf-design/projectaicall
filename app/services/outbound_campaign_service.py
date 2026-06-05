from __future__ import annotations

import csv
import json
import io
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from app.infra.file_store import atomic_write_bytes, atomic_write_json
from app.models import (
    ConversationStartRequest,
    CustomerContext,
    OutboundCampaignCreateRequest,
    OutboundCampaignCreateResponse,
    OutboundCampaignCustomerInput,
    OutboundCampaignDetailsResponse,
    OutboundCampaignLeadSummary,
    ProductContext,
)
from app.services.conversation_store import ConversationStore


class OutboundCampaignService:
    def __init__(self, base_dir: Path, conversation_store: ConversationStore) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.conversation_store = conversation_store

    def create_campaign(self, payload: OutboundCampaignCreateRequest) -> OutboundCampaignCreateResponse:
        timestamp = datetime.now(timezone.utc)
        campaign_id = f"campaign-{timestamp.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:8]}"
        campaign_dir = self.base_dir / campaign_id
        campaign_dir.mkdir(parents=True, exist_ok=True)

        leads: list[OutboundCampaignLeadSummary] = []
        normalized_customers: list[OutboundCampaignCustomerInput] = []

        for customer in payload.customers:
            normalized = self._normalize_customer(customer)
            normalized_customers.append(normalized)
            start_request = self._build_start_request(normalized)
            self.conversation_store.save_imported_context(
                start_request,
                campaign_id=campaign_id,
                campaign_name=payload.campaign_name,
                source=payload.source,
            )
            leads.append(
                OutboundCampaignLeadSummary(
                    order_id=normalized.order_id,
                    full_name=normalized.full_name,
                    phone=normalized.phone,
                    language=normalized.language,
                )
            )

        manifest = {
            "campaign_id": campaign_id,
            "campaign_name": payload.campaign_name,
            "source": payload.source,
            "status": "prepared",
            "created_at_utc": timestamp.isoformat(),
            "customers": [item.model_dump() for item in normalized_customers],
        }
        manifest_path = campaign_dir / "campaign.json"
        atomic_write_json(manifest_path, manifest)

        export_csv_path = campaign_dir / "customers.csv"
        self._write_export_csv(export_csv_path, normalized_customers)

        return OutboundCampaignCreateResponse(
            campaign_id=campaign_id,
            campaign_name=payload.campaign_name,
            customer_count=len(normalized_customers),
            source=payload.source,
            saved_to=str(manifest_path),
            export_csv_path=str(export_csv_path),
            leads=leads,
        )

    def get_campaign(self, campaign_id: str) -> OutboundCampaignDetailsResponse:
        manifest_path = self.base_dir / campaign_id / "campaign.json"
        if not manifest_path.exists():
            raise HTTPException(status_code=404, detail="Campaign not found")

        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        export_csv_path = self.base_dir / campaign_id / "customers.csv"
        customers = [OutboundCampaignCustomerInput(**item) for item in payload.get("customers", [])]
        return OutboundCampaignDetailsResponse(
            campaign_id=payload["campaign_id"],
            campaign_name=payload["campaign_name"],
            source=payload.get("source", "manual"),
            status=payload.get("status", "prepared"),
            created_at_utc=payload["created_at_utc"],
            saved_to=str(manifest_path),
            export_csv_path=str(export_csv_path) if export_csv_path.exists() else None,
            customers=customers,
        )

    def _normalize_customer(self, payload: OutboundCampaignCustomerInput) -> OutboundCampaignCustomerInput:
        language = payload.language.lower()
        normalized_language = language if language in {"uk", "ru"} else "uk"
        return payload.model_copy(update={"language": normalized_language})

    def _build_start_request(self, payload: OutboundCampaignCustomerInput) -> ConversationStartRequest:
        return ConversationStartRequest(
            order_id=payload.order_id,
            language=payload.language,
            customer=CustomerContext(
                name=payload.full_name,
                phone=payload.phone,
                city=payload.city,
                delivery_method=payload.delivery_method,
                delivery_branch=payload.delivery_branch,
                delivery_address=payload.delivery_address,
                payment_method=payload.payment_method,
            ),
            product=ProductContext(
                name=payload.product_name,
                description=payload.product_description,
                price_uah=payload.price_uah,
                improved_model_name=payload.improved_model_name,
                improved_model_description=payload.improved_model_description,
                improved_model_price_uah=payload.improved_model_price_uah,
            ),
            objection_examples=payload.objection_examples,
        )

    def _write_export_csv(self, file_path: Path, customers: list[OutboundCampaignCustomerInput]) -> None:
        headers = [
            "order_id",
            "language",
            "full_name",
            "phone",
            "product_name",
            "price_uah",
            "product_description",
            "improved_model_name",
            "improved_model_description",
            "improved_model_price_uah",
            "city",
            "delivery_method",
            "delivery_branch",
            "delivery_address",
            "payment_method",
        ]
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=headers)
        writer.writeheader()
        for customer in customers:
            writer.writerow(
                {
                    "order_id": customer.order_id,
                    "language": customer.language,
                    "full_name": customer.full_name,
                    "phone": customer.phone,
                    "product_name": customer.product_name,
                    "price_uah": customer.price_uah,
                    "product_description": customer.product_description,
                    "improved_model_name": customer.improved_model_name,
                    "improved_model_description": customer.improved_model_description,
                    "improved_model_price_uah": customer.improved_model_price_uah,
                    "city": customer.city,
                    "delivery_method": customer.delivery_method,
                    "delivery_branch": customer.delivery_branch,
                    "delivery_address": customer.delivery_address,
                    "payment_method": customer.payment_method,
                }
            )
        atomic_write_bytes(file_path, buffer.getvalue().encode("utf-8"))
