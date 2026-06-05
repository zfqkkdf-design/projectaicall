import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_baresip_audio_worker import AudioWorkerArtifacts
from scripts.binotel_baresip_live_call import (
    END_TO_END_AUXILIARY_RUNTIME_GRACE_SECONDS,
    END_TO_END_MIN_AUXILIARY_RUNTIME_SECONDS,
    _resolve_ctrl_tcp_endpoint,
    _resolve_general_call_id,
    build_parser,
    run_live_call,
)
from scripts.binotel_baresip_media_bridge import MediaBridgeArtifacts
from scripts.binotel_baresip_supervisor import SupervisorArtifacts


class BinotelBaresipLiveCallTests(unittest.TestCase):
    def test_build_parser_defaults_preferred_direction_to_decode(self):
        parser = build_parser()
        args = parser.parse_args(["--dial-target", "+38 (066) 231-54-13"])
        self.assertEqual(args.preferred_direction, "decode")

    def test_resolve_general_call_id_generates_fresh_value_when_missing(self):
        with patch("scripts.binotel_baresip_live_call.time.time", return_value=1234.567):
            self.assertEqual(_resolve_general_call_id(None), "gc-live-1234567")
            self.assertEqual(_resolve_general_call_id(""), "gc-live-1234567")

    def test_resolve_ctrl_tcp_endpoint_picks_free_port_when_missing(self):
        with patch("scripts.binotel_baresip_live_call._pick_free_local_tcp_port", return_value=4455):
            listen, host, port = _resolve_ctrl_tcp_endpoint(None, "127.0.0.1", None)

        self.assertEqual(listen, "127.0.0.1:4455")
        self.assertEqual(host, "127.0.0.1")
        self.assertEqual(port, 4455)

    def test_run_live_call_bootstraps_dials_and_runs_worker(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            profile_dir = session_dir / "baresip-profile"
            dumps_dir = session_dir / "baresip-dumps"
            transport_dir = session_dir / "transport-supervisor"
            session_dir.mkdir(parents=True)
            profile_dir.mkdir(parents=True)
            dumps_dir.mkdir(parents=True)
            transport_dir.mkdir(parents=True)

            media_artifacts = MediaBridgeArtifacts(
                session_dir=session_dir,
                assistant_mp3_path=session_dir / "media" / "assistant-opening.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-opening.wav",
                playback_spool_dir=session_dir / "media" / "playback-spool",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                hold_audio_source_path=Path("/tmp/binotel-sip-live-001-hold.wav"),
                tx_audio_source_path=Path("/tmp/binotel-sip-live-001-tx.wav"),
                profile_dir=profile_dir,
                dumps_dir=dumps_dir,
                metadata_path=session_dir / "session-bootstrap.json",
                bootstrap_payload={"session_id": "sip-live-001", "order_id": "order-001"},
            )
            media_artifacts.metadata_path.write_text(
                '{"runtime_config": {"server_ip": "203.0.113.10", "sip_host": "45.91.130.59"}}',
                encoding="utf-8",
            )
            supervisor_artifacts = SupervisorArtifacts(
                profile_dir=profile_dir,
                session_dir=session_dir,
                events_log_path=transport_dir / "ctrl-events.jsonl",
                playback_log_path=transport_dir / "playback-updates.jsonl",
                state_path=transport_dir / "transport-state.json",
                stdout_log_path=transport_dir / "baresip-stdout.log",
                stderr_log_path=transport_dir / "baresip-stderr.log",
            )
            worker_artifact = AudioWorkerArtifacts(
                session_id="sip-live-001",
                processed_file="decode-0001.wav",
                transcript="Алло",
                assistant_reply="Добрий день",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=media_artifacts.latest_assistant_wav_path,
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            with (
                patch("scripts.binotel_baresip_live_call.prepare_media_bridge_session", return_value=media_artifacts) as prepare_mock,
                patch("scripts.binotel_baresip_live_call.run_supervisor", return_value=supervisor_artifacts) as supervisor_mock,
                patch("scripts.binotel_baresip_live_call.run_worker_loop", return_value=[worker_artifact]) as worker_mock,
                patch("scripts.binotel_baresip_live_call.sniff_rtp_to_wav_segments") as sniffer_mock,
                patch("scripts.binotel_baresip_live_call.time.time", return_value=100.0),
            ):
                sniffer_mock.return_value.saved_files = [dumps_dir / "rtp-0001-decode.wav"]
                result = run_live_call(
                    base_url="http://127.0.0.1:8016",
                    session_root=Path(tmp_dir) / "sessions",
                    dial_target="+38 (066) 231-54-13",
                    order_id="order-001",
                    general_call_id="gc-live-001",
                    external_number=None,
                    session_id=None,
                    customer_name=None,
                    campaign_id=None,
                    audio_player="aubridge,binotel-loop",
                    ctrl_tcp_listen="127.0.0.1:4444",
                    ctrl_host="127.0.0.1",
                    ctrl_port=4444,
                    startup_timeout=5.0,
                    run_seconds=20.0,
                    poll_interval=1.0,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    worker_poll_interval=2.0,
                    worker_max_iterations=5,
                    password="secret",
                    enable_sndfile=False,
                )

        prepare_mock.assert_called_once()
        supervisor_mock.assert_called_once()
        worker_mock.assert_called_once()
        self.assertEqual(result.dial_target, "+380662315413")
        self.assertEqual(result.worker_results[0].processed_file, "decode-0001.wav")
        self.assertFalse(prepare_mock.call_args.kwargs["enable_sndfile"])
        self.assertEqual(supervisor_mock.call_args.kwargs["followup_command"], "ausrc")
        self.assertIn(str(media_artifacts.tx_audio_source_path), supervisor_mock.call_args.kwargs["followup_params"])
        self.assertEqual(supervisor_mock.call_args.kwargs["followup_event_type"], "CALL_ESTABLISHED")
        self.assertEqual(result.rtp_sniffer_files, [str(dumps_dir / "rtp-0001-decode.wav")])
        self.assertIn("stop_event", worker_mock.call_args.kwargs)
        self.assertIsNotNone(worker_mock.call_args.kwargs["stop_event"])
        self.assertIn("stop_event", sniffer_mock.call_args.kwargs)
        self.assertIsNotNone(sniffer_mock.call_args.kwargs["stop_event"])
        self.assertEqual(
            sniffer_mock.call_args.kwargs["stop_at"],
            100.0 + max(
                20.0 + END_TO_END_AUXILIARY_RUNTIME_GRACE_SECONDS,
                END_TO_END_MIN_AUXILIARY_RUNTIME_SECONDS,
            ),
        )
        self.assertEqual(worker_mock.call_args.kwargs["max_iterations"], 185)

    def test_run_live_call_uses_generated_general_call_id_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            profile_dir = session_dir / "baresip-profile"
            dumps_dir = session_dir / "baresip-dumps"
            transport_dir = session_dir / "transport-supervisor"
            session_dir.mkdir(parents=True)
            profile_dir.mkdir(parents=True)
            dumps_dir.mkdir(parents=True)
            transport_dir.mkdir(parents=True)

            media_artifacts = MediaBridgeArtifacts(
                session_dir=session_dir,
                assistant_mp3_path=session_dir / "media" / "assistant-opening.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-opening.wav",
                playback_spool_dir=session_dir / "media" / "playback-spool",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                hold_audio_source_path=Path("/tmp/binotel-sip-live-001-hold.wav"),
                tx_audio_source_path=Path("/tmp/binotel-sip-live-001-tx.wav"),
                profile_dir=profile_dir,
                dumps_dir=dumps_dir,
                metadata_path=session_dir / "session-bootstrap.json",
                bootstrap_payload={"session_id": "sip-live-001", "order_id": "order-001"},
            )
            media_artifacts.metadata_path.write_text(
                '{"runtime_config": {"server_ip": "203.0.113.10", "sip_host": "45.91.130.59"}}',
                encoding="utf-8",
            )
            supervisor_artifacts = SupervisorArtifacts(
                profile_dir=profile_dir,
                session_dir=session_dir,
                events_log_path=transport_dir / "ctrl-events.jsonl",
                playback_log_path=transport_dir / "playback-updates.jsonl",
                state_path=transport_dir / "transport-state.json",
                stdout_log_path=transport_dir / "baresip-stdout.log",
                stderr_log_path=transport_dir / "baresip-stderr.log",
            )

            with (
                patch("scripts.binotel_baresip_live_call.prepare_media_bridge_session", return_value=media_artifacts) as prepare_mock,
                patch("scripts.binotel_baresip_live_call.run_supervisor", return_value=supervisor_artifacts),
                patch("scripts.binotel_baresip_live_call.run_worker_loop", return_value=[]),
                patch("scripts.binotel_baresip_live_call.sniff_rtp_to_wav_segments") as sniffer_mock,
                patch("scripts.binotel_baresip_live_call.time.time", return_value=321.0),
            ):
                sniffer_mock.return_value.saved_files = []
                run_live_call(
                    base_url="http://127.0.0.1:8016",
                    session_root=Path(tmp_dir) / "sessions",
                    dial_target="+38 (066) 231-54-13",
                    order_id="order-001",
                    general_call_id=None,
                    external_number=None,
                    session_id=None,
                    customer_name=None,
                    campaign_id=None,
                    audio_player="aubridge,binotel-loop",
                    ctrl_tcp_listen="127.0.0.1:4444",
                    ctrl_host="127.0.0.1",
                    ctrl_port=4444,
                    startup_timeout=5.0,
                    run_seconds=20.0,
                    poll_interval=1.0,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    worker_poll_interval=2.0,
                    worker_max_iterations=5,
                    password="secret",
                    enable_sndfile=False,
                )

        self.assertEqual(prepare_mock.call_args.kwargs["general_call_id"], "gc-live-321000")

    def test_run_live_call_flushes_pending_first_turn_after_worker_thread_exits(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "session"
            profile_dir = session_dir / "baresip-profile"
            dumps_dir = session_dir / "baresip-dumps"
            transport_dir = session_dir / "transport-supervisor"
            session_dir.mkdir(parents=True)
            profile_dir.mkdir(parents=True)
            dumps_dir.mkdir(parents=True)
            transport_dir.mkdir(parents=True)

            media_artifacts = MediaBridgeArtifacts(
                session_dir=session_dir,
                assistant_mp3_path=session_dir / "media" / "assistant-opening.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-opening.wav",
                playback_spool_dir=session_dir / "media" / "playback-spool",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                hold_audio_source_path=Path("/tmp/binotel-sip-live-001-hold.wav"),
                tx_audio_source_path=Path("/tmp/binotel-sip-live-001-tx.wav"),
                profile_dir=profile_dir,
                dumps_dir=dumps_dir,
                metadata_path=session_dir / "session-bootstrap.json",
                bootstrap_payload={"session_id": "sip-live-001", "order_id": "order-001"},
            )
            media_artifacts.metadata_path.write_text(
                '{"runtime_config": {"server_ip": "203.0.113.10", "sip_host": "45.91.130.59"}}',
                encoding="utf-8",
            )
            supervisor_artifacts = SupervisorArtifacts(
                profile_dir=profile_dir,
                session_dir=session_dir,
                events_log_path=transport_dir / "ctrl-events.jsonl",
                playback_log_path=transport_dir / "playback-updates.jsonl",
                state_path=transport_dir / "transport-state.json",
                stdout_log_path=transport_dir / "baresip-stdout.log",
                stderr_log_path=transport_dir / "baresip-stderr.log",
            )
            flushed_artifact = AudioWorkerArtifacts(
                session_id="sip-live-001",
                processed_file="rtp-0003-decode.wav",
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=media_artifacts.latest_assistant_wav_path,
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            with (
                patch("scripts.binotel_baresip_live_call.prepare_media_bridge_session", return_value=media_artifacts),
                patch("scripts.binotel_baresip_live_call.run_supervisor", return_value=supervisor_artifacts),
                patch("scripts.binotel_baresip_live_call.run_worker_loop", return_value=[]),
                patch(
                    "scripts.binotel_baresip_live_call.flush_pending_first_turn_on_shutdown",
                    return_value=flushed_artifact,
                ) as flush_mock,
                patch("scripts.binotel_baresip_live_call.sniff_rtp_to_wav_segments") as sniffer_mock,
                patch("scripts.binotel_baresip_live_call.time.time", return_value=444.0),
            ):
                sniffer_mock.return_value.saved_files = []
                result = run_live_call(
                    base_url="http://127.0.0.1:8016",
                    session_root=Path(tmp_dir) / "sessions",
                    dial_target="+38 (066) 231-54-13",
                    order_id="order-001",
                    general_call_id="gc-live-002",
                    external_number=None,
                    session_id=None,
                    customer_name=None,
                    campaign_id=None,
                    audio_player="aubridge,binotel-loop",
                    ctrl_tcp_listen="127.0.0.1:4444",
                    ctrl_host="127.0.0.1",
                    ctrl_port=4444,
                    startup_timeout=5.0,
                    run_seconds=20.0,
                    poll_interval=1.0,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    worker_poll_interval=2.0,
                    worker_max_iterations=5,
                    password="secret",
                    enable_sndfile=False,
                )

        flush_mock.assert_called_once()
        self.assertEqual(result.worker_results, [flushed_artifact])


if __name__ == "__main__":
    unittest.main()
