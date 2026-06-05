from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from app.config import Settings
from app.models import (
    BinotelSipBridgeBootstrapRequest,
    BinotelSipBridgeBootstrapResponse,
    BinotelSipBridgeEventRequest,
    BinotelSipBridgeEventResponse,
    BinotelSipBridgeSessionReplyRequest,
    BinotelSipBridgeSessionReplyResponse,
    ConversationReplyRequest,
    BinotelSipRuntimeConfigResponse,
    DialogueStage,
)
from app.infra.file_store import atomic_write_json, safe_path_component
from app.services.binotel_call_store import BinotelCallStore
from app.services.conversation_store import ConversationStore
from app.services.dialogue_engine import DialogueEngine
from app.services.binotel_sip_bridge_session_store import BinotelSipBridgeSessionStore


class BinotelSipBridgeService:
    def __init__(
        self,
        settings: Settings,
        conversation_store: ConversationStore,
        call_store: BinotelCallStore,
        dialogue_engine: DialogueEngine,
        event_log_dir: Path,
        session_store: BinotelSipBridgeSessionStore,
    ) -> None:
        self.settings = settings
        self.conversation_store = conversation_store
        self.call_store = call_store
        self.dialogue_engine = dialogue_engine
        self.event_log_dir = event_log_dir
        self.session_store = session_store
        self.event_log_dir.mkdir(parents=True, exist_ok=True)

    def runtime_config(self) -> BinotelSipRuntimeConfigResponse:
        blockers: list[str] = []
        line_number = self.settings.binotel_sip_line or self.settings.binotel_internal_number
        if not line_number:
            blockers.append("BINOTEL_SIP_LINE is not configured")
        if not self.settings.binotel_sip_host:
            blockers.append("BINOTEL_SIP_HOST is not configured")
        if not self.settings.binotel_sip_domain:
            blockers.append("BINOTEL_SIP_DOMAIN is not configured")
        if not self.settings.binotel_sip_username:
            blockers.append("BINOTEL_SIP_USERNAME is not configured")
        if not self.settings.binotel_sip_password:
            blockers.append("BINOTEL_SIP_PASSWORD is not configured")
        if not self.settings.binotel_sip_server_country:
            blockers.append("BINOTEL_SIP_SERVER_COUNTRY is not configured")
        if not self.settings.binotel_sip_server_ip:
            blockers.append("BINOTEL_SIP_SERVER_IP is not configured")
        if self.settings.binotel_sip_requires_ua_ip and self.settings.binotel_sip_server_country != "UA":
            blockers.append("SIP runtime must run on a server in Ukraine with a Ukrainian IP")

        registration_uri = None
        if self.settings.binotel_sip_username and self.settings.binotel_sip_domain:
            registration_uri = (
                f"sip:{self.settings.binotel_sip_username}"
                f"@{self.settings.binotel_sip_domain}:{self.settings.binotel_sip_port}"
                f";transport={self.settings.binotel_sip_transport.lower()}"
            )

        return BinotelSipRuntimeConfigResponse(
            ready=not blockers,
            line_number=line_number,
            internal_number=self.settings.binotel_internal_number,
            sip_host=self.settings.binotel_sip_host,
            sip_domain=self.settings.binotel_sip_domain,
            sip_port=self.settings.binotel_sip_port,
            sip_username=self.settings.binotel_sip_username,
            password_configured=bool(self.settings.binotel_sip_password),
            transport=self.settings.binotel_sip_transport,
            codec=self.settings.binotel_sip_codec,
            rtp_port_range=self.settings.binotel_sip_rtp_port_range or "10000-20000",
            server_country=self.settings.binotel_sip_server_country,
            server_ip=self.settings.binotel_sip_server_ip,
            registration_uri=registration_uri,
            api_urls=self._runtime_api_urls(),
            required_runtime_capabilities=[
                "SIP registration",
                "INVITE handling",
                "RTP media streaming",
                "G711A codec support",
                "Bridge to /api/audio/transcribe and /api/audio/speak",
                "Bridge to /api/conversation/reply state machine",
            ],
            blockers=blockers,
            notes=[
                "Binotel support confirmed Registration-based trunk for the AI bot line.",
                "Caller number format for REST start should be 0XXXXXXXXX.",
                "Use the bootstrap endpoint to fetch order context and the first assistant turn for a SIP session.",
            ],
        )

    def bootstrap_session(
        self,
        payload: BinotelSipBridgeBootstrapRequest,
    ) -> BinotelSipBridgeBootstrapResponse:
        session_id = self._resolve_session_id(payload)
        runtime_metadata = self._build_runtime_metadata(payload.metadata)
        order_id = self._resolve_order_id(
            order_id=payload.order_id,
            general_call_id=payload.general_call_id,
            external_number=payload.external_number,
        )
        if not order_id:
            raise HTTPException(
                status_code=404,
                detail="Unable to resolve order_id for SIP bridge bootstrap",
            )

        start_request = self.conversation_store.load_start_request(order_id)
        if start_request is None:
            raise HTTPException(status_code=404, detail=f"Order context is missing for {order_id}")

        conversation_start = self.dialogue_engine.start_conversation(start_request)
        self.conversation_store.save_start(start_request, conversation_start)
        self._save_session(
            session_id=session_id,
            order_id=order_id,
            general_call_id=payload.general_call_id,
            campaign_id=payload.campaign_id,
            customer_name=payload.customer_name or start_request.customer.name,
            metadata=runtime_metadata,
            start_request=start_request.model_dump(),
            conversation_state=conversation_start.state.model_dump(),
        )

        if payload.general_call_id and not self.call_store.get_call(payload.general_call_id):
            self.call_store.save_call(
                general_call_id=payload.general_call_id,
                order_id=order_id,
                campaign_id=payload.campaign_id,
                phone=start_request.customer.phone,
                formatted_phone=self._format_phone_for_binotel(start_request.customer.phone),
                internal_number=self.settings.binotel_internal_number,
                method="sip-registration-bridge",
                request_payload={
                    "general_call_id": payload.general_call_id,
                    "external_number": payload.external_number,
                },
                response_payload={"status": "bootstrapped"},
                metadata=runtime_metadata,
            )

        return BinotelSipBridgeBootstrapResponse(
            session_id=session_id,
            order_id=order_id,
            general_call_id=payload.general_call_id,
            phone=start_request.customer.phone,
            formatted_phone=self._format_phone_for_binotel(start_request.customer.phone),
            internal_number=self.settings.binotel_internal_number,
            line_number=self.settings.binotel_sip_line or self.settings.binotel_internal_number,
            customer_name=payload.customer_name or start_request.customer.name,
            language=start_request.language,
            customer=start_request.customer,
            product=start_request.product,
            objection_examples=start_request.objection_examples,
            conversation_start=conversation_start,
            speech_config=self._speech_config_for_stage(conversation_start.state.stage),
            api_urls=self._runtime_api_urls(),
            metadata={
                **runtime_metadata,
                "order_id": order_id,
                "general_call_id": payload.general_call_id or "",
                "line_number": self.settings.binotel_sip_line or self.settings.binotel_internal_number or "",
            },
        )

    def continue_session(
        self,
        payload: BinotelSipBridgeSessionReplyRequest,
    ) -> BinotelSipBridgeSessionReplyResponse:
        session = self.session_store.load_session(payload.session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"SIP bridge session {payload.session_id} was not found")

        start_request_payload = session.get("start_request")
        state_payload = session.get("conversation_state")
        if not isinstance(start_request_payload, dict) or not isinstance(state_payload, dict):
            raise HTTPException(status_code=500, detail="Stored SIP bridge session is invalid")

        order_id = str(session.get("order_id") or "").strip()
        general_call_id = self._string_or_none(session.get("general_call_id"))
        metadata = session.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}

        request = ConversationReplyRequest(
            state=state_payload,
            customer=start_request_payload["customer"],
            product=start_request_payload["product"],
            user_message=payload.user_message,
            objection_examples=start_request_payload.get("objection_examples") or [],
            metadata={k: str(v) for k, v in metadata.items()},
        )
        response = self.dialogue_engine.continue_conversation(request)
        self.conversation_store.save_reply(request, response)
        session["conversation_state"] = response.state.model_dump()
        self.session_store.save_session(payload.session_id, session)

        return BinotelSipBridgeSessionReplyResponse(
            session_id=payload.session_id,
            order_id=order_id,
            general_call_id=general_call_id,
            reply=response.reply,
            suggested_action=response.suggested_action,
            language=response.state.language,
            speech_config=self._speech_config_for_stage(response.state.stage),
            api_urls=self._runtime_api_urls(),
            metadata={k: str(v) for k, v in metadata.items()},
            bounded_llm_fallback_audit=response.bounded_llm_fallback_audit,
        )

    def save_runtime_event(
        self,
        payload: BinotelSipBridgeEventRequest,
    ) -> BinotelSipBridgeEventResponse:
        order_id = self._resolve_order_id(
            order_id=payload.order_id,
            general_call_id=payload.general_call_id,
            external_number=None,
        )
        timestamp = datetime.now(timezone.utc)
        event_id = f"{payload.event_type}-{timestamp.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:8]}"
        record = {
            "event_id": event_id,
            "event_type": payload.event_type,
            "session_id": payload.session_id,
            "timestamp_utc": timestamp.isoformat(),
            "order_id": order_id,
            "general_call_id": payload.general_call_id,
            "payload": payload.payload,
        }
        file_path = self.event_log_dir / f"{safe_path_component(event_id)}.json"
        atomic_write_json(file_path, record)
        return BinotelSipBridgeEventResponse(
            event_id=event_id,
            saved_to=str(file_path),
            event_type=payload.event_type,
            order_id=order_id,
            general_call_id=payload.general_call_id,
        )

    def _runtime_api_urls(self) -> dict[str, str]:
        base_url = (self.settings.binotel_webhook_base_url or "").strip().rstrip("/")

        def _url(path: str) -> str:
            return f"{base_url}{path}" if base_url else path

        return {
            "bootstrap_url": _url("/api/binotel/sip-bridge/bootstrap"),
            "session_reply_url": _url("/api/binotel/sip-bridge/session-reply"),
            "event_url": _url("/api/binotel/sip-bridge/events"),
            "reply_url": _url("/api/conversation/reply"),
            "speak_url": _url("/api/audio/speak"),
            "transcribe_url": _url("/api/audio/transcribe"),
        }

    def _speech_config_for_stage(self, stage: DialogueStage | str | None) -> dict[str, str]:
        if isinstance(stage, DialogueStage):
            normalized_stage = stage.value
        else:
            normalized_stage = str(stage or "").strip().lower()
        voice_profile = self.settings.elevenlabs_default_voice_profile
        if normalized_stage in {DialogueStage.ORDER_CONFIRMATION.value, DialogueStage.GREETING.value}:
            voice_profile = "stable"
        elif normalized_stage == DialogueStage.DELIVERY.value:
            voice_profile = "natural"
        elif normalized_stage in {DialogueStage.UPSELL.value, DialogueStage.OBJECTION_HANDLING.value}:
            voice_profile = "sales-soft"
        elif normalized_stage == DialogueStage.CLOSING.value:
            voice_profile = "natural"
        return {
            "tts_provider": "elevenlabs",
            "tts_default_voice_id": self.settings.elevenlabs_default_voice_id or "",
            "tts_voice_profile": voice_profile or "natural",
            "stt_provider": self.settings.stt_provider,
            "stt_first_turn_provider": (
                self.settings.stt_first_turn_provider
                if self.settings.stt_first_turn_provider
                and self.settings.stt_first_turn_provider != self.settings.stt_provider
                else ""
            ),
            "stt_model": (
                self.settings.deepgram_model
                if self.settings.stt_provider == "deepgram"
                else self.settings.elevenlabs_stt_model
            ),
        }

    def _resolve_order_id(
        self,
        *,
        order_id: str | None,
        general_call_id: str | None,
        external_number: str | None,
    ) -> str | None:
        if order_id:
            return order_id
        mapped_order_id = self.call_store.find_order_id(general_call_id)
        if mapped_order_id:
            return mapped_order_id
        if not external_number:
            return None

        normalized_target = self._normalize_phone(external_number)
        if not normalized_target:
            return None

        for file_path in sorted(self.conversation_store.base_dir.glob("*.jsonl")):
            request = self.conversation_store.load_start_request(file_path.stem)
            if request is None:
                continue
            if self._normalize_phone(request.customer.phone) == normalized_target:
                return request.order_id
        return None

    def _format_phone_for_binotel(self, value: str | None) -> str | None:
        digits = self._normalize_digits(value)
        if not digits:
            return None
        if digits.startswith("380") and len(digits) == 12:
            return f"0{digits[3:]}"
        if len(digits) == 9:
            return f"0{digits}"
        return digits

    def _normalize_phone(self, value: str | None) -> str | None:
        digits = self._normalize_digits(value)
        if not digits:
            return None
        if len(digits) > 10:
            return digits[-10:]
        return digits

    def _normalize_digits(self, value: str | None) -> str:
        if value is None:
            return ""
        return "".join(ch for ch in str(value) if ch.isdigit())

    def _resolve_session_id(self, payload: BinotelSipBridgeBootstrapRequest) -> str:
        if payload.session_id:
            return payload.session_id
        if payload.general_call_id:
            return f"sip-{payload.general_call_id}"
        return f"sip-session-{uuid4().hex[:12]}"

    def _save_session(
        self,
        *,
        session_id: str,
        order_id: str,
        general_call_id: str | None,
        campaign_id: str | None,
        customer_name: str | None,
        metadata: dict[str, str],
        start_request: dict,
        conversation_state: dict,
    ) -> None:
        self.session_store.save_session(
            session_id,
            {
                "session_id": session_id,
                "order_id": order_id,
                "general_call_id": general_call_id,
                "campaign_id": campaign_id,
                "customer_name": customer_name,
                "metadata": metadata,
                "start_request": start_request,
                "conversation_state": conversation_state,
            },
        )

    def _build_runtime_metadata(self, metadata: dict[str, str]) -> dict[str, str]:
        runtime_metadata = {k: str(v) for k, v in metadata.items()}
        runtime_metadata.setdefault("runtime_channel", "sip_live")
        runtime_metadata.setdefault("stt_provider", self.settings.stt_provider)
        if self.settings.fast_voice_policy:
            runtime_metadata.setdefault("fast_voice_policy", "true")
        return runtime_metadata

    def _string_or_none(self, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None
