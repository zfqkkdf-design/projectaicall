from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.infra.file_store import atomic_write_json, safe_path_component

class BinotelSipBridgeSessionStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save_session(self, session_id: str, payload: dict[str, Any]) -> Path:
        file_path = self.base_dir / f"{safe_path_component(session_id)}.json"
        atomic_write_json(file_path, payload)
        return file_path

    def load_session(self, session_id: str) -> dict[str, Any] | None:
        raw_path = self.base_dir / f"{session_id}.json"
        sanitized_path = self.base_dir / f"{safe_path_component(session_id)}.json"
        file_path = raw_path if raw_path.exists() else sanitized_path
        if not file_path.exists():
            return None
        try:
            return json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
