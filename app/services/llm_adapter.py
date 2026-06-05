from __future__ import annotations

import logging
import time
from typing import Any

from app.config import Settings

logger = logging.getLogger(__name__)


class RuntimeLLMAdapter:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.provider = settings.llm_provider
        self.model = self._resolve_model()
        self._client = self._build_provider_client()

    @property
    def available(self) -> bool:
        return self._client is not None and bool(self.model)

    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int = 800,
    ) -> str:
        if not self.available:
            raise RuntimeError(f"LLM provider '{self.provider}' is not available")
        start = time.perf_counter()
        if self.provider == "anthropic":
            try:
                return self._generate_with_anthropic(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_output_tokens=max_output_tokens,
                )
            finally:
                logger.info(
                    "llm_call_finished",
                    extra={"provider": "anthropic", "duration_ms": (time.perf_counter() - start) * 1000},
                )
        if self.provider == "openai":
            try:
                return self._generate_with_openai(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_output_tokens=max_output_tokens,
                )
            finally:
                logger.info(
                    "llm_call_finished",
                    extra={"provider": "openai", "duration_ms": (time.perf_counter() - start) * 1000},
                )
        raise RuntimeError(f"Unsupported llm_provider: {self.provider}")

    def _resolve_model(self) -> str | None:
        if self.provider == "anthropic":
            return self.settings.anthropic_model
        if self.provider == "openai":
            return self.settings.openai_model
        return None

    def _build_provider_client(self) -> Any | None:
        if self.provider == "none":
            return None
        if self.provider == "anthropic":
            if not self.settings.anthropic_api_key:
                return None
            try:
                from anthropic import Anthropic
            except ImportError:
                logger.warning("Anthropic SDK is not installed; anthropic runtime provider is unavailable")
                return None
            try:
                return Anthropic(
                    api_key=self.settings.anthropic_api_key,
                    timeout=self.settings.llm_request_timeout_seconds,
                )
            except TypeError:
                return Anthropic(api_key=self.settings.anthropic_api_key)
        if self.provider == "openai":
            if not self.settings.openai_api_key:
                return None
            try:
                from openai import OpenAI
            except ImportError:
                logger.warning("OpenAI SDK is not installed; openai runtime provider is unavailable")
                return None
            try:
                return OpenAI(
                    api_key=self.settings.openai_api_key,
                    timeout=self.settings.llm_request_timeout_seconds,
                )
            except TypeError:
                return OpenAI(api_key=self.settings.openai_api_key)
        logger.warning("Unsupported llm_provider '%s'; runtime LLM disabled", self.provider)
        return None

    def _generate_with_openai(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> str:
        response = self._client.responses.create(
            model=self.model,
            input=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_output_tokens=max_output_tokens,
        )
        return str(getattr(response, "output_text", "") or "").strip()

    def _generate_with_anthropic(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> str:
        response = self._client.messages.create(
            model=self.model,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            max_tokens=max_output_tokens,
        )
        chunks: list[str] = []
        for block in getattr(response, "content", []):
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
        return "\n".join(chunks).strip()
