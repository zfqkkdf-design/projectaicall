from functools import lru_cache

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "AI Sales Call Prototype"
    default_language: str = "uk"
    llm_provider: str = "openai"
    fast_voice_policy: bool = False
    bounded_llm_fallback_enabled: bool = False
    runtime_latency_instrumentation: bool = False
    openai_api_key: str | None = None
    openai_model: str = "gpt-4.1-mini"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-3-5-sonnet-latest"
    openai_realtime_model: str = "gpt-realtime-2"
    openai_realtime_voice: str = "marin"
    openai_realtime_transcription_model: str = "gpt-realtime-whisper"
    openai_realtime_base_url: str = "https://api.openai.com/v1/realtime/calls"
    retell_api_key: str | None = None
    stt_provider: str = "deepgram"
    stt_first_turn_provider: str | None = None
    deepgram_api_key: str | None = None
    deepgram_base_url: str = "https://api.deepgram.com/v1/listen"
    deepgram_model: str = "nova-3"
    elevenlabs_api_key: str | None = None
    elevenlabs_base_url: str = "https://api.elevenlabs.io"
    elevenlabs_model_id: str = "eleven_multilingual_v2"
    elevenlabs_stt_realtime_url: str = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
    elevenlabs_stt_model: str = "scribe_v2_realtime"
    elevenlabs_stt_chunk_ms: int = 200
    elevenlabs_stt_min_stream_seconds: float = 2.2
    elevenlabs_stt_max_wait_seconds: float = 8.0
    elevenlabs_stt_pace: float = 0.0
    nova_poshta_api_key: str | None = None
    nova_poshta_api_url: str = "https://api.novaposhta.ua/v2.0/json/"
    nova_poshta_timeout_seconds: float = 4.0
    external_http_connect_timeout_seconds: float = 5.0
    external_http_read_timeout_seconds: float = 30.0
    external_http_write_timeout_seconds: float = 30.0
    external_http_pool_timeout_seconds: float = 10.0
    external_http_max_attempts: int = 3
    external_http_backoff_base_seconds: float = 0.6
    external_http_backoff_jitter_seconds: float = 0.25
    llm_request_timeout_seconds: float = 20.0
    elevenlabs_default_voice_id: str = "EXAVITQu4vr4xnSDxMaL"
    elevenlabs_default_voice_profile: str = "natural"
    elevenlabs_stability: float = 0.4
    elevenlabs_similarity_boost: float = 0.85
    elevenlabs_style: float = 0.15
    elevenlabs_use_speaker_boost: bool = True
    binotel_api_key: str | None = None
    binotel_api_secret: str | None = None
    binotel_api_base_url: str = "https://api.binotel.com/api/4.0"
    binotel_api_timeout_seconds: float = 30.0
    binotel_webhook_base_url: str | None = None
    binotel_internal_number: str | None = None
    binotel_external_line_number: str | None = None
    binotel_call_start_method: str = "internal-number-to-external-number"
    binotel_phone_format: str = "ua_national"
    binotel_call_tracking_dir: str = "data/binotel_call_tracking"
    binotel_sip_line: str | None = Field(
        default=None,
        validation_alias=AliasChoices("BINOTEL_SIP_LINE", "BINOTEL_SIP_LINE_NUMBER"),
    )
    binotel_sip_host: str | None = None
    binotel_sip_domain: str | None = None
    binotel_sip_port: int = 5060
    binotel_sip_username: str | None = None
    binotel_sip_password: str | None = None
    binotel_sip_transport: str = "UDP"
    binotel_sip_codec: str = "G711A"
    binotel_sip_rtp_port_range: str | None = Field(
        default=None,
        validation_alias=AliasChoices("BINOTEL_SIP_RTP_PORT_RANGE", "BINOTEL_RTP_PORT_RANGE"),
    )
    binotel_rtp_port_start: int | None = Field(default=None, validation_alias="BINOTEL_RTP_PORT_START")
    binotel_rtp_port_end: int | None = Field(default=None, validation_alias="BINOTEL_RTP_PORT_END")
    binotel_sip_requires_ua_ip: bool = True
    binotel_sip_server_country: str | None = None
    binotel_sip_server_ip: str | None = None
    binotel_webhook_log_dir: str = "data/binotel_webhooks"
    binotel_call_result_log_dir: str = "data/binotel_call_results"
    binotel_order_status_log_dir: str = "data/order_call_statuses"
    binotel_outbound_campaign_dir: str = "data/binotel_outbound_campaigns"
    binotel_sip_bridge_event_log_dir: str = "data/binotel_sip_bridge_events"
    binotel_sip_bridge_session_dir: str = "data/binotel_sip_bridge_sessions"
    binotel_call_settings_link_base_url: str | None = None
    binotel_assigned_employee_email: str | None = None
    demo_mode: bool = True
    conversation_log_dir: str = "data/conversation_logs"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _normalize_binotel_runtime_settings(self) -> "Settings":
        self.llm_provider = self.llm_provider.lower().strip()
        if self.llm_provider not in {"anthropic", "openai", "none"}:
            raise ValueError("llm_provider must be one of: anthropic, openai, none")
        self.stt_provider = self.stt_provider.lower().strip()
        if self.stt_provider not in {"deepgram", "elevenlabs_realtime"}:
            raise ValueError("stt_provider must be one of: deepgram, elevenlabs_realtime")
        if self.stt_first_turn_provider is not None:
            self.stt_first_turn_provider = self.stt_first_turn_provider.lower().strip() or None
        if self.stt_first_turn_provider not in {None, "deepgram", "elevenlabs_realtime"}:
            raise ValueError("stt_first_turn_provider must be one of: deepgram, elevenlabs_realtime")
        if not self.binotel_internal_number and self.binotel_sip_line:
            self.binotel_internal_number = self.binotel_sip_line
        if not self.binotel_sip_rtp_port_range:
            if self.binotel_rtp_port_start and self.binotel_rtp_port_end:
                self.binotel_sip_rtp_port_range = f"{self.binotel_rtp_port_start}-{self.binotel_rtp_port_end}"
            else:
                self.binotel_sip_rtp_port_range = "10000-20000"
        if self.binotel_sip_transport:
            self.binotel_sip_transport = self.binotel_sip_transport.upper()
        if self.binotel_sip_server_country:
            self.binotel_sip_server_country = self.binotel_sip_server_country.upper()
        if self.demo_mode and self.nova_poshta_api_key and self.nova_poshta_api_key != "test-key":
            self.nova_poshta_api_key = None
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
