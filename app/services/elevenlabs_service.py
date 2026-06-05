from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.config import Settings
from app.infra.http_clients import get_shared_async_client
from app.infra.http_policy import async_request_with_retries
from app.models import SpeechSynthesisRequest, VoiceOption
from app.text_normalizer import normalize_tts_text


class ElevenLabsService:
    VOICE_PROFILE_NAMES = (
        "stable",
        "natural",
        "delivery-clear",
        "sales-soft",
        "closing-warm",
    )

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def list_voices(self) -> tuple[list[VoiceOption], str | None]:
        self._ensure_configured()
        headers = {"xi-api-key": self.settings.elevenlabs_api_key or ""}
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="GET",
            url=f"{self.settings.elevenlabs_base_url}/v2/voices",
            headers=headers,
            timeout=30.0,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="elevenlabs.list_voices",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        data = response.json()
        voices: list[VoiceOption] = []
        for item in data.get("voices", []):
            verified_languages = [
                lang.get("language")
                for lang in item.get("verified_languages") or []
                if isinstance(lang, dict) and lang.get("language")
            ]
            voices.append(
                VoiceOption(
                    voice_id=item.get("voice_id", ""),
                    name=item.get("name", "Unknown voice"),
                    category=item.get("category"),
                    description=item.get("description"),
                    preview_url=item.get("preview_url"),
                    labels=item.get("labels") or {},
                    verified_languages=verified_languages,
                )
            )

        voices.sort(key=self._voice_sort_key)
        default_voice_id = self._pick_default_voice_id(voices)
        return voices, default_voice_id

    async def synthesize(self, request: SpeechSynthesisRequest) -> bytes:
        self._ensure_configured()
        voice_id = request.voice_id or self.settings.elevenlabs_default_voice_id
        if not voice_id:
            raise HTTPException(status_code=400, detail="No ElevenLabs voice_id selected")

        normalized_text = normalize_tts_text(request.text, request.language.lower())
        payload = {
            "text": normalized_text,
            "model_id": self.settings.elevenlabs_model_id,
            "voice_settings": self.get_voice_settings(request.voice_profile),
        }
        headers = {
            "xi-api-key": self.settings.elevenlabs_api_key or "",
            "Accept": "audio/mpeg",
            "Content-Type": "application/json",
        }
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="POST",
            url=f"{self.settings.elevenlabs_base_url}/v1/text-to-speech/{voice_id}",
            headers=headers,
            json_body=payload,
            timeout=60.0,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="elevenlabs.synthesize",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        return response.content

    def get_voice_settings(self, profile_name: str | None = None) -> dict[str, Any]:
        profile = (profile_name or self.settings.elevenlabs_default_voice_profile or "natural").strip().lower()
        base = {
            "stability": self.settings.elevenlabs_stability,
            "similarity_boost": self.settings.elevenlabs_similarity_boost,
            "style": self.settings.elevenlabs_style,
            "use_speaker_boost": self.settings.elevenlabs_use_speaker_boost,
        }
        profiles = {
            "natural": base,
            "stable": {
                "stability": max(base["stability"], 0.68),
                "similarity_boost": max(base["similarity_boost"], 0.86),
                "style": min(base["style"], 0.08),
                "use_speaker_boost": base["use_speaker_boost"],
            },
            "delivery-clear": {
                "stability": max(base["stability"], 0.52),
                "similarity_boost": max(base["similarity_boost"], 0.9),
                "style": min(base["style"], 0.12),
                "use_speaker_boost": base["use_speaker_boost"],
            },
            "sales-soft": {
                "stability": min(max(base["stability"], 0.36), 0.44),
                "similarity_boost": min(max(base["similarity_boost"] - 0.02, 0.0), 1.0),
                "style": min(max(base["style"], 0.2), 0.24),
                "use_speaker_boost": base["use_speaker_boost"],
            },
            "closing-warm": {
                "stability": max(base["stability"], 0.48),
                "similarity_boost": max(base["similarity_boost"], 0.9),
                "style": min(max(base["style"], 0.18), 0.22),
                "use_speaker_boost": base["use_speaker_boost"],
            },
        }
        selected = profiles.get(profile)
        if selected is None:
            supported = ", ".join(self.VOICE_PROFILE_NAMES)
            raise HTTPException(status_code=400, detail=f"Unknown voice_profile '{profile}'. Supported: {supported}")
        return selected

    def _ensure_configured(self) -> None:
        if not self.settings.elevenlabs_api_key:
            raise HTTPException(status_code=400, detail="ELEVENLABS_API_KEY is not configured")

    def _pick_default_voice_id(self, voices: list[VoiceOption]) -> str | None:
        if self.settings.elevenlabs_default_voice_id:
            for voice in voices:
                if voice.voice_id == self.settings.elevenlabs_default_voice_id:
                    return voice.voice_id

        if voices:
            return voices[0].voice_id
        return None

    def _voice_sort_key(self, voice: VoiceOption) -> tuple[int, int, str]:
        is_default = 0 if voice.voice_id == self.settings.elevenlabs_default_voice_id else 1
        category_priority = {
            "professional": 0,
            "generated": 1,
            "cloned": 1,
            "premade": 2,
        }
        language_bonus = 0 if {"uk", "ru"} & set(voice.verified_languages) else 1
        return (
            is_default,
            category_priority.get((voice.category or "").lower(), 9),
            language_bonus,
            voice.name.lower(),
        )
