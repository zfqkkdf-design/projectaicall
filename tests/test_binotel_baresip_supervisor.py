import json
import tempfile
import unittest
import wave
from pathlib import Path

from scripts.binotel_baresip_supervisor import (
    ACCEPTED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
    ACTIVE_ASSISTANT_PLAYBACK_COMPLETION_GRACE_SECONDS,
    DEFAULT_DEADLINE_CONFIG,
    PENDING_ASSISTANT_TURN_ACTIVATION_GRACE_SECONDS,
    POST_QUESTION_RESPONSE_GRACE_SECONDS,
    POST_QUESTION_CUSTOMER_REPLY_WINDOW_SECONDS,
    POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS,
    SEEN_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
    TRANSCRIBED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
    _load_pending_runtime_playback_turn,
    _resolve_activated_playback_turn_index,
    _should_send_playback_activation,
    build_supervisor_launch_command,
    coalesce_pending_post_question_safe_wait,
    maybe_extend_deadline_for_active_assistant_playback,
    maybe_backfill_post_question_windows,
    maybe_extend_deadline_for_pending_turn_processing,
    maybe_extend_post_question_response_deadline,
    maybe_plan_post_question_safe_wait_switch,
    record_ctrl_message_timing,
    record_followup_command_confirmed,
    record_followup_command_requested,
    _record_pending_turn_superseded,
    _build_ausrc_params_for_turn,
)
from scripts.binotel_runtime_audio_timing import ensure_runtime_audio_timing_artifacts, has_runtime_audio_timing_value, record_runtime_audio_timing


class BinotelBaresipSupervisorTimingTests(unittest.TestCase):
    @staticmethod
    def _write_test_wav(path: Path, *, duration_seconds: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        sample_rate = 8000
        frame_count = int(sample_rate * duration_seconds)
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(sample_rate)
            handle.writeframes(b"\x00\x00" * frame_count)

    def test_ensure_runtime_audio_timing_artifacts_creates_files_with_all_fields(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-000"
            session_dir.mkdir(parents=True, exist_ok=True)

            events_path, summary_path = ensure_runtime_audio_timing_artifacts(session_dir)

            self.assertTrue(events_path.exists())
            self.assertTrue(summary_path.exists())
            self.assertEqual(events_path.read_text(encoding="utf-8"), "")
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertIn("audio_seen_at", summary)
            self.assertIn("first_partial_at", summary)
            self.assertIn("committed_at", summary)
            self.assertIn("final_transcript_at", summary)
            self.assertIn("segment_policy_accepted_at", summary)
            self.assertIn("session_reply_done_at", summary)
            self.assertIn("assistant_reply_ready_at", summary)
            self.assertIn("tts_ready_at", summary)
            self.assertIn("wav_ready_at", summary)
            self.assertIn("spool_updated_at", summary)
            self.assertIn("ausrc_switch_requested_at", summary)
            self.assertIn("ausrc_switch_confirmed_at", summary)
            self.assertIn("assistant_audible_start_est_at", summary)
            self.assertIn("call_closed_at", summary)
            self.assertIn("generated_reply_not_audible_at", summary)
            self.assertIn("pending_playback_starvation_at", summary)
            self.assertIn("playback_turn_order_mismatch_at", summary)
            self.assertIn("pending_turn_superseded_at", summary)
            self.assertIn("latency_split", summary)
            self.assertIsNone(summary["call_closed_at"])

    def test_computes_latency_split_in_runtime_summary(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-latency"
            session_dir.mkdir(parents=True, exist_ok=True)

            record_runtime_audio_timing(session_dir, event_type="audio_seen", ts=10.0, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="first_partial", ts=10.4, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="final_transcript", ts=10.8, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="committed", ts=11.0, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="session_reply_done", ts=11.6, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="tts_ready", ts=12.2, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="wav_ready", ts=12.7, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=12.9, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="ausrc_switch_confirmed", ts=13.5, turn_index=1)

            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            split = summary["latency_split"]

            self.assertEqual(split["audio_seen_at"], 10.0)
            self.assertEqual(split["first_partial_at"], 10.4)
            self.assertEqual(split["final_transcript_at"], 10.8)
            self.assertEqual(split["committed_at"], 11.0)
            self.assertEqual(split["session_reply_done_at"], 11.6)
            self.assertEqual(split["tts_ready_at"], 12.2)
            self.assertEqual(split["wav_ready_at"], 12.7)
            self.assertEqual(split["spool_updated_at"], 12.9)
            self.assertEqual(split["ausrc_switch_confirmed_at"], 13.5)
            self.assertAlmostEqual(split["audio_seen_at__to__first_partial_at"], 0.4)
            self.assertAlmostEqual(split["first_partial_at__to__final_transcript_at"], 0.4)
            self.assertAlmostEqual(split["final_transcript_at__to__committed_at"], 0.2)
            self.assertAlmostEqual(split["committed_at__to__session_reply_done_at"], 0.6)
            self.assertAlmostEqual(split["session_reply_done_at__to__tts_ready_at"], 0.6)
            self.assertAlmostEqual(split["tts_ready_at__to__wav_ready_at"], 0.5)
            self.assertAlmostEqual(split["wav_ready_at__to__spool_updated_at"], 0.2)
            self.assertAlmostEqual(split["spool_updated_at__to__ausrc_switch_confirmed_at"], 0.6)
            self.assertAlmostEqual(split["end_to_end_seconds"], 3.5)
            self.assertAlmostEqual(
                summary["turns"]["1"]["latency_split"]["spool_updated_at__to__ausrc_switch_confirmed_at"],
                0.6,
            )

    def test_supervisor_launch_command_does_not_use_internal_timeout(self):
        command = build_supervisor_launch_command(Path("/tmp/profile"))

        self.assertIn("-f", command)
        self.assertIn("/tmp/profile", command)
        self.assertNotIn("-t", command)

    def test_records_ausrc_switch_timestamps_and_call_closed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-001"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            record_followup_command_requested(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-001-tx.wav",
                ts=100.0,
            )
            record_followup_command_confirmed(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-001-tx.wav",
                response_raw={"ok": True},
                ts=101.0,
            )
            record_ctrl_message_timing(
                session_dir,
                message_raw={"event": True, "type": "CALL_CLOSED", "id": "call-001"},
                ts=150.0,
            )

            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["ausrc_switch_requested_at"], 100.0)
            self.assertEqual(summary["ausrc_switch_confirmed_at"], 101.0)
            self.assertEqual(summary["assistant_audible_start_est_at"], 101.0)
            self.assertEqual(summary["call_closed_at"], 150.0)
            self.assertEqual(summary["turns"]["1"]["ausrc_switch_requested_at"], 100.0)
            self.assertEqual(summary["turns"]["1"]["ausrc_switch_confirmed_at"], 101.0)
            self.assertEqual(summary["turns"]["1"]["assistant_audible_start_est_at"], 101.0)
            self.assertEqual(summary["turns"]["1"]["source"], "ctrl_event")

            events = (session_dir / "runtime-audio-delivery.jsonl").read_text(encoding="utf-8")
            self.assertIn('"event_type": "ausrc_switch_requested"', events)
            self.assertIn('"event_type": "ausrc_switch_confirmed"', events)
            self.assertIn('"event_type": "call_closed"', events)

    def test_call_closed_records_generated_reply_not_audible_when_spool_updated_missing_audibility(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-not-audible"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            record_runtime_audio_timing(session_dir, event_type="session_reply_done", ts=10.0, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="tts_ready", ts=10.2, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="wav_ready", ts=10.4, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=10.6, turn_index=1)
            record_ctrl_message_timing(
                session_dir,
                message_raw={"event": True, "type": "CALL_CLOSED", "id": "call-002"},
                ts=20.0,
            )
            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["call_closed_at"], 20.0)
            self.assertEqual(summary["turns"]["1"]["generated_reply_not_audible_at"], 20.0)
            self.assertEqual(summary["turns"]["1"]["not_audible_reason"], "spool_updated_without_audibility")
            self.assertAlmostEqual(summary["turns"]["1"]["not_audible_seconds_after_spool_updated"], 9.4)

    def test_call_closed_records_generated_reply_not_audible_for_multiple_turns(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-not-audible-multi"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 2}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=10.0, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=11.0, turn_index=2)
            record_ctrl_message_timing(
                session_dir,
                message_raw={"event": True, "type": "CALL_CLOSED", "id": "call-003"},
                ts=20.0,
            )
            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["turns"]["1"]["generated_reply_not_audible_at"], 20.0)
            self.assertEqual(summary["turns"]["2"]["generated_reply_not_audible_at"], 20.0)

    def test_records_pending_turn_superseded_event(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-pending-superseded"
            session_dir.mkdir(parents=True, exist_ok=True)
            _record_pending_turn_superseded(
                session_dir,
                ts=12.0,
                planned_turn_index=1,
                resolved_turn_index=2,
                pending_runtime_turn_index=1,
                playback_spool_mtime=123.0,
            )
            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["turns"]["1"]["pending_turn_superseded_at"], 12.0)
            self.assertEqual(summary["turns"]["1"]["superseded_by_turn_index"], 2)

    def test_loads_earliest_pending_turn_when_multiple_ready(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-pending-order"
            session_dir.mkdir(parents=True, exist_ok=True)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=10.0, turn_index=2)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=11.0, turn_index=1)
            pending = _load_pending_runtime_playback_turn(session_dir)
            self.assertIsInstance(pending, dict)
            self.assertEqual(int(pending["turn_index"]), 1)

    def test_loads_next_pending_turn_after_activation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-pending-after-activate"
            session_dir.mkdir(parents=True, exist_ok=True)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=10.0, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="ausrc_switch_confirmed", ts=10.5, turn_index=1)
            record_runtime_audio_timing(session_dir, event_type="spool_updated", ts=12.0, turn_index=2)
            pending = _load_pending_runtime_playback_turn(session_dir)
            self.assertIsInstance(pending, dict)
            self.assertEqual(int(pending["turn_index"]), 2)

    def test_builds_ausrc_params_from_runtime_turn_wav_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-ausrc-params"
            session_dir.mkdir(parents=True, exist_ok=True)
            record_runtime_audio_timing(
                session_dir,
                event_type="spool_updated",
                ts=10.0,
                turn_index=1,
                assistant_wav_path="/tmp/assistant-turn-01.wav",
            )
            params = _build_ausrc_params_for_turn(session_dir, turn_index=1, default_params="aufile,/tmp/latest-assistant.wav")
            self.assertEqual(params, "aufile,/tmp/assistant-turn-01.wav")

    def test_followup_turn_index_overrides_worker_state(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-turn-override"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 7}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            record_followup_command_requested(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-turn-override-tx.wav",
                ts=10.0,
                turn_index=2,
            )
            record_followup_command_confirmed(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-turn-override-tx.wav",
                response_raw={"ok": True},
                ts=10.2,
                turn_index=2,
            )

            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["turns"]["2"]["ausrc_switch_requested_at"], 10.0)
            self.assertEqual(summary["turns"]["2"]["ausrc_switch_confirmed_at"], 10.2)
            self.assertEqual(summary["turns"]["2"]["assistant_audible_start_est_at"], 10.2)
            self.assertNotIn("ausrc_switch_confirmed_at", summary["turns"].get("7", {}))

    def test_ignores_non_ausrc_or_unsuccessful_followup(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-002"
            session_dir.mkdir(parents=True, exist_ok=True)

            record_followup_command_requested(
                session_dir,
                followup_command="dial",
                followup_params="0662315413",
                ts=100.0,
            )
            record_followup_command_confirmed(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-002-tx.wav",
                response_raw={"ok": False},
                ts=101.0,
            )

            self.assertFalse((session_dir / "runtime-audio-delivery.json").exists())

    def test_processing_ack_activation_does_not_override_runtime_turn_timing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-ack-override"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 6}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            record_followup_command_requested(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-ack-override-tx.wav",
                ts=90.0,
            )
            record_followup_command_confirmed(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-ack-override-tx.wav",
                response_raw={"ok": True},
                ts=90.1,
            )

            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 6, "last_processing_ack_published_at": 100.0}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            record_followup_command_requested(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-ack-override-tx.wav",
                ts=100.1,
            )
            record_followup_command_confirmed(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-ack-override-tx.wav",
                response_raw={"ok": True},
                ts=100.2,
            )

            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["turns"]["6"]["ausrc_switch_confirmed_at"], 90.1)
            self.assertEqual(summary["turns"]["6"]["assistant_audible_start_est_at"], 90.1)

    def test_process_teardown_fallback_does_not_override_existing_call_closed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-003"
            session_dir.mkdir(parents=True, exist_ok=True)

            ensure_runtime_audio_timing_artifacts(session_dir)
            record_runtime_audio_timing(session_dir, event_type="call_closed", ts=150.0, source="ctrl_event")
            self.assertTrue(has_runtime_audio_timing_value(session_dir, "call_closed_at"))

            if not has_runtime_audio_timing_value(session_dir, "call_closed_at"):
                record_runtime_audio_timing(session_dir, event_type="call_closed", ts=200.0, source="process_teardown")

            summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["call_closed_at"], 150.0)

    def test_extends_deadline_for_post_question_reply_after_switch(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-004"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-01.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.5)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 1,
                        "assistant_reply": "Куди вам зручно відправити доставку?",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_post_question_response_deadline(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=100.0,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
            )

            self.assertIsNotNone(payload)
            self.assertEqual(payload["turn_index"], 1)
            self.assertEqual(
                new_deadline,
                95.0 + 2.5 + POST_QUESTION_RESPONSE_GRACE_SECONDS,
            )

    def test_does_not_extend_deadline_for_non_question_reply(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-005"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-01.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.0)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 1,
                        "assistant_reply": "Дякую, замовлення підтверджено.",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_post_question_response_deadline(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=100.0,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
            )

            self.assertIsNone(payload)
            self.assertEqual(new_deadline, 100.0)

    def test_plans_safe_wait_switch_for_question_reply(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-006"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-01.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.5)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 1,
                        "assistant_reply": "Куди вам зручно відправити доставку?",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "hold_audio_source_path": "/tmp/binotel-sip-live-006-hold.wav",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            payload = maybe_plan_post_question_safe_wait_switch(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["turn_index"], 1)
            self.assertEqual(payload["hold_audio_source_path"], "/tmp/binotel-sip-live-006-hold.wav")
            self.assertEqual(
                payload["safe_wait_switch_at"],
                95.0 + 2.5 + POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS,
            )
            self.assertEqual(
                payload["customer_reply_window_deadline"],
                95.0 + 2.5 + POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS + POST_QUESTION_CUSTOMER_REPLY_WINDOW_SECONDS,
            )

    def test_does_not_plan_safe_wait_switch_for_non_question_reply(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-007"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-01.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.0)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 1,
                        "assistant_reply": "Дякую, замовлення підтверджено.",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "hold_audio_source_path": "/tmp/binotel-sip-live-007-hold.wav",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            payload = maybe_plan_post_question_safe_wait_switch(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
            )

            self.assertIsNone(payload)

    def test_plans_safe_wait_switch_for_reply_prompt_without_question_mark(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-007c"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-02.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.0)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 2,
                        "assistant_reply": "Добре, Нова пошта зафіксувала. Підкажіть, будь ласка, місто й відділення або номер поштомата.",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "hold_audio_source_path": "/tmp/binotel-sip-live-007c-hold.wav",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            payload = maybe_plan_post_question_safe_wait_switch(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["turn_index"], 2)

    def test_backfills_post_question_windows_after_activation_race(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-007b"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-02.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.5)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 2,
                        "assistant_reply": "Підкажіть, будь ласка, повну адресу або місто й відділення?",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "hold_audio_source_path": "/tmp/binotel-sip-live-007b-hold.wav",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-007b",
                        "turns": {
                            "2": {
                                "turn_index": 2,
                                "ausrc_switch_confirmed_at": 95.0,
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, grace_payload, safe_wait_payload = maybe_backfill_post_question_windows(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=90.0,
                post_question_grace_turn_indexes=set(),
                post_question_safe_wait_turn_indexes=set(),
            )

            self.assertIsNotNone(grace_payload)
            self.assertIsNotNone(safe_wait_payload)
            assert grace_payload is not None
            assert safe_wait_payload is not None
            self.assertEqual(grace_payload["turn_index"], 2)
            self.assertEqual(safe_wait_payload["turn_index"], 2)
            self.assertEqual(
                new_deadline,
                95.0 + 2.5 + POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS + POST_QUESTION_CUSTOMER_REPLY_WINDOW_SECONDS,
            )

    def test_backfill_post_question_windows_uses_followup_turn_index_instead_of_worker_state(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-step2-proof"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-01.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=2.5)
            (session_dir / "worker-turns.jsonl").write_text(
                json.dumps(
                    {
                        "turn_index": 1,
                        "assistant_reply": "Нова пошта чи Укрпошта?",
                        "assistant_wav": str(assistant_wav_path),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps({"hold_audio_source_path": "/tmp/binotel-sip-live-step2-proof-hold.wav"}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"turn_index": 99}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            record_followup_command_confirmed(
                session_dir,
                followup_command="ausrc",
                followup_params="aufile,/tmp/binotel-sip-live-step2-proof-tx.wav",
                response_raw={"ok": True},
                ts=95.0,
                turn_index=1,
            )

            new_deadline, grace_payload, safe_wait_payload = maybe_backfill_post_question_windows(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=90.0,
                post_question_grace_turn_indexes=set(),
                post_question_safe_wait_turn_indexes=set(),
            )

            self.assertIsNotNone(grace_payload)
            self.assertIsNotNone(safe_wait_payload)
            assert grace_payload is not None
            assert safe_wait_payload is not None
            self.assertEqual(grace_payload["turn_index"], 1)
            self.assertEqual(safe_wait_payload["turn_index"], 1)
            self.assertEqual(
                new_deadline,
                95.0 + 2.5 + POST_QUESTION_SAFE_WAIT_SWITCH_BUFFER_SECONDS + POST_QUESTION_CUSTOMER_REPLY_WINDOW_SECONDS,
            )

    def test_targets_exact_turn_for_post_question_planning_when_latest_entry_is_newer(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-007c"
            session_dir.mkdir(parents=True, exist_ok=True)
            turn1_wav_path = session_dir / "media" / "assistant-turn-01.wav"
            turn2_wav_path = session_dir / "media" / "assistant-turn-02.wav"
            self._write_test_wav(turn1_wav_path, duration_seconds=2.5)
            self._write_test_wav(turn2_wav_path, duration_seconds=1.0)
            (session_dir / "worker-turns.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "turn_index": 1,
                                "assistant_reply": "Підкажіть, будь ласка, місто й відділення?",
                                "assistant_wav": str(turn1_wav_path),
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "turn_index": 2,
                                "assistant_reply": "Дякую, замовлення підтверджено.",
                                "assistant_wav": str(turn2_wav_path),
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "hold_audio_source_path": "/tmp/binotel-sip-live-007c-hold.wav",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, grace_payload = maybe_extend_post_question_response_deadline(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=90.0,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
                turn_index=1,
            )
            safe_wait_payload = maybe_plan_post_question_safe_wait_switch(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                switch_confirmed_ts=95.0,
                applied_turn_indexes=set(),
                turn_index=1,
            )

            self.assertIsNotNone(grace_payload)
            self.assertIsNotNone(safe_wait_payload)
            assert grace_payload is not None
            assert safe_wait_payload is not None
            self.assertEqual(grace_payload["turn_index"], 1)
            self.assertEqual(safe_wait_payload["turn_index"], 1)
            self.assertEqual(
                new_deadline,
                95.0 + 2.5 + POST_QUESTION_RESPONSE_GRACE_SECONDS,
            )

    def test_resolves_activated_turn_index_from_latest_assistant_symlink(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-007d"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            media_dir = session_dir / "media"
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            turn1_wav_path = media_dir / "assistant-turn-01.wav"
            turn2_wav_path = media_dir / "assistant-turn-02.wav"
            self._write_test_wav(turn1_wav_path, duration_seconds=2.5)
            self._write_test_wav(turn2_wav_path, duration_seconds=1.0)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.symlink_to(turn1_wav_path)
            (session_dir / "worker-turns.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "turn_index": 1,
                                "assistant_reply": "Підкажіть, будь ласка, місто й відділення?",
                                "assistant_wav": str(turn1_wav_path),
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "turn_index": 2,
                                "assistant_reply": "Дякую, замовлення підтверджено.",
                                "assistant_wav": str(turn2_wav_path),
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            turn_index = _resolve_activated_playback_turn_index(
                session_dir,
                pending_runtime_turn_index=0,
                wait_timeout_seconds=0.0,
            )

            self.assertEqual(turn_index, 1)

    def test_resolves_activated_turn_index_from_playback_spool_mtime(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-007e"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            media_dir = session_dir / "media"
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            turn1_wav_path = media_dir / "assistant-turn-01.wav"
            turn2_wav_path = media_dir / "assistant-turn-02.wav"
            self._write_test_wav(turn1_wav_path, duration_seconds=2.5)
            self._write_test_wav(turn2_wav_path, duration_seconds=1.0)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(turn1_wav_path.read_bytes())
            import os

            turn1_mtime = turn1_wav_path.stat().st_mtime
            turn2_mtime = turn1_mtime + 1.0
            os.utime(turn2_wav_path, (turn2_mtime, turn2_mtime))
            spool_mtime = turn1_mtime + 0.1
            os.utime(latest_assistant_wav, (spool_mtime, spool_mtime))
            (session_dir / "worker-turns.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "turn_index": 1,
                                "assistant_reply": "Підкажіть, будь ласка, місто й відділення?",
                                "assistant_wav": str(turn1_wav_path),
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "turn_index": 2,
                                "assistant_reply": "Дякую, замовлення підтверджено.",
                                "assistant_wav": str(turn2_wav_path),
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            turn_index = _resolve_activated_playback_turn_index(
                session_dir,
                pending_runtime_turn_index=0,
                playback_spool_mtime=spool_mtime,
                wait_timeout_seconds=0.0,
            )

            self.assertEqual(turn_index, 1)

    def test_keeps_pending_safe_wait_when_retrigger_has_no_new_plan(self):
        current_payload = {
            "turn_index": 1,
            "hold_audio_source_path": "/tmp/binotel-sip-live-007d-hold.wav",
            "safe_wait_switch_at": 100.0,
            "customer_reply_window_deadline": 110.0,
        }

        merged_payload = coalesce_pending_post_question_safe_wait(current_payload, None)

        self.assertEqual(merged_payload, current_payload)

    def test_extends_deadline_for_accepted_customer_turn_processing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-008"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "segment-journal.jsonl").write_text(
                json.dumps(
                    {
                        "ts": 120.0,
                        "status": "accepted",
                        "audio_dump": "rtp-0004-decode.wav",
                        "transcript": "Укрпошта.",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-008",
                        "turns": {
                            "1": {
                                "turn_index": 1,
                                "ausrc_switch_confirmed_at": 100.0,
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_deadline_for_pending_turn_processing(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=121.0,
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["reason"], "accepted_customer_turn_processing")
            self.assertEqual(
                new_deadline,
                120.0 + ACCEPTED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
            )

    def test_extends_deadline_for_pending_assistant_turn_activation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-009"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-009",
                        "turns": {
                            "1": {
                                "turn_index": 1,
                                "ausrc_switch_confirmed_at": 100.0,
                            },
                            "2": {
                                "turn_index": 2,
                                "assistant_reply_ready_at": 130.0,
                                "spool_updated_at": 131.0,
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_deadline_for_pending_turn_processing(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=132.0,
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["reason"], "pending_assistant_turn_activation")
            self.assertEqual(
                new_deadline,
                131.0 + PENDING_ASSISTANT_TURN_ACTIVATION_GRACE_SECONDS,
            )

    def test_extends_deadline_for_active_assistant_playback_completion(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-009a"
            session_dir.mkdir(parents=True, exist_ok=True)
            assistant_wav_path = session_dir / "media" / "assistant-turn-02.wav"
            self._write_test_wav(assistant_wav_path, duration_seconds=8.0)
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-009a",
                        "turns": {
                            "2": {
                                "turn_index": 2,
                                "assistant_wav_path": str(assistant_wav_path),
                                "ausrc_switch_confirmed_at": 200.0,
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_deadline_for_active_assistant_playback(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=205.0,
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["reason"], "active_assistant_playback_completion")
            self.assertEqual(payload["turn_index"], 2)
            self.assertEqual(
                new_deadline,
                200.0 + 8.0 + ACTIVE_ASSISTANT_PLAYBACK_COMPLETION_GRACE_SECONDS,
            )

    def test_should_skip_duplicate_playback_activation_for_same_turn(self):
        self.assertFalse(
            _should_send_playback_activation(
                playback_activation_triggered=True,
                planned_turn_index=3,
                activated_turn_indexes={3},
            )
        )

    def test_should_allow_playback_activation_when_turn_is_not_resolved(self):
        self.assertTrue(
            _should_send_playback_activation(
                playback_activation_triggered=True,
                planned_turn_index=None,
                activated_turn_indexes={3},
            )
        )

    def test_loads_pending_runtime_playback_turn_after_spool_update(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-009b"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-009b",
                        "turns": {
                            "1": {
                                "turn_index": 1,
                                "ausrc_switch_confirmed_at": 100.0,
                            },
                            "2": {
                                "turn_index": 2,
                                "assistant_reply_ready_at": 130.0,
                                "spool_updated_at": 131.0,
                                "assistant_wav_path": "/tmp/assistant-turn-02.wav",
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            payload = _load_pending_runtime_playback_turn(session_dir)

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["turn_index"], 2)
            self.assertEqual(payload["spool_updated_at"], 131.0)

    def test_loads_oldest_pending_runtime_playback_turn_when_multiple_updates_present(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-009c"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-009c",
                        "turns": {
                            "1": {
                                "turn_index": 1,
                                "ausrc_switch_confirmed_at": 100.0,
                            },
                            "2": {
                                "turn_index": 2,
                                "assistant_reply_ready_at": 130.0,
                                "spool_updated_at": 131.0,
                                "assistant_wav_path": "/tmp/assistant-turn-02.wav",
                            },
                            "3": {
                                "turn_index": 3,
                                "assistant_reply_ready_at": 132.0,
                                "spool_updated_at": 133.0,
                                "assistant_wav_path": "/tmp/assistant-turn-03.wav",
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            payload = _load_pending_runtime_playback_turn(session_dir)

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["turn_index"], 2)

    def test_extends_deadline_for_transcribed_customer_turn_processing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-010"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "segment-journal.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "ts": 140.0,
                                "status": "accepted",
                                "audio_dump": "rtp-0004-decode.wav",
                                "transcript": "Нова пошта.",
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "ts": 150.0,
                                "status": "transcribed",
                                "audio_dump": "rtp-0005-decode.wav",
                                "transcript": "Львів, відділення 12.",
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-010",
                        "turns": {
                            "3": {
                                "turn_index": 3,
                                "ausrc_switch_confirmed_at": 145.0,
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_deadline_for_pending_turn_processing(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=151.0,
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["reason"], "transcribed_customer_turn_processing")
            self.assertEqual(payload["audio_dump"], "rtp-0005-decode.wav")
            self.assertEqual(
                new_deadline,
                150.0 + TRANSCRIBED_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
            )

    def test_extends_deadline_for_seen_customer_turn_processing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-011"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "segment-journal.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "ts": 140.0,
                                "status": "accepted",
                                "audio_dump": "rtp-0004-decode.wav",
                                "transcript": "Нова пошта.",
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "ts": 152.0,
                                "status": "seen",
                                "audio_dump": "rtp-0005-decode.wav",
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "sip-live-011",
                        "turns": {
                            "3": {
                                "turn_index": 3,
                                "ausrc_switch_confirmed_at": 145.0,
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            new_deadline, payload = maybe_extend_deadline_for_pending_turn_processing(
                session_dir,
                deadline_config=DEFAULT_DEADLINE_CONFIG,
                current_deadline=153.0,
            )

            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["reason"], "seen_customer_turn_processing")
            self.assertEqual(payload["audio_dump"], "rtp-0005-decode.wav")
            self.assertEqual(
                new_deadline,
                152.0 + SEEN_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS,
            )

    def test_seen_customer_turn_processing_grace_covers_followup_publication_window(self):
        # Live follow-up playback can appear ~40s after the customer segment was
        # first seen, so the supervisor must not stop before publication.
        self.assertGreaterEqual(SEEN_CUSTOMER_TURN_PROCESSING_GRACE_SECONDS, 40.0)


if __name__ == "__main__":
    unittest.main()
