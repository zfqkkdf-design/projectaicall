from enum import Enum

from typing import Any

from pydantic import BaseModel, Field


class DialogueStage(str, Enum):
    GREETING = "greeting"
    ORDER_CONFIRMATION = "order_confirmation"
    DELIVERY = "delivery"
    UPSELL = "upsell"
    OBJECTION_HANDLING = "objection_handling"
    CLOSING = "closing"


class BinotelCallStartMethod(str, Enum):
    INTERNAL_TO_EXTERNAL = "internal-number-to-external-number"
    EXTERNAL_TO_EXTERNAL = "external-number-to-external-number"


class ProductContext(BaseModel):
    name: str = Field(..., description="Назва товару у замовленні")
    description: str = Field("", description="Короткий опис товару")
    price_uah: float = Field(..., gt=0, description="Поточна ціна товару")
    improved_model_name: str | None = Field(
        default=None,
        description="Назва покращеної моделі для апсейлу",
    )
    improved_model_description: str | None = Field(
        default=None,
        description="Пояснення, чим покращена модель краща",
    )
    improved_model_price_uah: float | None = Field(
        default=None,
        gt=0,
        description="Ціна покращеної моделі",
    )


class CustomerContext(BaseModel):
    name: str = Field(..., description="Ім'я клієнта")
    phone: str | None = Field(default=None, description="Телефон клієнта")
    city: str | None = Field(default=None, description="Місто доставки")
    delivery_method: str | None = Field(
        default=None,
        description="Поточний спосіб доставки",
    )
    delivery_branch: str | None = Field(
        default=None,
        description="Поточне відділення або номер поштомату",
    )
    delivery_address: str | None = Field(
        default=None,
        description="Поточна адреса доставки, якщо вже відома",
    )
    payment_method: str | None = Field(
        default=None,
        description="Поточний спосіб оплати, якщо вже відомий",
    )


class ConversationStartRequest(BaseModel):
    order_id: str = Field(..., description="ID замовлення")
    language: str = Field(default="uk", description="Мова діалогу")
    customer: CustomerContext
    product: ProductContext
    objection_examples: list[str] = Field(
        default_factory=list,
        description="Типові заперечення клієнтів",
    )


class ConversationState(BaseModel):
    order_id: str
    language: str = "uk"
    language_mode: str = "uk"
    last_explicit_language: str | None = None
    stage: DialogueStage = DialogueStage.GREETING
    transcript: list[str] = Field(default_factory=list)
    meaningful_user_turn_confirmed: bool = False
    meaningful_user_turn_confirmed_at: float | None = None
    pre_meaningful_retry_count: int = 0
    stage_mode: str | None = None
    order_cancelled: bool = False
    order_confirmed: bool = False
    delivery_confirmed: bool = False
    delivery_confirmation_pending: bool = False
    delivery_city: str | None = None
    delivery_method: str | None = None
    delivery_branch: str | None = None
    delivery_point_type: str | None = None
    delivery_address: str | None = None
    payment_method: str | None = None
    delivery_details_uncertain: bool = False
    delivery_lookup_failed: bool = False
    delivery_lookup_requested_branch: str | None = None
    delivery_lookup_suggestions: list[str] = Field(default_factory=list)
    upsell_offered: bool = False
    upsell_accepted: bool = False
    upsell_declined: bool = False
    selected_variant: str = "basic"
    last_objection_type: str | None = None
    bounded_llm_fallback_last_used_transcript_len: int = -1
    bounded_llm_fallback_last_bucket: str | None = None
    bounded_llm_fallback_invoked_last_turn: bool = False
    bounded_llm_fallback_invoked_bucket: str | None = None
    bounded_llm_fallback_returned_raw_route: str | None = None
    bounded_llm_fallback_returned_route: str | None = None
    bounded_llm_fallback_mapped_action: str | None = None


class ConversationStartResponse(BaseModel):
    reply: str
    state: ConversationState


class ConversationReplyRequest(BaseModel):
    state: ConversationState
    customer: CustomerContext
    product: ProductContext
    user_message: str
    objection_examples: list[str] = Field(default_factory=list)
    metadata: dict[str, str] = Field(default_factory=dict)


class ConversationReplyResponse(BaseModel):
    reply: str
    state: ConversationState
    suggested_action: str
    bounded_llm_fallback_audit: dict[str, Any] | None = None


class RealtimeSessionRequest(BaseModel):
    language: str = Field(default="uk", description="Мова діалогу")
    realtime_voice: str | None = Field(default=None, description="Голос OpenAI Realtime")
    customer: CustomerContext
    product: ProductContext
    objection_examples: list[str] = Field(default_factory=list)


class RealtimeConnectRequest(RealtimeSessionRequest):
    sdp: str = Field(..., description="Browser SDP offer")


class RealtimeTokenResponse(BaseModel):
    client_secret: str
    expires_at: int | None = None
    session_config: dict = Field(default_factory=dict)


class RealtimeConnectResponse(BaseModel):
    answer_sdp: str
    call_id: str | None = None
    session_config: dict = Field(default_factory=dict)


class VoiceOption(BaseModel):
    voice_id: str
    name: str
    category: str | None = None
    description: str | None = None
    preview_url: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    verified_languages: list[str] = Field(default_factory=list)


class VoiceListResponse(BaseModel):
    voices: list[VoiceOption] = Field(default_factory=list)
    default_voice_id: str | None = None


class SpeechSynthesisRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Текст для озвучки")
    voice_id: str | None = Field(default=None, description="ID голоса ElevenLabs")
    voice_profile: str | None = Field(default=None, description="Профиль настроек голоса: stable, natural, sales-soft")
    language: str = Field(default="uk", description="Мова репліки")


class SpeechTranscriptionResponse(BaseModel):
    transcript: str
    raw_transcript: str | None = None
    detected_language: str | None = None
    validation_error: str | None = None
    provider: str = "deepgram"
    first_partial_latency_ms: float | None = None
    first_committed_latency_ms: float | None = None
    final_transcript_latency_ms: float | None = None


class BinotelWebhookUrlsResponse(BaseModel):
    push_url: str
    call_settings_url: str
    call_completed_url: str


class BinotelIntegrationStatusResponse(BaseModel):
    api_credentials_configured: bool = False
    webhook_base_url_configured: bool = False
    webhook_urls: BinotelWebhookUrlsResponse | None = None
    sip_ready: bool = False
    sip_missing: list[str] = Field(default_factory=list)
    sip_summary: dict[str, str] = Field(default_factory=dict)


class BinotelSipRuntimeConfigResponse(BaseModel):
    registration_mode: str = "registration-based-trunk"
    ready: bool = False
    line_number: str | None = None
    internal_number: str | None = None
    sip_host: str | None = None
    sip_domain: str | None = None
    sip_port: int
    sip_username: str | None = None
    password_configured: bool = False
    transport: str
    codec: str
    rtp_port_range: str
    caller_number_format: str = "0XXXXXXXXX"
    server_country: str | None = None
    server_ip: str | None = None
    registration_uri: str | None = None
    api_urls: dict[str, str] = Field(default_factory=dict)
    required_runtime_capabilities: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class BinotelWebhookEventResponse(BaseModel):
    ok: bool = True
    event_id: str
    event_type: str
    saved_to: str
    general_call_id: str | None = None
    external_number: str | None = None
    internal_number: str | None = None
    pbx_number: str | None = None
    call_type: str | None = None
    disposition: str | None = None
    customer_name: str | None = None
    matched_order_ids: list[str] = Field(default_factory=list)
    call_outcome: str | None = None
    call_result_saved_to: str | None = None
    order_status_saved_to: list[str] = Field(default_factory=list)


class BinotelCallSettingsCustomerData(BaseModel):
    name: str | None = None
    description: str | None = None
    assignedToEmployeeEmail: str | None = None
    linkToCrmUrl: str | None = None
    linkToCrmTitle: str | None = None


class BinotelCallSettingsRouteData(BaseModel):
    type: str
    id: str


class BinotelCallSettingsResponse(BaseModel):
    customerData: BinotelCallSettingsCustomerData | None = None
    routeData: BinotelCallSettingsRouteData | None = None
    variables: dict[str, str] = Field(default_factory=dict)


class BinotelOrderStatusRecord(BaseModel):
    timestamp_utc: str
    source: str = "binotel"
    event_type: str
    event_id: str
    order_id: str
    general_call_id: str | None = None
    external_number: str | None = None
    internal_number: str | None = None
    pbx_number: str | None = None
    call_type: str | None = None
    disposition: str | None = None
    call_outcome: str | None = None
    customer_name: str | None = None


class BinotelOrderStatusListResponse(BaseModel):
    order_id: str
    statuses: list[BinotelOrderStatusRecord] = Field(default_factory=list)


class BinotelSetupGuideResponse(BaseModel):
    support_email: str = "support@binotel.ua"
    webhook_urls: BinotelWebhookUrlsResponse | None = None
    missing_requirements: list[str] = Field(default_factory=list)
    checklist: list[str] = Field(default_factory=list)
    support_request_subject: str
    support_request_body: str


class BinotelOutboundCallCreateRequest(BaseModel):
    order_id: str | None = Field(default=None, description="ID замовлення для завантаженого контексту")
    phone: str | None = Field(default=None, description="Телефон клієнта, якщо старт без order_id")
    full_name: str | None = Field(default=None, description="Ім'я клієнта для ручного запуску")
    language: str = Field(default="uk", description="Мова старту діалогу")
    product_name: str | None = Field(default=None, description="Назва товару для ручного запуску")
    price_uah: float | None = Field(default=None, gt=0, description="Ціна товару для ручного запуску")
    product_description: str = Field(default="", description="Опис товару для ручного запуску")
    improved_model_name: str | None = Field(default=None, description="Назва покращеної моделі")
    improved_model_description: str | None = Field(default=None, description="Опис покращеної моделі")
    improved_model_price_uah: float | None = Field(default=None, gt=0, description="Ціна покращеної моделі")
    city: str | None = Field(default=None, description="Місто доставки")
    delivery_method: str | None = Field(default=None, description="Відомий спосіб доставки")
    delivery_branch: str | None = Field(default=None, description="Відоме відділення")
    delivery_address: str | None = Field(default=None, description="Відома адреса доставки")
    payment_method: str | None = Field(default=None, description="Відомий спосіб оплати")
    objection_examples: list[str] = Field(default_factory=list, description="Типові заперечення")
    method: BinotelCallStartMethod | None = Field(default=None, description="Метод запуску дзвінка Binotel")
    internal_number: str | None = Field(default=None, description="Внутрішня лінія Binotel")
    external_number_1: str | None = Field(default=None, description="Перша зовнішня сторона для external-to-external")
    external_number_2: str | None = Field(default=None, description="Друга зовнішня сторона для external-to-external")
    phone_number: str | None = Field(default=None, description="Номер, який потрібно показувати / використовувати як лінію")
    limit_call_time: int | None = Field(default=None, ge=1, description="Обмеження дзвінка в секундах")
    campaign_id: str | None = Field(default=None, description="ID кампанії для трекінгу")
    metadata: dict[str, str] = Field(default_factory=dict, description="Додаткові дані для внутрішнього трекінгу")


class BinotelOutboundCallCreateResponse(BaseModel):
    status: str
    method: str
    general_call_id: str
    order_id: str | None = None
    phone: str | None = None
    formatted_phone: str | None = None
    internal_number: str | None = None
    tracking_saved_to: str | None = None
    raw_response: dict = Field(default_factory=dict)


class BinotelCallDetailsResponse(BaseModel):
    general_call_id: str
    raw_response: dict = Field(default_factory=dict)
    call_details: dict = Field(default_factory=dict)


class BinotelCallHangupResponse(BaseModel):
    status: str
    general_call_id: str
    raw_response: dict = Field(default_factory=dict)


class BinotelSipBridgeBootstrapRequest(BaseModel):
    session_id: str | None = Field(default=None, description="ID сессии SIP runtime, если уже известен")
    order_id: str | None = Field(default=None, description="ID замовлення, якщо вже відомий")
    general_call_id: str | None = Field(default=None, description="generalCallID з Binotel")
    external_number: str | None = Field(default=None, description="Телефон клієнта для fallback-матчингу")
    customer_name: str | None = Field(default=None, description="Ім'я клієнта, якщо відомо SIP runtime")
    campaign_id: str | None = Field(default=None, description="ID кампанії, якщо виклик стартує з кампанії")
    metadata: dict[str, str] = Field(default_factory=dict, description="Дані runtime для трекінгу")


class BinotelSipBridgeBootstrapResponse(BaseModel):
    provider: str = "binotel-sip-bridge"
    session_id: str
    order_id: str
    general_call_id: str | None = None
    phone: str | None = None
    formatted_phone: str | None = None
    internal_number: str | None = None
    line_number: str | None = None
    customer_name: str | None = None
    language: str = "uk"
    customer: CustomerContext
    product: ProductContext
    objection_examples: list[str] = Field(default_factory=list)
    conversation_start: ConversationStartResponse
    speech_config: dict[str, str] = Field(default_factory=dict)
    api_urls: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, str] = Field(default_factory=dict)


class BinotelSipBridgeSessionReplyRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    user_message: str = Field(..., min_length=1)


class BinotelSipBridgeSessionReplyResponse(BaseModel):
    provider: str = "binotel-sip-bridge"
    session_id: str
    order_id: str
    general_call_id: str | None = None
    reply: str
    suggested_action: str
    language: str
    speech_config: dict[str, str] = Field(default_factory=dict)
    api_urls: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, str] = Field(default_factory=dict)
    bounded_llm_fallback_audit: dict[str, Any] | None = None


class BinotelSipBridgeEventRequest(BaseModel):
    event_type: str = Field(..., min_length=1)
    session_id: str = Field(..., min_length=1)
    order_id: str | None = None
    general_call_id: str | None = None
    payload: dict = Field(default_factory=dict)


class BinotelSipBridgeEventResponse(BaseModel):
    ok: bool = True
    event_id: str
    saved_to: str
    event_type: str
    order_id: str | None = None
    general_call_id: str | None = None


class OutboundCampaignCustomerInput(BaseModel):
    order_id: str = Field(..., min_length=1, description="ID замовлення")
    language: str = Field(default="uk", description="Бажана мова старту діалогу")
    full_name: str = Field(..., min_length=1, description="ПІБ або ім'я клієнта")
    phone: str = Field(..., min_length=1, description="Телефон клієнта")
    product_name: str = Field(..., min_length=1, description="Назва товару")
    price_uah: float = Field(..., gt=0, description="Ціна товару")
    product_description: str = Field(default="", description="Короткий опис товару")
    improved_model_name: str | None = Field(
        default=None,
        description="Назва покращеної моделі для апсейлу",
    )
    improved_model_description: str | None = Field(
        default=None,
        description="Опис покращеної моделі",
    )
    improved_model_price_uah: float | None = Field(
        default=None,
        gt=0,
        description="Ціна покращеної моделі",
    )
    city: str | None = Field(default=None, description="Місто доставки")
    delivery_method: str | None = Field(default=None, description="Відомий спосіб доставки")
    delivery_branch: str | None = Field(default=None, description="Відоме відділення або поштомат")
    delivery_address: str | None = Field(default=None, description="Відома адреса доставки")
    payment_method: str | None = Field(default=None, description="Відомий спосіб оплати")
    objection_examples: list[str] = Field(
        default_factory=list,
        description="Типові заперечення по цьому сегменту клієнтів",
    )


class OutboundCampaignCreateRequest(BaseModel):
    campaign_name: str = Field(..., min_length=1, description="Назва пачки або кампанії")
    source: str = Field(default="manual", description="Джерело завантаження бази")
    customers: list[OutboundCampaignCustomerInput] = Field(
        ...,
        min_length=1,
        description="Список клієнтів для підготовки до обзвону",
    )


class OutboundCampaignLeadSummary(BaseModel):
    order_id: str
    full_name: str
    phone: str
    language: str = "uk"
    status: str = "prepared"
    conversation_context_saved: bool = True


class OutboundCampaignCreateResponse(BaseModel):
    campaign_id: str
    campaign_name: str
    customer_count: int
    source: str
    status: str = "prepared"
    saved_to: str
    export_csv_path: str | None = None
    leads: list[OutboundCampaignLeadSummary] = Field(default_factory=list)


class OutboundCampaignDetailsResponse(BaseModel):
    campaign_id: str
    campaign_name: str
    source: str
    status: str
    created_at_utc: str
    saved_to: str
    export_csv_path: str | None = None
    customers: list[OutboundCampaignCustomerInput] = Field(default_factory=list)


class BinotelCampaignLaunchRequest(BaseModel):
    order_ids: list[str] = Field(default_factory=list, description="Если пусто, запускаются все лиды кампании")
    limit: int | None = Field(default=None, ge=1, description="Ограничить число стартуемых лидов")
    method: BinotelCallStartMethod | None = Field(default=None, description="Метод запуска Binotel")
    internal_number: str | None = Field(default=None, description="Внутренняя линия Binotel")
    phone_number: str | None = Field(default=None, description="Номер линии для external-to-external")


class BinotelCampaignLaunchResponse(BaseModel):
    campaign_id: str
    requested_order_count: int
    initiated_count: int
    skipped_order_ids: list[str] = Field(default_factory=list)
    calls: list[BinotelOutboundCallCreateResponse] = Field(default_factory=list)


class RetellAgentSummary(BaseModel):
    agent_id: str
    agent_name: str | None = None
    voice_id: str | None = None
    llm_websocket_url: str | None = None
    language: str | None = None
    is_published: bool = False


class RetellAgentListResponse(BaseModel):
    agents: list[RetellAgentSummary] = Field(default_factory=list)


class RetellPhoneNumberSummary(BaseModel):
    phone_number: str
    nickname: str | None = None
    inbound_agent_id: str | None = None
    outbound_agent_id: str | None = None


class RetellPhoneNumberListResponse(BaseModel):
    phone_numbers: list[RetellPhoneNumberSummary] = Field(default_factory=list)


class RetellCreateCallRequest(BaseModel):
    from_number: str = Field(..., min_length=1)
    to_number: str = Field(..., min_length=1)
    override_agent_id: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    retell_llm_dynamic_variables: dict[str, str] = Field(default_factory=dict)


class RetellCreateCallResponse(BaseModel):
    call_id: str
    call_status: str | None = None
    from_number: str | None = None
    to_number: str | None = None
    agent_id: str | None = None
    agent_name: str | None = None
