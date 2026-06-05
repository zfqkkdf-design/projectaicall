from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.infra.file_store import atomic_write_json, safe_path_component

class BinotelCallStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save_call(
        self,
        *,
        general_call_id: str,
        order_id: str | None,
        campaign_id: str | None,
        phone: str | None,
        formatted_phone: str | None,
        internal_number: str | None,
        method: str,
        request_payload: dict[str, Any],
        response_payload: dict[str, Any],
        metadata: dict[str, Any] | None = None,
    ) -> Path:
        record = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "general_call_id": general_call_id,
            "order_id": order_id,
            "campaign_id": campaign_id,
            "phone": phone,
            "formatted_phone": formatted_phone,
            "internal_number": internal_number,
            "method": method,
            "request_payload": request_payload,
            "response_payload": response_payload,
            "metadata": metadata or {},
        }
        file_path = self.base_dir / f"{safe_path_component(general_call_id)}.json"
        atomic_write_json(file_path, record)
        return file_path

    def get_call(self, general_call_id: str | None) -> dict[str, Any] | None:
        if not general_call_id:
            return None
        raw_path = self.base_dir / f"{general_call_id}.json"
        sanitized_path = self.base_dir / f"{safe_path_component(general_call_id)}.json"
        file_path = raw_path if raw_path.exists() else sanitized_path
        if not file_path.exists():
            return None
        try:
            return json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def find_order_id(self, general_call_id: str | None) -> str | None:
        record = self.get_call(general_call_id)
        if not record:
            return None
        order_id = record.get("order_id")
        if isinstance(order_id, str) and order_id.strip():
            return order_id.strip()
        return None
