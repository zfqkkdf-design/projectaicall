from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from app.config import Settings
from app.infra.file_store import append_jsonl, atomic_write_json, safe_path_component
from app.models import (
    BinotelCallSettingsCustomerData,
    BinotelCallSettingsResponse,
    BinotelIntegrationStatusResponse,
    BinotelOrderStatusListResponse,
    BinotelOrderStatusRecord,
    BinotelSetupGuideResponse,
    BinotelWebhookEventResponse,
    BinotelWebhookUrlsResponse,
)
from app.services.binotel_call_store import BinotelCallStore
from app.services.conversation_store import ConversationStore


class BinotelService:
    def __init__(
        self,
        settings: Settings,
        webhook_log_dir: Path,
        conversation_store: ConversationStore | None = None,
        call_store: BinotelCallStore | None = None,
        call_result_log_dir: Path | None = None,
        order_status_log_dir: Path | None = None,
        conversation_log_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self.webhook_log_dir = webhook_log_dir
        self.conversation_store = conversation_store
        self.call_store = call_store
        self.call_result_log_dir = call_result_log_dir
        self.order_status_log_dir = order_status_log_dir
        self.conversation_log_dir = conversation_log_dir
        self.webhook_log_dir.mkdir(parents=True, exist_ok=True)
        if self.call_result_log_dir is not None:
            self.call_result_log_dir.mkdir(parents=True, exist_ok=True)
        if self.order_status_log_dir is not None:
            self.order_status_log_dir.mkdir(parents=True, exist_ok=True)

    def build_webhook_urls(self) -> BinotelWebhookUrlsResponse:
        base_url = self._configured_base_url()
        if not base_url:
            raise HTTPException(
                status_code=400,
                detail="BINOTEL_WEBHOOK_BASE_URL is not configured",
            )

        return BinotelWebhookUrlsResponse(
            push_url=f"{base_url}/api/binotel/webhooks/push",
            call_settings_url=f"{base_url}/api/binotel/webhooks/call-settings",
            call_completed_url=f"{base_url}/api/binotel/webhooks/call-completed",
        )

    def integration_status(self) -> BinotelIntegrationStatusResponse:
        base_url = self._configured_base_url()
        webhook_urls = self.build_webhook_urls() if base_url else None
        sip_missing: list[str] = []
        sip_fields = {
            "BINOTEL_SIP_LINE": self.settings.binotel_sip_line,
            "BINOTEL_SIP_HOST": self.settings.binotel_sip_host,
            "BINOTEL_SIP_DOMAIN": self.settings.binotel_sip_domain,
            "BINOTEL_SIP_USERNAME": self.settings.binotel_sip_username,
            "BINOTEL_SIP_PASSWORD": self.settings.binotel_sip_password,
            "BINOTEL_SIP_SERVER_COUNTRY": self.settings.binotel_sip_server_country,
            "BINOTEL_SIP_SERVER_IP": self.settings.binotel_sip_server_ip,
        }
        for key, value in sip_fields.items():
            if not value:
                sip_missing.append(key)
        if self.settings.binotel_sip_requires_ua_ip and (
            (self.settings.binotel_sip_server_country or "").strip().upper() != "UA"
        ):
            sip_missing.append("SIP server must be in Ukraine with Ukrainian IP")
        return BinotelIntegrationStatusResponse(
            api_credentials_configured=bool(
                self.settings.binotel_api_key and self.settings.binotel_api_secret
            ),
            webhook_base_url_configured=bool(base_url),
            webhook_urls=webhook_urls,
            sip_ready=not sip_missing,
            sip_missing=sip_missing,
            sip_summary={
                "line": self.settings.binotel_sip_line or "",
                "host": self.settings.binotel_sip_host or "",
                "domain": self.settings.binotel_sip_domain or "",
                "port": str(self.settings.binotel_sip_port),
                "transport": self.settings.binotel_sip_transport,
                "codec": self.settings.binotel_sip_codec,
                "server_country": self.settings.binotel_sip_server_country or "",
                "server_ip": self.settings.binotel_sip_server_ip or "",
            },
        )

    def get_order_statuses(self, order_id: str) -> BinotelOrderStatusListResponse:
        statuses: list[BinotelOrderStatusRecord] = []
        if self.order_status_log_dir is not None:
            raw_path = self.order_status_log_dir / f"{order_id}.jsonl"
            sanitized_path = self.order_status_log_dir / f"{safe_path_component(order_id)}.jsonl"
            file_path = raw_path if raw_path.exists() else sanitized_path
            if file_path.exists():
                with file_path.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        stripped = line.strip()
                        if not stripped:
                            continue
                        try:
                            payload = json.loads(stripped)
                        except json.JSONDecodeError:
                            continue
                        statuses.append(BinotelOrderStatusRecord(**payload))
        return BinotelOrderStatusListResponse(order_id=order_id, statuses=statuses)

    def build_setup_guide(self) -> BinotelSetupGuideResponse:
        webhook_urls = self.build_webhook_urls() if self._configured_base_url() else None
        missing_requirements: list[str] = []
        if webhook_urls is None:
            missing_requirements.append("Configure BINOTEL_WEBHOOK_BASE_URL to generate real webhook URLs.")
        if not self.settings.binotel_api_key:
            missing_requirements.append("Request BINOTEL_API_KEY from Binotel support.")
        if not self.settings.binotel_api_secret:
            missing_requirements.append("Request BINOTEL_API_SECRET from Binotel support.")
        if not self.settings.binotel_internal_number:
            missing_requirements.append("Set BINOTEL_INTERNAL_NUMBER for REST call initiation.")
        if not self.settings.binotel_sip_line:
            missing_requirements.append("Set BINOTEL_SIP_LINE for the AI bot trunk registration.")
        if not self.settings.binotel_sip_host:
            missing_requirements.append("Set BINOTEL_SIP_HOST / BINOTEL_SIP_DOMAIN from Binotel support.")
        if self.settings.binotel_sip_requires_ua_ip and (
            (self.settings.binotel_sip_server_country or "").strip().upper() != "UA"
        ):
            missing_requirements.append("Move SIP registration to a server in Ukraine with a Ukrainian IP address.")

        checklist = [
            "Send webhook URLs to Binotel support and ask them to enable API PUSH, API CALL SETTINGS, and API CALL COMPLETED.",
            "Request BINOTEL_API_KEY and BINOTEL_API_SECRET for REST and integration access.",
            "Confirm the list of internal numbers / responsible employees in Binotel.",
            "Register Binotel SIP line on a Ukrainian server/IP, otherwise outbound calls to Ukrainian numbers will be blocked.",
            "Allow RTP UDP ports 10000-20000 and force codec G711A on the SIP runtime.",
            "After support confirms setup, send a test call and verify data appears in /api/binotel/orders/{order_id}/statuses.",
        ]

        if webhook_urls is None:
            push_url = "<configure BINOTEL_WEBHOOK_BASE_URL first>"
            call_settings_url = "<configure BINOTEL_WEBHOOK_BASE_URL first>"
            call_completed_url = "<configure BINOTEL_WEBHOOK_BASE_URL first>"
        else:
            push_url = webhook_urls.push_url
            call_settings_url = webhook_urls.call_settings_url
            call_completed_url = webhook_urls.call_completed_url

        subject = "Request to enable Binotel CRM integration"
        body = (
            "Hello.\n\n"
            "We are connecting our system to Binotel and need CRM integration enabled.\n\n"
            "Please configure the following webhook URLs for our account:\n"
            f"- API PUSH: {push_url}\n"
            f"- API CALL SETTINGS: {call_settings_url}\n"
            f"- API CALL COMPLETED: {call_completed_url}\n\n"
            "Please also provide API Key and API Secret for REST / integration access.\n"
            "For the AI SIP trunk we need a Registration-based trunk on a Ukrainian IP/server.\n\n"
            "Thank you."
        )

        return BinotelSetupGuideResponse(
            webhook_urls=webhook_urls,
            missing_requirements=missing_requirements,
            checklist=checklist,
            support_request_subject=subject,
            support_request_body=body,
        )

    def save_webhook_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        raw_body: str | None = None,
    ) -> BinotelWebhookEventResponse:
        timestamp = datetime.now(timezone.utc)
        event_id = f"{event_type}-{timestamp.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:8]}"
        summary = self._summarize_payload(event_type, payload)
        matched_order_ids = self._find_matching_order_ids(
            general_call_id=summary.get("general_call_id"),
            external_number=summary.get("external_number"),
        )
        call_outcome = self._classify_call_outcome(summary)
        call_result_saved_to = self._save_call_result(
            event_type=event_type,
            event_id=event_id,
            timestamp=timestamp,
            summary=summary,
            matched_order_ids=matched_order_ids,
            call_outcome=call_outcome,
        )
        order_status_saved_to = self._save_order_status_updates(
            event_type=event_type,
            event_id=event_id,
            timestamp=timestamp,
            summary=summary,
            matched_order_ids=matched_order_ids,
            call_outcome=call_outcome,
        )
        record = {
            "event_id": event_id,
            "event_type": event_type,
            "timestamp_utc": timestamp.isoformat(),
            "summary": summary,
            "matched_order_ids": matched_order_ids,
            "call_outcome": call_outcome,
            "call_result_saved_to": call_result_saved_to,
            "order_status_saved_to": order_status_saved_to,
            "headers": headers or {},
            "payload": payload,
            "raw_body": raw_body,
        }

        file_path = self.webhook_log_dir / f"{safe_path_component(event_id)}.json"
        atomic_write_json(file_path, record)

        return BinotelWebhookEventResponse(
            ok=True,
            event_id=event_id,
            event_type=event_type,
            saved_to=str(file_path),
            general_call_id=summary.get("general_call_id"),
            external_number=summary.get("external_number"),
            internal_number=summary.get("internal_number"),
            pbx_number=summary.get("pbx_number"),
            call_type=summary.get("call_type"),
            disposition=summary.get("disposition"),
            customer_name=summary.get("customer_name"),
            matched_order_ids=matched_order_ids,
            call_outcome=call_outcome,
            call_result_saved_to=call_result_saved_to,
            order_status_saved_to=order_status_saved_to,
        )

    def handle_call_settings_webhook(
        self,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        raw_body: str | None = None,
    ) -> BinotelCallSettingsResponse:
        event = self.save_webhook_event(
            event_type="call-settings",
            payload=payload,
            headers=headers,
            raw_body=raw_body,
        )
        order_id = event.matched_order_ids[0] if event.matched_order_ids else None
        if not order_id or self.conversation_store is None:
            return BinotelCallSettingsResponse()

        context = self.conversation_store.load_order_context(order_id)
        if not isinstance(context, dict):
            return BinotelCallSettingsResponse()

        customer = context.get("customer") if isinstance(context.get("customer"), dict) else {}
        product = context.get("product") if isinstance(context.get("product"), dict) else {}
        customer_name = self._string_or_none(customer.get("name")) or event.customer_name
        description_parts = [
            f"Order: {order_id}",
            f"Product: {self._string_or_none(product.get('name')) or 'unknown'}",
        ]
        if self._string_or_none(product.get("price_uah")):
            description_parts.append(f"Price: {product.get('price_uah')}")
        customer_data = BinotelCallSettingsCustomerData(
            name=customer_name,
            description=" | ".join(description_parts),
            assignedToEmployeeEmail=self.settings.binotel_assigned_employee_email,
            linkToCrmUrl=self._build_order_link(order_id),
            linkToCrmTitle="Open order context",
        )

        variables = {
            "orderId": order_id,
            "language": str(context.get("language", "uk")),
            "customerName": customer_name or "",
            "customerPhone": self._string_or_none(customer.get("phone")) or "",
            "productName": self._string_or_none(product.get("name")) or "",
            "productDescription": self._string_or_none(product.get("description")) or "",
            "priceUah": str(product.get("price_uah") or ""),
            "improvedModelName": self._string_or_none(product.get("improved_model_name")) or "",
            "improvedModelDescription": self._string_or_none(product.get("improved_model_description")) or "",
            "improvedModelPriceUah": str(product.get("improved_model_price_uah") or ""),
            "paymentMethod": self._string_or_none(customer.get("payment_method")) or "",
        }
        filtered_variables = {key: value for key, value in variables.items() if value != ""}

        return BinotelCallSettingsResponse(
            customerData=customer_data,
            variables=filtered_variables,
        )

    def _configured_base_url(self) -> str | None:
        base_url = (self.settings.binotel_webhook_base_url or "").strip().rstrip("/")
        return base_url or None

    def _build_order_link(self, order_id: str) -> str | None:
        base_url = (self.settings.binotel_call_settings_link_base_url or "").strip().rstrip("/")
        if not base_url:
            return None
        return f"{base_url}/{order_id}"

    def _summarize_payload(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        call_details = payload.get("callDetails")
        if not isinstance(call_details, dict):
            call_details = payload

        pbx_number_data = call_details.get("pbxNumberData")
        if not isinstance(pbx_number_data, dict):
            pbx_number_data = {}

        return {
            "event_type": event_type,
            "general_call_id": self._string_or_none(
                call_details.get("generalCallID") or payload.get("generalCallID")
            ),
            "external_number": self._string_or_none(
                call_details.get("externalNumber") or payload.get("externalNumber")
            ),
            "internal_number": self._string_or_none(
                call_details.get("internalNumber") or payload.get("internalNumber")
            ),
            "disposition": self._string_or_none(
                call_details.get("disposition") or payload.get("disposition")
            ),
            "call_type": self._string_or_none(
                call_details.get("callType") or payload.get("callType")
            ),
            "pbx_number": self._string_or_none(
                pbx_number_data.get("number") or payload.get("pbxNumber")
            ),
            "customer_name": self._extract_customer_name(call_details, payload),
        }

    def _string_or_none(self, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _extract_customer_name(self, call_details: dict[str, Any], payload: dict[str, Any]) -> str | None:
        customer_data = call_details.get("customerData")
        if isinstance(customer_data, dict):
            name = self._string_or_none(customer_data.get("name"))
            if name:
                return name
        return self._string_or_none(payload.get("customerName"))

    def _classify_call_outcome(self, summary: dict[str, Any]) -> str | None:
        disposition = (summary.get("disposition") or "").strip().upper()
        if not disposition:
            return None

        if disposition in {"ANSWERED", "SUCCESS", "COMPLETED"}:
            return "answered"
        if disposition in {"NOANSWER", "NO_ANSWER", "TIMEOUT", "CANCELLED"}:
            return "missed"
        if disposition in {"BUSY"}:
            return "busy"
        if disposition in {"FAILED", "ERROR", "BROKEN", "NOTAVAILABLE"}:
            return "failed"
        return "unknown"

    def _save_call_result(
        self,
        event_type: str,
        event_id: str,
        timestamp: datetime,
        summary: dict[str, Any],
        matched_order_ids: list[str],
        call_outcome: str | None,
    ) -> str | None:
        if event_type != "call-completed" or self.call_result_log_dir is None:
            return None

        call_result = {
            "event_id": event_id,
            "timestamp_utc": timestamp.isoformat(),
            "call_outcome": call_outcome,
            "general_call_id": summary.get("general_call_id"),
            "external_number": summary.get("external_number"),
            "internal_number": summary.get("internal_number"),
            "pbx_number": summary.get("pbx_number"),
            "call_type": summary.get("call_type"),
            "disposition": summary.get("disposition"),
            "customer_name": summary.get("customer_name"),
            "matched_order_ids": matched_order_ids,
        }
        file_path = self.call_result_log_dir / f"{event_id}.json"
        atomic_write_json(file_path, call_result)
        return str(file_path)

    def _save_order_status_updates(
        self,
        event_type: str,
        event_id: str,
        timestamp: datetime,
        summary: dict[str, Any],
        matched_order_ids: list[str],
        call_outcome: str | None,
    ) -> list[str]:
        if self.order_status_log_dir is None or not matched_order_ids:
            return []

        saved_paths: list[str] = []
        record = {
            "timestamp_utc": timestamp.isoformat(),
            "source": "binotel",
            "event_type": event_type,
            "event_id": event_id,
            "general_call_id": summary.get("general_call_id"),
            "external_number": summary.get("external_number"),
            "internal_number": summary.get("internal_number"),
            "pbx_number": summary.get("pbx_number"),
            "call_type": summary.get("call_type"),
            "disposition": summary.get("disposition"),
            "call_outcome": call_outcome,
            "customer_name": summary.get("customer_name"),
        }
        for order_id in matched_order_ids:
            file_path = self.order_status_log_dir / f"{safe_path_component(order_id)}.jsonl"
            append_jsonl(file_path, {**record, "order_id": order_id})
            saved_paths.append(str(file_path))
        return saved_paths

    def _find_matching_order_ids(
        self,
        *,
        general_call_id: str | None,
        external_number: str | None,
    ) -> list[str]:
        if self.call_store is not None:
            mapped_order_id = self.call_store.find_order_id(general_call_id)
            if mapped_order_id:
                return [mapped_order_id]

        normalized_target = self._normalize_phone(external_number)
        if not normalized_target or not self.conversation_log_dir or not self.conversation_log_dir.exists():
            return []

        matched_order_ids: list[str] = []
        for file_path in sorted(self.conversation_log_dir.glob("*.jsonl")):
            try:
                if self._file_contains_phone(file_path, normalized_target):
                    matched_order_ids.append(file_path.stem)
            except OSError:
                continue
        return matched_order_ids

    def _file_contains_phone(self, file_path: Path, normalized_target: str) -> bool:
        with file_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue

                request = record.get("request")
                if not isinstance(request, dict):
                    continue

                customer = request.get("customer")
                if not isinstance(customer, dict):
                    continue

                phone = self._normalize_phone(customer.get("phone"))
                if phone and phone == normalized_target:
                    return True
        return False

    def _normalize_phone(self, value: Any) -> str | None:
        if value is None:
            return None
        digits = "".join(ch for ch in str(value) if ch.isdigit())
        if not digits:
            return None
        if len(digits) > 10:
            return digits[-10:]
        return digits
