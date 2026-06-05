from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models import (
    ConversationReplyRequest,
    ConversationReplyResponse,
    ConversationStartRequest,
    ConversationStartResponse,
)
from app.infra.file_store import append_jsonl, safe_path_component


class ConversationStore:
    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save_start(
        self,
        request: ConversationStartRequest,
        response: ConversationStartResponse,
    ) -> Path:
        return self._append_record(
            request.order_id,
            {
                "event": "conversation_start",
                "request": request.model_dump(),
                "response": response.model_dump(),
            },
        )

    def save_reply(
        self,
        request: ConversationReplyRequest,
        response: ConversationReplyResponse,
    ) -> Path:
        return self._append_record(
            request.state.order_id,
            {
                "event": "conversation_reply",
                "request": request.model_dump(),
                "response": response.model_dump(),
            },
        )

    def save_imported_context(
        self,
        request: ConversationStartRequest,
        *,
        campaign_id: str | None = None,
        campaign_name: str | None = None,
        source: str | None = None,
    ) -> Path:
        return self._append_record(
            request.order_id,
            {
                "event": "campaign_customer_imported",
                "campaign_id": campaign_id,
                "campaign_name": campaign_name,
                "source": source,
                "request": request.model_dump(),
            },
        )

    def load_start_request(self, order_id: str) -> ConversationStartRequest | None:
        raw_path = self.base_dir / f"{order_id}.jsonl"
        sanitized_path = self.base_dir / f"{safe_path_component(order_id)}.jsonl"
        file_path = raw_path if raw_path.exists() else sanitized_path
        if not file_path.exists():
            return None

        last_request: ConversationStartRequest | None = None
        with file_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue

                if record.get("event") not in {"conversation_start", "campaign_customer_imported"}:
                    continue

                request_payload = record.get("request")
                if not isinstance(request_payload, dict):
                    continue

                try:
                    last_request = ConversationStartRequest(**request_payload)
                except Exception:
                    continue

        return last_request

    def load_order_context(self, order_id: str) -> dict[str, Any] | None:
        request = self.load_start_request(order_id)
        if request is None:
            return None
        return request.model_dump()

    def _append_record(self, order_id: str, payload: dict[str, Any]) -> Path:
        file_path = self.base_dir / f"{safe_path_component(order_id)}.jsonl"
        record = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        append_jsonl(file_path, record)
        return file_path
