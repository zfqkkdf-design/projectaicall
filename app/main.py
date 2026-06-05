import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response

from app.config import get_settings
from app.models import (
    BinotelCallDetailsResponse,
    BinotelCallHangupResponse,
    BinotelCallSettingsResponse,
    BinotelCampaignLaunchRequest,
    BinotelCampaignLaunchResponse,
    BinotelIntegrationStatusResponse,
    BinotelSipBridgeBootstrapRequest,
    BinotelSipBridgeBootstrapResponse,
    BinotelSipBridgeEventRequest,
    BinotelSipBridgeEventResponse,
    BinotelSipBridgeSessionReplyRequest,
    BinotelSipBridgeSessionReplyResponse,
    BinotelSipRuntimeConfigResponse,
    OutboundCampaignCreateRequest,
    OutboundCampaignCreateResponse,
    OutboundCampaignDetailsResponse,
    BinotelOutboundCallCreateRequest,
    BinotelOutboundCallCreateResponse,
    BinotelOrderStatusListResponse,
    BinotelSetupGuideResponse,
    BinotelWebhookEventResponse,
    BinotelWebhookUrlsResponse,
    ConversationReplyRequest,
    ConversationReplyResponse,
    RealtimeConnectRequest,
    RealtimeConnectResponse,
    RetellCreateCallRequest,
    RetellCreateCallResponse,
    RealtimeSessionRequest,
    RealtimeTokenResponse,
    RetellAgentListResponse,
    RetellPhoneNumberListResponse,
    SpeechSynthesisRequest,
    SpeechTranscriptionResponse,
    ConversationStartRequest,
    ConversationStartResponse,
    VoiceListResponse,
)
from app.services.binotel_call_store import BinotelCallStore
from app.services.binotel_rest_service import BinotelRestService
from app.services.binotel_sip_bridge_service import BinotelSipBridgeService
from app.services.binotel_sip_bridge_session_store import BinotelSipBridgeSessionStore
from app.services.binotel_service import BinotelService
from app.services.deepgram_service import DeepgramService
from app.services.conversation_store import ConversationStore
from app.services.dialogue_engine import DialogueEngine
from app.services.elevenlabs_service import ElevenLabsService
from app.services.elevenlabs_realtime_stt_service import ElevenLabsRealtimeSTTService
from app.services.outbound_campaign_service import OutboundCampaignService
from app.services.realtime_proxy import RealtimeProxy
from app.services.retell_service import RetellService
from app.text_normalizer import normalize_transcript_text, validate_transcript_text
from app.infra.http_clients import aclose_shared_http_clients


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

settings = get_settings()
CONVERSATION_LOG_DIR = Path(settings.conversation_log_dir)
if not CONVERSATION_LOG_DIR.is_absolute():
    CONVERSATION_LOG_DIR = BASE_DIR.parent / CONVERSATION_LOG_DIR
BINOTEL_WEBHOOK_LOG_DIR = Path(settings.binotel_webhook_log_dir)
if not BINOTEL_WEBHOOK_LOG_DIR.is_absolute():
    BINOTEL_WEBHOOK_LOG_DIR = BASE_DIR.parent / BINOTEL_WEBHOOK_LOG_DIR
BINOTEL_CALL_RESULT_LOG_DIR = Path(settings.binotel_call_result_log_dir)
if not BINOTEL_CALL_RESULT_LOG_DIR.is_absolute():
    BINOTEL_CALL_RESULT_LOG_DIR = BASE_DIR.parent / BINOTEL_CALL_RESULT_LOG_DIR
BINOTEL_ORDER_STATUS_LOG_DIR = Path(settings.binotel_order_status_log_dir)
if not BINOTEL_ORDER_STATUS_LOG_DIR.is_absolute():
    BINOTEL_ORDER_STATUS_LOG_DIR = BASE_DIR.parent / BINOTEL_ORDER_STATUS_LOG_DIR
BINOTEL_OUTBOUND_CAMPAIGN_DIR = Path(settings.binotel_outbound_campaign_dir)
if not BINOTEL_OUTBOUND_CAMPAIGN_DIR.is_absolute():
    BINOTEL_OUTBOUND_CAMPAIGN_DIR = BASE_DIR.parent / BINOTEL_OUTBOUND_CAMPAIGN_DIR
BINOTEL_CALL_TRACKING_DIR = Path(settings.binotel_call_tracking_dir)
if not BINOTEL_CALL_TRACKING_DIR.is_absolute():
    BINOTEL_CALL_TRACKING_DIR = BASE_DIR.parent / BINOTEL_CALL_TRACKING_DIR
BINOTEL_SIP_BRIDGE_EVENT_LOG_DIR = Path(settings.binotel_sip_bridge_event_log_dir)
if not BINOTEL_SIP_BRIDGE_EVENT_LOG_DIR.is_absolute():
    BINOTEL_SIP_BRIDGE_EVENT_LOG_DIR = BASE_DIR.parent / BINOTEL_SIP_BRIDGE_EVENT_LOG_DIR
BINOTEL_SIP_BRIDGE_SESSION_DIR = Path(settings.binotel_sip_bridge_session_dir)
if not BINOTEL_SIP_BRIDGE_SESSION_DIR.is_absolute():
    BINOTEL_SIP_BRIDGE_SESSION_DIR = BASE_DIR.parent / BINOTEL_SIP_BRIDGE_SESSION_DIR
engine = DialogueEngine(settings)
realtime_proxy = RealtimeProxy(settings)
deepgram_service = DeepgramService(settings)
elevenlabs_service = ElevenLabsService(settings)
elevenlabs_realtime_stt_service = ElevenLabsRealtimeSTTService(settings)
retell_service = RetellService(settings)
conversation_store = ConversationStore(CONVERSATION_LOG_DIR)
binotel_call_store = BinotelCallStore(BINOTEL_CALL_TRACKING_DIR)
outbound_campaign_service = OutboundCampaignService(BINOTEL_OUTBOUND_CAMPAIGN_DIR, conversation_store)
binotel_service = BinotelService(
    settings,
    BINOTEL_WEBHOOK_LOG_DIR,
    conversation_store=conversation_store,
    call_store=binotel_call_store,
    call_result_log_dir=BINOTEL_CALL_RESULT_LOG_DIR,
    order_status_log_dir=BINOTEL_ORDER_STATUS_LOG_DIR,
    conversation_log_dir=CONVERSATION_LOG_DIR,
)
binotel_rest_service = BinotelRestService(settings, binotel_call_store, conversation_store)
binotel_sip_bridge_session_store = BinotelSipBridgeSessionStore(BINOTEL_SIP_BRIDGE_SESSION_DIR)
binotel_sip_bridge_service = BinotelSipBridgeService(
    settings,
    conversation_store,
    binotel_call_store,
    engine,
    BINOTEL_SIP_BRIDGE_EVENT_LOG_DIR,
    binotel_sip_bridge_session_store,
)

app = FastAPI(title=settings.app_name, version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("shutdown")
async def _shutdown() -> None:
    await aclose_shared_http_clients()


async def _extract_request_payload(request: Request) -> tuple[dict[str, Any], str | None]:
    content_type = (request.headers.get("content-type") or "").lower()
    raw_body: str | None = None

    if "application/json" in content_type:
        data = await request.json()
        if isinstance(data, dict):
            return data, None
        return {"data": data}, None

    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await request.form()
        return {key: str(value) for key, value in form.multi_items()}, None

    body = await request.body()
    if not body:
        return {}, None

    raw_body = body.decode("utf-8", errors="replace")
    try:
        data = json.loads(raw_body)
        if isinstance(data, dict):
            return data, raw_body
        return {"data": data}, raw_body
    except json.JSONDecodeError:
        return {"raw_body": raw_body}, raw_body


@app.get("/health")
def health() -> dict[str, str | bool]:
    llm_configured = (
        settings.llm_provider == "none"
        or (settings.llm_provider == "openai" and bool(settings.openai_api_key))
        or (settings.llm_provider == "anthropic" and bool(settings.anthropic_api_key))
    )
    return {
        "status": "ok",
        "demo_mode": settings.demo_mode,
        "openai_configured": bool(settings.openai_api_key),
        "llm_provider": settings.llm_provider,
        "llm_configured": llm_configured,
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.post("/api/conversation/start", response_model=ConversationStartResponse)
def start_conversation(payload: ConversationStartRequest) -> ConversationStartResponse:
    response = engine.start_conversation(payload)
    conversation_store.save_start(payload, response)
    return response


@app.post("/api/conversation/reply", response_model=ConversationReplyResponse)
def continue_conversation(payload: ConversationReplyRequest) -> ConversationReplyResponse:
    response = engine.continue_conversation(payload)
    conversation_store.save_reply(payload, response)
    return response


@app.post("/api/realtime/connect", response_model=RealtimeConnectResponse)
async def realtime_connect(payload: RealtimeConnectRequest) -> RealtimeConnectResponse:
    result = await realtime_proxy.create_call(payload)
    return RealtimeConnectResponse(**result)


@app.post("/api/realtime/token", response_model=RealtimeTokenResponse)
async def realtime_token(payload: RealtimeSessionRequest) -> RealtimeTokenResponse:
    result = await realtime_proxy.create_client_secret(payload)
    return RealtimeTokenResponse(**result)


@app.get("/api/voices", response_model=VoiceListResponse)
async def list_voices() -> VoiceListResponse:
    voices, default_voice_id = await elevenlabs_service.list_voices()
    return VoiceListResponse(voices=voices, default_voice_id=default_voice_id)


@app.post("/api/audio/transcribe", response_model=SpeechTranscriptionResponse)
async def transcribe_audio(
    audio_file: UploadFile = File(...),
    language: str = Form("uk"),
    stage_hint: str | None = Form(None),
    skip_validation: bool = Form(False),
    best_effort: bool = Form(False),
    provider: str | None = Form(None),
) -> SpeechTranscriptionResponse:
    audio_bytes = await audio_file.read()
    selected_provider = (provider or settings.stt_provider or "deepgram").strip().lower()
    if selected_provider == "deepgram":
        if best_effort:
            transcript, detected_language = await deepgram_service.transcribe_best_effort(
                audio_bytes=audio_bytes,
                mime_type=audio_file.content_type or "audio/webm",
                language=language,
                stage_hint=stage_hint,
            )
        else:
            transcript, detected_language = await deepgram_service.transcribe(
                audio_bytes=audio_bytes,
                mime_type=audio_file.content_type or "audio/webm",
                language=language,
                stage_hint=stage_hint,
            )
        raw_transcript = transcript
        first_partial_latency_ms = None
        first_committed_latency_ms = None
        final_transcript_latency_ms = None
    elif selected_provider == "elevenlabs_realtime":
        if best_effort:
            result = await elevenlabs_realtime_stt_service.transcribe_best_effort(
                audio_bytes=audio_bytes,
                mime_type=audio_file.content_type or "audio/wav",
                language=language,
                stage_hint=stage_hint,
            )
        else:
            result = await elevenlabs_realtime_stt_service.transcribe(
                audio_bytes=audio_bytes,
                mime_type=audio_file.content_type or "audio/wav",
                language=language,
                stage_hint=stage_hint,
            )
        transcript = result.transcript
        raw_transcript = result.raw_transcript
        detected_language = result.detected_language
        first_partial_latency_ms = result.first_partial_latency_ms
        first_committed_latency_ms = result.first_committed_latency_ms
        final_transcript_latency_ms = result.final_transcript_latency_ms
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported STT provider: {selected_provider}")
    normalization_language = detected_language if detected_language in {"uk", "ru"} else language
    normalized_transcript = normalize_transcript_text(transcript, normalization_language)
    validation_error = validate_transcript_text(
        normalized_transcript,
        normalization_language,
        stage_hint=stage_hint,
    )
    if validation_error and not skip_validation:
        raise HTTPException(status_code=422, detail=validation_error)
    return SpeechTranscriptionResponse(
        transcript=normalized_transcript,
        raw_transcript=raw_transcript,
        detected_language=detected_language,
        validation_error=validation_error,
        provider=selected_provider,
        first_partial_latency_ms=first_partial_latency_ms,
        first_committed_latency_ms=first_committed_latency_ms,
        final_transcript_latency_ms=final_transcript_latency_ms,
    )


@app.post("/api/audio/speak")
async def speak_text(payload: SpeechSynthesisRequest) -> Response:
    audio_bytes = await elevenlabs_service.synthesize(payload)
    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.get("/api/binotel/status", response_model=BinotelIntegrationStatusResponse)
def binotel_status() -> BinotelIntegrationStatusResponse:
    return binotel_service.integration_status()


@app.get("/api/binotel/webhook-urls", response_model=BinotelWebhookUrlsResponse)
def binotel_webhook_urls() -> BinotelWebhookUrlsResponse:
    return binotel_service.build_webhook_urls()


@app.get("/api/binotel/setup-guide", response_model=BinotelSetupGuideResponse)
def binotel_setup_guide() -> BinotelSetupGuideResponse:
    return binotel_service.build_setup_guide()


@app.get("/api/binotel/sip-runtime-config", response_model=BinotelSipRuntimeConfigResponse)
def binotel_sip_runtime_config() -> BinotelSipRuntimeConfigResponse:
    return binotel_sip_bridge_service.runtime_config()


@app.post("/api/binotel/sip-bridge/bootstrap", response_model=BinotelSipBridgeBootstrapResponse)
def binotel_sip_bridge_bootstrap(
    payload: BinotelSipBridgeBootstrapRequest,
) -> BinotelSipBridgeBootstrapResponse:
    return binotel_sip_bridge_service.bootstrap_session(payload)


@app.post("/api/binotel/sip-bridge/session-reply", response_model=BinotelSipBridgeSessionReplyResponse)
def binotel_sip_bridge_session_reply(
    payload: BinotelSipBridgeSessionReplyRequest,
) -> BinotelSipBridgeSessionReplyResponse:
    return binotel_sip_bridge_service.continue_session(payload)


@app.post("/api/binotel/sip-bridge/events", response_model=BinotelSipBridgeEventResponse)
def binotel_sip_bridge_events(
    payload: BinotelSipBridgeEventRequest,
) -> BinotelSipBridgeEventResponse:
    return binotel_sip_bridge_service.save_runtime_event(payload)


@app.post("/api/binotel/campaigns/import", response_model=OutboundCampaignCreateResponse)
def import_binotel_campaign(payload: OutboundCampaignCreateRequest) -> OutboundCampaignCreateResponse:
    return outbound_campaign_service.create_campaign(payload)


@app.get("/api/binotel/campaigns/{campaign_id}", response_model=OutboundCampaignDetailsResponse)
def get_binotel_campaign(campaign_id: str) -> OutboundCampaignDetailsResponse:
    return outbound_campaign_service.get_campaign(campaign_id)


@app.post("/api/binotel/calls/start", response_model=BinotelOutboundCallCreateResponse)
async def start_binotel_call(payload: BinotelOutboundCallCreateRequest) -> BinotelOutboundCallCreateResponse:
    return await binotel_rest_service.create_outbound_call(payload)


@app.get("/api/binotel/calls/{general_call_id}", response_model=BinotelCallDetailsResponse)
async def get_binotel_call_details(general_call_id: str) -> BinotelCallDetailsResponse:
    return await binotel_rest_service.get_call_details(general_call_id)


@app.post("/api/binotel/calls/{general_call_id}/hangup", response_model=BinotelCallHangupResponse)
async def hangup_binotel_call(general_call_id: str) -> BinotelCallHangupResponse:
    return await binotel_rest_service.hangup_call(general_call_id)


@app.post("/api/binotel/campaigns/{campaign_id}/start", response_model=BinotelCampaignLaunchResponse)
async def start_binotel_campaign(
    campaign_id: str,
    payload: BinotelCampaignLaunchRequest,
) -> BinotelCampaignLaunchResponse:
    campaign = outbound_campaign_service.get_campaign(campaign_id)
    selected_order_ids = set(payload.order_ids)
    calls: list[BinotelOutboundCallCreateResponse] = []
    skipped_order_ids: list[str] = []

    customers = campaign.customers
    if selected_order_ids:
        customers = [customer for customer in customers if customer.order_id in selected_order_ids]
        for order_id in selected_order_ids:
            if all(customer.order_id != order_id for customer in campaign.customers):
                skipped_order_ids.append(order_id)
    if payload.limit is not None:
        customers = customers[: payload.limit]

    for customer in customers:
        calls.append(
            await binotel_rest_service.create_outbound_call(
                BinotelOutboundCallCreateRequest(
                    order_id=customer.order_id,
                    campaign_id=campaign_id,
                    method=payload.method,
                    internal_number=payload.internal_number,
                    phone_number=payload.phone_number,
                )
            )
        )

    return BinotelCampaignLaunchResponse(
        campaign_id=campaign_id,
        requested_order_count=len(customers),
        initiated_count=len(calls),
        skipped_order_ids=skipped_order_ids,
        calls=calls,
    )


@app.get("/api/binotel/orders/{order_id}/statuses", response_model=BinotelOrderStatusListResponse)
def binotel_order_statuses(order_id: str) -> BinotelOrderStatusListResponse:
    return binotel_service.get_order_statuses(order_id)


@app.post("/api/binotel/webhooks/push")
async def binotel_push_webhook(request: Request) -> dict[str, str]:
    payload, raw_body = await _extract_request_payload(request)
    event = binotel_service.save_webhook_event(
        event_type="push",
        payload=payload,
        headers=dict(request.headers),
        raw_body=raw_body,
    )
    return {"status": "success", "event_id": event.event_id}


@app.post("/api/binotel/webhooks/call-settings", response_model=BinotelCallSettingsResponse)
async def binotel_call_settings_webhook(request: Request) -> BinotelCallSettingsResponse:
    payload, raw_body = await _extract_request_payload(request)
    return binotel_service.handle_call_settings_webhook(
        payload=payload,
        headers=dict(request.headers),
        raw_body=raw_body,
    )


@app.post("/api/binotel/webhooks/call-completed")
async def binotel_call_completed_webhook(request: Request) -> dict[str, str]:
    payload, raw_body = await _extract_request_payload(request)
    event = binotel_service.save_webhook_event(
        event_type="call-completed",
        payload=payload,
        headers=dict(request.headers),
        raw_body=raw_body,
    )
    return {"status": "success", "event_id": event.event_id}


@app.get("/api/retell/agents", response_model=RetellAgentListResponse)
async def retell_agents() -> RetellAgentListResponse:
    agents = await retell_service.list_agents()
    return RetellAgentListResponse(agents=agents)


@app.get("/api/retell/phone-numbers", response_model=RetellPhoneNumberListResponse)
async def retell_phone_numbers() -> RetellPhoneNumberListResponse:
    phone_numbers = await retell_service.list_phone_numbers()
    return RetellPhoneNumberListResponse(phone_numbers=phone_numbers)


@app.post("/api/retell/call", response_model=RetellCreateCallResponse)
async def retell_create_call(payload: RetellCreateCallRequest) -> RetellCreateCallResponse:
    return await retell_service.create_phone_call(payload)
