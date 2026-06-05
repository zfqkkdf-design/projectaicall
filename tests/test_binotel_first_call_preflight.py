from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_first_call_preflight import check_runtime_config, run_preflight


class FirstCallPreflightTests(unittest.TestCase):
    def test_check_runtime_config_accepts_ready_udp_runtime(self):
        payload = {
            "ready": True,
            "transport": "UDP",
            "sip_port": 5060,
            "registration_uri": "sip:6jupwche@sip9.binotel.com:5060;transport=udp",
            "blockers": [],
        }

        with patch("scripts.binotel_first_call_preflight.httpx.Client", return_value=_FakeClient(payload)):
            check, returned_payload = check_runtime_config("http://127.0.0.1:8014")

        self.assertTrue(check.ok)
        self.assertEqual(returned_payload["sip_port"], 5060)

    def test_check_runtime_config_rejects_blocked_runtime(self):
        payload = {
            "ready": False,
            "transport": "UDP",
            "sip_port": 5060,
            "registration_uri": "",
            "blockers": ["missing password"],
        }

        with patch("scripts.binotel_first_call_preflight.httpx.Client", return_value=_FakeClient(payload)):
            check, _ = check_runtime_config("http://127.0.0.1:8014")

        self.assertFalse(check.ok)

    def test_run_preflight_reports_go_when_all_required_checks_pass(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir)
            (session_dir / "transport-supervisor").mkdir(parents=True)
            (session_dir / "media" / "playback-spool").mkdir(parents=True)
            (session_dir / "baresip-dumps").mkdir(parents=True)

            (session_dir / "transport-supervisor" / "transport-state.json").write_text(
                json.dumps(
                    {
                        "reginfo": {
                            "agents": [
                                {
                                    "aor": "sip:6jupwche@sip9.binotel.com:5060",
                                    "status": "Registered",
                                    "expires": "119s",
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            (session_dir / "media" / "assistant-opening.wav").write_bytes(b"wav")
            (session_dir / "media" / "playback-spool" / "latest-assistant.wav").write_bytes(b"wav")
            (session_dir / "worker-state.json").write_text("{}", encoding="utf-8")

            with (
                patch(
                    "scripts.binotel_first_call_preflight.check_backend_health",
                    return_value=_check("backend_health", True, "ok"),
                ),
                patch(
                    "scripts.binotel_first_call_preflight.check_binotel_status",
                    return_value=(_check("binotel_status", True, "ok"), {}),
                ),
                patch(
                    "scripts.binotel_first_call_preflight.check_runtime_config",
                    return_value=(_check("sip_runtime_config", True, "ok"), {}),
                ),
            ):
                result = run_preflight("http://127.0.0.1:8014", session_dir)

            self.assertTrue(result["go_for_live_call"])

    def test_run_preflight_reports_no_go_when_transport_state_is_bad(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir)
            (session_dir / "transport-supervisor").mkdir(parents=True)
            (session_dir / "media" / "playback-spool").mkdir(parents=True)
            (session_dir / "baresip-dumps").mkdir(parents=True)

            (session_dir / "transport-supervisor" / "transport-state.json").write_text(
                json.dumps(
                    {
                        "reginfo": {
                            "agents": [
                                {
                                    "aor": "sip:6jupwche@sip9.binotel.com:5060",
                                    "status": "zzz",
                                    "expires": "0s",
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            (session_dir / "media" / "assistant-opening.wav").write_bytes(b"wav")
            (session_dir / "media" / "playback-spool" / "latest-assistant.wav").write_bytes(b"wav")

            with (
                patch(
                    "scripts.binotel_first_call_preflight.check_backend_health",
                    return_value=_check("backend_health", True, "ok"),
                ),
                patch(
                    "scripts.binotel_first_call_preflight.check_binotel_status",
                    return_value=(_check("binotel_status", True, "ok"), {}),
                ),
                patch(
                    "scripts.binotel_first_call_preflight.check_runtime_config",
                    return_value=(_check("sip_runtime_config", True, "ok"), {}),
                ),
            ):
                result = run_preflight("http://127.0.0.1:8014", session_dir)

            self.assertFalse(result["go_for_live_call"])
            bad_check = next(item for item in result["checks"] if item["name"] == "transport_state")
            self.assertFalse(bad_check["ok"])


def _check(name: str, ok: bool, details: str):
    from scripts.binotel_first_call_preflight import CheckResult

    return CheckResult(name=name, ok=ok, details=details)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, path):
        return _FakeResponse(self._payload)


if __name__ == "__main__":
    unittest.main()
