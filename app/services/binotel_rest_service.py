from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.config import Settings
from app.infra.http_clients import get_shared_async_client
from app.infra.http_policy import async_request_with_retries, build_default_timeout
from app.models import (
    BinotelCallDetailsResponse,
    BinotelCallHangupResponse,
    BinotelCallStartMethod,
    BinotelOutboundCallCreateRequest,
    BinotelOutboundCallCreateResponse,
    ConversationStartRequest,
    CustomerContext,
    ProductContext,
)
from app.services.binotel_call_store import BinotelCallStore
from app.services.conversation_store import ConversationStore


class BinotelRestService:
    def __init__(
        self,
        settings: Settings,
        call_store: BinotelCallStore,
        conversation_store: ConversationStore,
    ) -> None:
        self.settings = settings
        self.call_store = call_store
        self.conversation_store = conversation_store

    async def create_outbound_call(
        self,
        payload: BinotelOutboundCallCreateRequest,
    ) -> BinotelOutboundCallCreateResponse:
        start_request = self._resolve_start_request(payload)
        method = payload.method or BinotelCallStartMethod(self.settings.binotel_call_start_method)

        if method == BinotelCallStartMethod.INTERNAL_TO_EXTERNAL:
            response = await self._start_internal_to_external(payload, start_request)
        else:
            response = await self._start_external_to_external(payload, start_request)
        return response

    async def get_call_details(self, general_call_id: str) -> BinotelCallDetailsResponse:
        data = await self._send_request(
            "stats/call-details",
            {"generalCallID": general_call_id},
        )
        call_details = data.get("callDetails", {})
        if isinstance(call_details, dict):
            selected = call_details.get(general_call_id) or {}
        else:
            selected = {}
        return BinotelCallDetailsResponse(
            general_call_id=general_call_id,
            raw_response=data,
            call_details=selected if isinstance(selected, dict) else {},
        )

    async def hangup_call(self, general_call_id: str) -> BinotelCallHangupResponse:
        data = await self._send_request(
            "calls/hangup-call",
            {"generalCallID": general_call_id},
        )
        return BinotelCallHangupResponse(
            status=str(data.get("status", "")),
            general_call_id=general_call_id,
            raw_response=data,
        )

    def _resolve_start_request(
        self,
        payload: BinotelOutboundCallCreateRequest,
    ) -> ConversationStartRequest | None:
        if payload.order_id:
            request = self.conversation_store.load_start_request(payload.order_id)
            if request is not None:
                return request

        if not payload.phone:
            return None
        if not payload.full_name:
            raise HTTPException(status_code=400, detail="full_name is required when order_id context is missing")
        if not payload.product_name:
            raise HTTPException(status_code=400, detail="product_name is required when order_id context is missing")
        if payload.price_uah is None:
            raise HTTPException(status_code=400, detail="price_uah is required when order_id context is missing")

        return ConversationStartRequest(
            order_id=payload.order_id or f"manual-{self._normalize_digits(payload.phone)}",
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

    async def _start_internal_to_external(
        self,
        payload: BinotelOutboundCallCreateRequest,
        start_request: ConversationStartRequest | None,
    ) -> BinotelOutboundCallCreateResponse:
        internal_number = payload.internal_number or self.settings.binotel_internal_number
        if not internal_number:
            raise HTTPException(status_code=400, detail="BINOTEL_INTERNAL_NUMBER is not configured")

        phone = self._resolve_phone(payload, start_request)
        formatted_phone = self._format_phone(phone)
        request_payload = {
            "internalNumber": internal_number,
            "externalNumber": formatted_phone,
        }
        data = await self._send_request("calls/internal-number-to-external-number", request_payload)
        return self._build_create_call_response(
            method=BinotelCallStartMethod.INTERNAL_TO_EXTERNAL.value,
            order_id=start_request.order_id if start_request is not None else payload.order_id,
            phone=phone,
            formatted_phone=formatted_phone,
            internal_number=internal_number,
            request_payload=request_payload,
            response_payload=data,
            campaign_id=payload.campaign_id,
            metadata=payload.metadata,
        )

    async def _start_external_to_external(
        self,
        payload: BinotelOutboundCallCreateRequest,
        start_request: ConversationStartRequest | None,
    ) -> BinotelOutboundCallCreateResponse:
        external_number_1 = payload.external_number_1 or self.settings.binotel_external_line_number
        if not external_number_1:
            raise HTTPException(
                status_code=400,
                detail="external_number_1 or BINOTEL_EXTERNAL_LINE_NUMBER is required for external-number-to-external-number",
            )

        phone = self._resolve_phone(payload, start_request)
        formatted_phone = self._format_phone(phone)
        phone_number = payload.phone_number or self.settings.binotel_external_line_number or external_number_1
        request_payload = {
            "externalNumber1": self._format_phone_like(formatted_phone, external_number_1),
            "externalNumber2": formatted_phone,
            "phoneNumber": self._format_phone_like(formatted_phone, phone_number),
        }
        if payload.limit_call_time is not None:
            request_payload["limitCallTime"] = str(payload.limit_call_time)

        data = await self._send_request("calls/external-number-to-external-number", request_payload)
        return self._build_create_call_response(
            method=BinotelCallStartMethod.EXTERNAL_TO_EXTERNAL.value,
            order_id=start_request.order_id if start_request is not None else payload.order_id,
            phone=phone,
            formatted_phone=formatted_phone,
            internal_number=None,
            request_payload=request_payload,
            response_payload=data,
            campaign_id=payload.campaign_id,
            metadata=payload.metadata,
        )

    def _build_create_call_response(
        self,
        *,
        method: str,
        order_id: str | None,
        phone: str,
        formatted_phone: str,
        internal_number: str | None,
        request_payload: dict[str, Any],
        response_payload: dict[str, Any],
        campaign_id: str | None,
        metadata: dict[str, str],
    ) -> BinotelOutboundCallCreateResponse:
        general_call_id = str(response_payload.get("generalCallID") or "").strip()
        if not general_call_id:
            raise HTTPException(status_code=502, detail="Binotel response does not contain generalCallID")

        tracking_path = self.call_store.save_call(
            general_call_id=general_call_id,
            order_id=order_id,
            campaign_id=campaign_id,
            phone=phone,
            formatted_phone=formatted_phone,
            internal_number=internal_number,
            method=method,
            request_payload=request_payload,
            response_payload=response_payload,
            metadata=metadata,
        )

        return BinotelOutboundCallCreateResponse(
            status=str(response_payload.get("status", "")),
            method=method,
            general_call_id=general_call_id,
            order_id=order_id,
            phone=phone,
            formatted_phone=formatted_phone,
            internal_number=internal_number,
            tracking_saved_to=str(tracking_path),
            raw_response=response_payload,
        )

    async def _send_request(self, method_path: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self.settings.binotel_api_key or not self.settings.binotel_api_secret:
            raise HTTPException(status_code=400, detail="BINOTEL_API_KEY or BINOTEL_API_SECRET is not configured")

        payload = {
            **params,
            "key": self.settings.binotel_api_key,
            "secret": self.settings.binotel_api_secret,
        }
        url = f"{self.settings.binotel_api_base_url.rstrip('/')}/{method_path}.json"
        timeout = build_default_timeout(
            connect=min(self.settings.external_http_connect_timeout_seconds, self.settings.binotel_api_timeout_seconds),
            read=self.settings.binotel_api_timeout_seconds,
            write=min(self.settings.external_http_write_timeout_seconds, self.settings.binotel_api_timeout_seconds),
            pool=min(self.settings.external_http_pool_timeout_seconds, self.settings.binotel_api_timeout_seconds),
        )
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="POST",
            url=url,
            json_body=payload,
            timeout=timeout,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="binotel.rest",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        try:
            data = response.json()
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=f"Invalid Binotel response: {exc}") from exc

        if not isinstance(data, dict):
            raise HTTPException(status_code=502, detail="Invalid Binotel response payload")
        if data.get("status") != "success":
            code = data.get("code", "unknown")
            message = data.get("message", "Unknown Binotel API error")
            raise HTTPException(status_code=502, detail=f"Binotel API error {code}: {message}")
        return data

    def _resolve_phone(
        self,
        payload: BinotelOutboundCallCreateRequest,
        start_request: ConversationStartRequest | None,
    ) -> str:
        if payload.phone:
            return payload.phone
        if start_request is not None and start_request.customer.phone:
            return start_request.customer.phone
        raise HTTPException(status_code=400, detail="Target customer phone is missing")

    def _format_phone(self, phone: str) -> str:
        digits = self._normalize_digits(phone)
        if not digits:
            raise HTTPException(status_code=400, detail="Customer phone contains no digits")

        mode = (self.settings.binotel_phone_format or "ua_national").strip().lower()
        if mode == "digits":
            return digits
        if mode == "plus_e164":
            if digits.startswith("380") and len(digits) == 12:
                return f"+{digits}"
            if len(digits) == 10 and digits.startswith("0"):
                return f"+38{digits}"
            if len(digits) == 9:
                return f"+380{digits}"
            return f"+{digits}"

        if digits.startswith("380") and len(digits) == 12:
            return f"0{digits[3:]}"
        if len(digits) == 10 and digits.startswith("0"):
            return digits
        if len(digits) == 9:
            return f"0{digits}"
        return digits

    def _format_phone_like(self, target_phone: str, value: str) -> str:
        digits = self._normalize_digits(value)
        if not digits:
            return value
        if target_phone.startswith("+"):
            if digits.startswith("380"):
                return f"+{digits}"
            if len(digits) == 10 and digits.startswith("0"):
                return f"+38{digits}"
        if target_phone.startswith("0") and digits.startswith("380") and len(digits) == 12:
            return f"0{digits[3:]}"
        return digits

    def _normalize_digits(self, value: str) -> str:
        return "".join(ch for ch in value if ch.isdigit())
