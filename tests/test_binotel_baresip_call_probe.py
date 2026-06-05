import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_baresip_call_probe import probe_call, summarize_transport_state


class _FakeCtrlClient:
    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None

    def send_command(self, command: str, params: str):
        class _Response:
            raw = {"response": True, "ok": True, "data": f"{command}:{params}"}

        return _Response()


class BinotelBaresipCallProbeTests(unittest.TestCase):
    def test_summarize_transport_state_flags_unregistered_agent(self):
        summary, blockers = summarize_transport_state(
            {
                "reginfo": {
                    "agents": [
                        {
                            "aor": "sip:bot@sip9.binotel.com:5061",
                            "status": "zzz",
                            "expires": "0s",
                        }
                    ]
                }
            }
        )

        self.assertEqual(summary["status"], "zzz")
        self.assertTrue(blockers)

    def test_probe_call_returns_planned_command_without_execute(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "transport-state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "reginfo": {
                            "agents": [
                                {
                                    "aor": "sip:bot@sip9.binotel.com:5061",
                                    "status": "zzz",
                                    "expires": "0s",
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )

            report = probe_call(
                state_path=state_path,
                dial_target="0931660713",
                execute=False,
                allow_unregistered=False,
            )

            self.assertFalse(report.ready_for_dial)
            self.assertEqual(report.planned_command, {"command": "dial", "params": "0931660713"})
            self.assertIsNone(report.executed_response)

    def test_probe_call_execute_requires_override_for_unregistered_state(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "transport-state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "reginfo": {
                            "agents": [
                                {
                                    "aor": "sip:bot@sip9.binotel.com:5061",
                                    "status": "zzz",
                                    "expires": "0s",
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(RuntimeError):
                probe_call(
                    state_path=state_path,
                    dial_target="0931660713",
                    execute=True,
                    allow_unregistered=False,
                )

            with patch("scripts.binotel_baresip_call_probe.BaresipCtrlTcpClient", _FakeCtrlClient):
                report = probe_call(
                    state_path=state_path,
                    dial_target="0931660713",
                    execute=True,
                    allow_unregistered=True,
                )

            self.assertIsNotNone(report.executed_response)
            self.assertTrue(report.executed_response["ok"])


if __name__ == "__main__":
    unittest.main()
