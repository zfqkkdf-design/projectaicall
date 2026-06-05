import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_baresip_ctrl_tcp import decode_netstring_from_socket, encode_netstring
from scripts.binotel_baresip_supervisor import (
    BIG_CALL_DEADLINE_CONFIG,
    FAST_PLAYBACK_LISTEN_WINDOW_SECONDS,
    is_registration_ready,
    get_message_listen_window_seconds,
    monitor_playback_spool,
    parse_reginfo_payload,
    run_supervisor,
    update_session_accept_audio_window,
)


class BaresipCtrlTcpTests(unittest.TestCase):
    def test_encode_and_decode_netstring_roundtrip(self):
        left, right = socket.socketpair()
        try:
            payload = {"command": "reginfo", "params": "", "token": "abc"}
            left.sendall(encode_netstring(json.dumps(payload).encode("utf-8")))
            decoded = json.loads(decode_netstring_from_socket(right).decode("utf-8"))
            self.assertEqual(decoded, payload)
        finally:
            left.close()
            right.close()

    def test_monitor_playback_spool_writes_log_on_change(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            latest = session_dir / "media" / "playback-spool" / "latest-assistant.wav"
            latest.parent.mkdir(parents=True, exist_ok=True)
            latest.write_bytes(b"RIFF")
            latest.touch()
            import os
            import time

            old_time = time.time() - 1
            os.utime(latest, (old_time, old_time))
            log_path = session_dir / "transport-supervisor" / "playback-updates.jsonl"

            last_seen = monitor_playback_spool(session_dir, log_path, None)

            self.assertIsNotNone(last_seen)
            content = log_path.read_text(encoding="utf-8").strip()
            self.assertIn("playback_spool_updated", content)

    def test_parse_reginfo_payload_extracts_agents(self):
        payload = "\n--- User Agents (1) ---\n> sip:6jupwche@sip9.binotel.com:5061         zzz  Expires 0s\n\n"

        parsed = parse_reginfo_payload(payload)

        self.assertEqual(len(parsed["agents"]), 1)
        self.assertEqual(parsed["agents"][0]["aor"], "sip:6jupwche@sip9.binotel.com:5061")
        self.assertEqual(parsed["agents"][0]["status"], "zzz")
        self.assertEqual(parsed["agents"][0]["expires"], "0s")

    def test_is_registration_ready_requires_live_agent_and_nonzero_expiry(self):
        self.assertFalse(is_registration_ready(None))
        self.assertFalse(is_registration_ready({"agents": []}))
        self.assertFalse(
            is_registration_ready(
                {"agents": [{"aor": "sip:test@example.com", "status": "zzz", "expires": "0s"}]}
            )
        )
        self.assertTrue(
            is_registration_ready(
                {"agents": [{"aor": "sip:test@example.com", "status": "OK", "expires": "3598s"}]}
            )
        )

    def test_update_session_accept_audio_window_anchors_to_call_established(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            session_dir.mkdir(parents=True, exist_ok=True)
            metadata_path = session_dir / "session-bootstrap.json"
            metadata_path.write_text(
                json.dumps(
                    {
                        "assistant_opening_duration_seconds": 7.25,
                        "assistant_opening_guard_seconds": 0.8,
                        "await_call_established_for_audio": True,
                        "accept_audio_after_ts": None,
                        "max_opening_accept_delay_seconds": 4.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            updated = update_session_accept_audio_window(session_dir, call_established_ts=100.0)

            self.assertIsNotNone(updated)
            self.assertEqual(updated["call_established_ts"], 100.0)
            self.assertEqual(updated["accept_audio_after_ts"], 104.0)
            persisted = json.loads(metadata_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["accept_audio_after_ts"], 104.0)

    def test_update_session_accept_audio_window_preserves_earlier_provisional_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            session_dir.mkdir(parents=True, exist_ok=True)
            metadata_path = session_dir / "session-bootstrap.json"
            metadata_path.write_text(
                json.dumps(
                    {
                        "assistant_opening_duration_seconds": 7.25,
                        "assistant_opening_guard_seconds": 0.8,
                        "await_call_established_for_audio": True,
                        "accept_audio_after_ts": 98.5,
                        "provisional_accept_audio_after_ts": 98.5,
                        "max_opening_accept_delay_seconds": 4.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            updated = update_session_accept_audio_window(session_dir, call_established_ts=100.0)

            self.assertIsNotNone(updated)
            self.assertEqual(updated["call_established_ts"], 100.0)
            self.assertEqual(updated["accept_audio_after_ts"], 98.5)

    def test_get_message_listen_window_seconds_uses_fast_window_after_followup(self):
        self.assertEqual(
            get_message_listen_window_seconds(followup_sent=True, followup_command="ausrc"),
            FAST_PLAYBACK_LISTEN_WINDOW_SECONDS,
        )
        self.assertEqual(
            get_message_listen_window_seconds(followup_sent=False, followup_command="ausrc"),
            0.5,
        )

    def test_run_supervisor_waits_for_registration_before_dial(self):
        class _FakeClock:
            def __init__(self) -> None:
                self.current = 1000.0

            def time(self) -> float:
                self.current += 0.02
                return self.current

            def sleep(self, seconds: float) -> None:
                self.current += seconds

        class _FakeResponse:
            def __init__(self, *, ok: bool = True, data: str = "") -> None:
                self.raw = {"ok": ok, "data": data}

        class _FakeClient:
            def __init__(self) -> None:
                self.calls: list[str] = []
                self.poll_count = 0

            def send_command(self, command: str, params: str):
                self.calls.append(command)
                if command == "reginfo":
                    self.poll_count += 1
                    if self.poll_count == 1:
                        return _FakeResponse(
                            data="--- User Agents (1) ---\n> sip:test@example.com zzz Expires 0s\n"
                        )
                    return _FakeResponse(
                        data="--- User Agents (1) ---\n> sip:test@example.com OK Expires 3598s\n"
                    )
                return _FakeResponse()

            def collect_messages(self, timeout_seconds: float):
                return []

        class _FakeCtrlTcpContext:
            def __init__(self, fake_client: _FakeClient) -> None:
                self.fake_client = fake_client

            def __enter__(self) -> _FakeClient:
                return self.fake_client

            def __exit__(self, exc_type, exc, tb) -> bool:
                return False

        class _FakeProcess:
            def poll(self):
                return 0

            def wait(self, timeout: float | None = None):
                return 0

            def terminate(self) -> None:
                return None

            def kill(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            profile_dir = session_dir / "profile"
            session_dir.mkdir(parents=True, exist_ok=True)
            profile_dir.mkdir(parents=True, exist_ok=True)
            fake_clock = _FakeClock()
            fake_client = _FakeClient()
            with (
                patch("scripts.binotel_baresip_supervisor.build_launch_command", return_value=["baresip"]),
                patch("scripts.binotel_baresip_supervisor.wait_for_ctrl_tcp", return_value=None),
                patch("scripts.binotel_baresip_supervisor.monitor_playback_spool", return_value=(None, False)),
                patch("scripts.binotel_baresip_supervisor.subprocess.Popen", return_value=_FakeProcess()),
                patch(
                    "scripts.binotel_baresip_supervisor.BaresipCtrlTcpClient",
                    side_effect=lambda *args, **kwargs: _FakeCtrlTcpContext(fake_client),
                ),
                patch("scripts.binotel_baresip_supervisor.time.time", side_effect=fake_clock.time),
                patch("scripts.binotel_baresip_supervisor.time.sleep", side_effect=fake_clock.sleep),
            ):
                run_supervisor(
                    profile_dir=profile_dir,
                    session_dir=session_dir,
                    ctrl_host="127.0.0.1",
                    ctrl_port=4444,
                    startup_timeout=1.0,
                    run_seconds=0.5,
                    command="dial",
                    params="0662315413",
                    poll_command="reginfo",
                    poll_interval=0.0,
                )

        self.assertEqual(fake_client.calls[:3], ["reginfo", "reginfo", "dial"])

    def test_run_supervisor_big_call_deadline_config_does_not_swallow_missing_keyword_only_args(self):
        class _FakeClock:
            def __init__(self) -> None:
                self.current = 2000.0

            def time(self) -> float:
                self.current += 0.03
                return self.current

            def sleep(self, seconds: float) -> None:
                self.current += seconds

        class _FakeResponse:
            def __init__(self, *, ok: bool = True, data: str = "") -> None:
                self.raw = {"ok": ok, "data": data}

        class _Msg:
            def __init__(self, raw: dict[str, object]) -> None:
                self.raw = raw

        class _FakeClient:
            def __init__(self) -> None:
                self.calls: list[str] = []
                self.message_batches = [
                    [_Msg({"event": True, "type": "CALL_ESTABLISHED"})],
                    [_Msg({"event": True, "type": "CALL_CLOSED"})],
                ]

            def send_command(self, command: str, params: str):
                self.calls.append(command)
                if command == "reginfo":
                    return _FakeResponse(data="--- User Agents (1) ---\n> sip:test@example.com OK Expires 3598s\n")
                return _FakeResponse()

            def collect_messages(self, timeout_seconds: float):
                if self.message_batches:
                    return self.message_batches.pop(0)
                return []

        class _FakeCtrlTcpContext:
            def __init__(self, fake_client: _FakeClient) -> None:
                self.fake_client = fake_client

            def __enter__(self) -> _FakeClient:
                return self.fake_client

            def __exit__(self, exc_type, exc, tb) -> bool:
                return False

        class _FakeProcess:
            def poll(self):
                return 0

            def wait(self, timeout: float | None = None):
                return 0

            def terminate(self) -> None:
                return None

            def kill(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            profile_dir = session_dir / "profile"
            session_dir.mkdir(parents=True, exist_ok=True)
            profile_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "assistant_opening_duration_seconds": 0.1,
                        "assistant_opening_guard_seconds": 0.1,
                        "await_call_established_for_audio": True,
                        "accept_audio_after_ts": None,
                        "max_opening_accept_delay_seconds": 4.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_clock = _FakeClock()
            fake_client = _FakeClient()
            artifacts = None
            with (
                patch("scripts.binotel_baresip_supervisor.build_launch_command", return_value=["baresip"]),
                patch("scripts.binotel_baresip_supervisor.wait_for_ctrl_tcp", return_value=None),
                patch("scripts.binotel_baresip_supervisor.monitor_playback_spool", return_value=(None, False)),
                patch("scripts.binotel_baresip_supervisor.subprocess.Popen", return_value=_FakeProcess()),
                patch(
                    "scripts.binotel_baresip_supervisor.BaresipCtrlTcpClient",
                    side_effect=lambda *args, **kwargs: _FakeCtrlTcpContext(fake_client),
                ),
                patch("scripts.binotel_baresip_supervisor.time.time", side_effect=fake_clock.time),
                patch("scripts.binotel_baresip_supervisor.time.sleep", side_effect=fake_clock.sleep),
            ):
                artifacts = run_supervisor(
                    profile_dir=profile_dir,
                    session_dir=session_dir,
                    ctrl_host="127.0.0.1",
                    ctrl_port=4444,
                    startup_timeout=1.0,
                    run_seconds=0.35,
                    deadline_config=BIG_CALL_DEADLINE_CONFIG,
                    command="dial",
                    params="0662315413",
                    poll_command="reginfo",
                    poll_interval=0.0,
                    followup_command="ausrc",
                    followup_params="aufile,/tmp/fake.wav",
                    followup_event_type="CALL_ESTABLISHED",
                    followup_delay=0.0,
                )

            self.assertIsNotNone(artifacts)
            self.assertIn("dial", fake_client.calls)
            self.assertIn("ausrc", fake_client.calls)
            rows = [
                json.loads(line)
                for line in artifacts.events_log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            keyword_errors = [
                row
                for row in rows
                if row.get("kind") == "collect_messages_error"
                and row.get("error_type") == "TypeError"
                and "keyword-only" in str(row.get("error") or "")
            ]
            if keyword_errors:
                self.fail(json.dumps(keyword_errors[0], ensure_ascii=False, indent=2))

    def test_run_supervisor_logs_ctrl_disconnect_when_process_already_exited(self):
        class _FakeClient:
            def send_command(self, command: str, params: str):
                raise AssertionError("send_command should not be called")

            def collect_messages(self, timeout_seconds: float):
                raise ConnectionError("Socket closed while reading netstring length")

        class _FakeCtrlTcpContext:
            def __enter__(self) -> _FakeClient:
                return _FakeClient()

            def __exit__(self, exc_type, exc, tb) -> bool:
                return False

        class _FakeProcess:
            def poll(self):
                return 1

            def wait(self, timeout: float | None = None):
                return 1

            def terminate(self) -> None:
                return None

            def kill(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            profile_dir = session_dir / "profile"
            session_dir.mkdir(parents=True, exist_ok=True)
            profile_dir.mkdir(parents=True, exist_ok=True)
            with (
                patch("scripts.binotel_baresip_supervisor.wait_for_ctrl_tcp", return_value=None),
                patch("scripts.binotel_baresip_supervisor.monitor_playback_spool", return_value=(None, False)),
                patch("scripts.binotel_baresip_supervisor.subprocess.Popen", return_value=_FakeProcess()),
                patch(
                    "scripts.binotel_baresip_supervisor.BaresipCtrlTcpClient",
                    side_effect=lambda *args, **kwargs: _FakeCtrlTcpContext(),
                ),
            ):
                run_supervisor(
                    profile_dir=profile_dir,
                    session_dir=session_dir,
                    ctrl_host="127.0.0.1",
                    ctrl_port=4444,
                    startup_timeout=1.0,
                    run_seconds=0.5,
                    poll_command="",
                )

            events = (session_dir / "transport-supervisor" / "ctrl-events.jsonl").read_text(encoding="utf-8")
            self.assertIn('"kind": "collect_messages_error"', events)
            self.assertIn('"kind": "process_exit_detected"', events)
            self.assertIn('"error_type": "ConnectionError"', events)


if __name__ == "__main__":
    unittest.main()
