from __future__ import annotations

from fastapi import HTTPException

from app.config import Settings
from app.infra.http_clients import get_shared_async_client
from app.infra.http_policy import async_request_with_retries
from app.models import (
    RetellAgentSummary,
    RetellCreateCallRequest,
    RetellCreateCallResponse,
    RetellPhoneNumberSummary,
)


class RetellService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _headers(self) -> dict[str, str]:
        if not self.settings.retell_api_key:
            raise HTTPException(status_code=400, detail="RETELL_API_KEY is not configured")
        return {"Authorization": f"Bearer {self.settings.retell_api_key}"}

    async def list_agents(self) -> list[RetellAgentSummary]:
        headers = self._headers()
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="GET",
            url="https://api.retellai.com/list-agents",
            headers=headers,
            timeout=30.0,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="retell.list_agents",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        data = response.json()
        items = data if isinstance(data, list) else data.get("items", [])
        agents: list[RetellAgentSummary] = []
        for item in items:
            agents.append(
                RetellAgentSummary(
                    agent_id=item.get("agent_id", ""),
                    agent_name=item.get("agent_name"),
                    voice_id=item.get("voice_id"),
                    llm_websocket_url=item.get("llm_websocket_url"),
                    language=item.get("language"),
                    is_published=bool(item.get("is_published", False)),
                )
            )
        return agents

    async def list_phone_numbers(self) -> list[RetellPhoneNumberSummary]:
        headers = self._headers()
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="GET",
            url="https://api.retellai.com/v2/list-phone-numbers",
            headers=headers,
            timeout=30.0,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="retell.list_phone_numbers",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        data = response.json()
        items = data if isinstance(data, list) else data.get("items", [])
        numbers: list[RetellPhoneNumberSummary] = []
        for item in items:
            numbers.append(
                RetellPhoneNumberSummary(
                    phone_number=item.get("phone_number", ""),
                    nickname=item.get("nickname"),
                    inbound_agent_id=item.get("inbound_agent_id"),
                    outbound_agent_id=item.get("outbound_agent_id"),
                )
            )
        return numbers

    async def create_phone_call(self, payload: RetellCreateCallRequest) -> RetellCreateCallResponse:
        headers = self._headers()
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="POST",
            url="https://api.retellai.com/v2/create-phone-call",
            headers={**headers, "Content-Type": "application/json"},
            json_body=payload.model_dump(exclude_none=True),
            timeout=30.0,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="retell.create_phone_call",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        data = response.json()
        return RetellCreateCallResponse(
            call_id=data.get("call_id", ""),
            call_status=data.get("call_status"),
            from_number=data.get("from_number"),
            to_number=data.get("to_number"),
            agent_id=data.get("agent_id"),
            agent_name=data.get("agent_name"),
        )
