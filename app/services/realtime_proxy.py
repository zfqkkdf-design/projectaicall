from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastapi import HTTPException

from app.config import Settings
from app.models import RealtimeConnectRequest, RealtimeSessionRequest
from app.prompts import SYSTEM_PROMPT_TEMPLATE, get_language_name


class RealtimeProxy:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def create_client_secret(self, request: RealtimeSessionRequest) -> dict[str, Any]:
        if not self.settings.openai_api_key:
            raise HTTPException(status_code=400, detail="OPENAI_API_KEY is not configured")

        session_config = {"session": self._build_session_config(request)}
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
        }

        response = await self._post_json_with_retries(
            url="https://api.openai.com/v1/realtime/client_secrets",
            headers=headers,
            json_body=session_config,
        )

        if response.status_code >= 400:
            raise HTTPException(
                status_code=502 if response.status_code in {502, 503, 504} else response.status_code,
                detail=self._build_error_message(response),
            )

        data = response.json()
        client_secret = data.get("value")
        if not client_secret:
            raise HTTPException(status_code=502, detail="OpenAI did not return an ephemeral client secret")

        return {
            "client_secret": client_secret,
            "expires_at": data.get("expires_at"),
            "session_config": session_config["session"],
        }

    async def create_call(self, request: RealtimeConnectRequest) -> dict[str, Any]:
        if not self.settings.openai_api_key:
            raise HTTPException(status_code=400, detail="OPENAI_API_KEY is not configured")

        session_config = self._build_session_config(request)
        multipart_files = {
            "sdp": (None, request.sdp, "application/sdp"),
            "session": (None, self._dump_session(session_config), "application/json"),
        }

        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
        }

        response = await self._post_with_retries(headers=headers, files=multipart_files)

        if response.status_code >= 400:
            raise HTTPException(
                status_code=502 if response.status_code in {502, 503, 504} else response.status_code,
                detail=self._build_error_message(response),
            )

        location = response.headers.get("Location", "")
        call_id = location.rstrip("/").split("/")[-1] if location else None
        return {
            "answer_sdp": response.text,
            "call_id": call_id,
            "session_config": session_config,
        }

    def _build_session_config(self, request: RealtimeConnectRequest) -> dict[str, Any]:
        language = request.language.lower()
        instructions = self._build_instructions(request)
        selected_voice = request.realtime_voice or self.settings.openai_realtime_voice
        transcription_config: dict[str, Any] = {
            "model": self.settings.openai_realtime_transcription_model,
        }
        if language == "ru":
            transcription_config["language"] = "ru"

        return {
            "type": "realtime",
            "model": self.settings.openai_realtime_model,
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "turn_detection": {"type": "semantic_vad"},
                    "noise_reduction": {"type": "near_field"},
                    "transcription": transcription_config,
                },
                "output": {
                    "voice": selected_voice,
                },
            },
        }

    def _build_instructions(self, request: RealtimeConnectRequest) -> str:
        base_prompt = SYSTEM_PROMPT_TEMPLATE.format(
            language_name=get_language_name(request.language),
        )
        product = request.product
        customer = request.customer
        improved_name = product.improved_model_name or f"оновлена версія {product.name}"
        improved_desc = (
            product.improved_model_description
            or "це оновлена версія, але точних додаткових відмінностей у переданому описі зараз немає"
        )
        objections = ", ".join(request.objection_examples) or "без окремого списку"
        delivery_method = customer.delivery_method or "уточнити під час розмови"
        city = customer.city or "уточнити"

        return f"""
{base_prompt}

Контекст клієнта:
- Ім'я: {customer.name}
- Місто: {city}
- Спосіб доставки: {delivery_method}

Контекст замовлення:
- Товар: {product.name}
- Опис: {product.description or "без додаткового опису"}
- Ціна: {product.price_uah} грн
- Покращена модель: {improved_name}
- Пояснення покращення: {improved_desc}
- Ціна покращеної моделі: {product.improved_model_price_uah or "уточнюється"} грн
- Типові заперечення: {objections}

Сценарій розмови:
1. Привітайся і скажи, що телефонуєш щодо замовлення.
2. Переконайся, що клієнту зручно говорити.
3. Підтвердь замовлення.
4. Уточни місто та спосіб доставки, якщо це ще не підтверджено.
5. Запропонуй тільки покращену модель, без супутніх товарів.
6. Якщо клієнт ставить питання, відповідай коротко і предметно.
7. Якщо клієнт заперечує, м'яко знімай сумніви і не тисни занадто агресивно.
8. У фіналі або зафіксуй апсейл, або залиш поточну модель і чемно заверш дзвінок.

Додаткові правила:
- говори короткими природними фразами;
- не вигадуй характеристики, яких немає в описі;
- не кажи, що ти AI або бот, якщо тебе про це не питають прямо;
- якщо клієнт перебиває, спокійно підлаштовуйся під діалог;
- якщо клієнт мовчить або вагається, став коротке уточнююче питання.
""".strip()

    def _dump_session(self, session: dict[str, Any]) -> str:
        import json

        return json.dumps(session, ensure_ascii=False)

    async def _post_with_retries(
        self,
        headers: dict[str, str],
        files: dict[str, tuple[None, str, str]],
    ) -> httpx.Response:
        timeout = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=30.0)
        retry_statuses = {502, 503, 504}
        last_response: httpx.Response | None = None
        last_error: httpx.HTTPError | None = None

        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        self.settings.openai_realtime_base_url,
                        headers=headers,
                        files=files,
                    )
                if response.status_code not in retry_statuses:
                    return response

                last_response = response
            except httpx.HTTPError as exc:
                last_error = exc

            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))

        if last_response is not None:
            return last_response

        raise HTTPException(
            status_code=502,
            detail=f"Не вдалося підключитися до OpenAI Realtime: {last_error}",
        )

    async def _post_json_with_retries(
        self,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, Any],
    ) -> httpx.Response:
        timeout = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=30.0)
        retry_statuses = {502, 503, 504}
        last_response: httpx.Response | None = None
        last_error: httpx.HTTPError | None = None

        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        url,
                        headers=headers,
                        json=json_body,
                    )
                if response.status_code not in retry_statuses:
                    return response

                last_response = response
            except httpx.HTTPError as exc:
                last_error = exc

            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))

        if last_response is not None:
            return last_response

        raise HTTPException(
            status_code=502,
            detail=f"Не вдалося підключитися до OpenAI Realtime: {last_error}",
        )

    def _build_error_message(self, response: httpx.Response) -> str:
        content_type = response.headers.get("content-type", "")
        response_text = response.text or ""

        if response.status_code == 504:
            return (
                "OpenAI Realtime тимчасово не відповів (504 Gateway Timeout). "
                "Це збій на стороні OpenAI/Cloudflare. Спробуйте ще раз через 10-30 секунд."
            )

        if "application/json" in content_type:
            return response_text

        return (
            f"OpenAI Realtime повернув помилку {response.status_code}. "
            "Спробуйте ще раз пізніше."
        )
