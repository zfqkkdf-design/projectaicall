import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.runtime_hygiene_guard import (
    build_control_conversation_payload,
    parse_env_file,
    verify_bridge_session_artifacts,
    verify_session_artifacts,
)


class RuntimeHygieneGuardTests(unittest.TestCase):
    def test_build_control_conversation_payload_contains_stable_product_context(self):
        payload = build_control_conversation_payload("control-order-001")

        self.assertEqual(payload["order_id"], "control-order-001")
        self.assertEqual(payload["language"], "uk")
        self.assertEqual(payload["customer"]["name"], "Ірина")
        self.assertEqual(payload["product"]["name"], "Фен AirStyle Basic")
        self.assertEqual(payload["product"]["improved_model_name"], "AirStyle Pro")

    def test_parse_env_file_reads_provider_model_and_key(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            env_path = Path(tmp_dir) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "LLM_PROVIDER=anthropic",
                        "ANTHROPIC_MODEL=claude-sonnet-4-5",
                        "ANTHROPIC_API_KEY='secret-value'",
                    ]
                ),
                encoding="utf-8",
            )

            values = parse_env_file(env_path)

            self.assertEqual(values["LLM_PROVIDER"], "anthropic")
            self.assertEqual(values["ANTHROPIC_MODEL"], "claude-sonnet-4-5")
            self.assertEqual(values["ANTHROPIC_API_KEY"], "secret-value")

    def test_verify_session_artifacts_requires_runtime_audio_files_and_fields(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-001"
            (session_dir / "transport-supervisor").mkdir(parents=True, exist_ok=True)
            (session_dir / "transport-supervisor" / "transport-state.json").write_text("{}", encoding="utf-8")
            (session_dir / "worker-turns.jsonl").write_text('{"ok": true}\n', encoding="utf-8")
            (session_dir / "runtime-audio-delivery.jsonl").write_text('{"event_type": "call_closed"}\n', encoding="utf-8")
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "audio_seen_at": 0.1,
                        "first_partial_at": 0.4,
                        "final_transcript_at": 0.6,
                        "committed_at": 0.7,
                        "segment_policy_accepted_at": 0.8,
                        "session_reply_done_at": 0.9,
                        "assistant_reply_ready_at": 1.0,
                        "tts_ready_at": 1.4,
                        "wav_ready_at": 1.6,
                        "spool_updated_at": 2.0,
                        "ausrc_switch_requested_at": 3.0,
                        "ausrc_switch_confirmed_at": 4.0,
                        "assistant_audible_start_est_at": 4.0,
                        "call_closed_at": 5.0,
                    }
                ),
                encoding="utf-8",
            )

            result = verify_session_artifacts(session_dir)

            self.assertTrue(result["ok"])
            self.assertEqual(result["missing_timing_fields"], [])
            self.assertEqual(result["null_timing_fields"], [])
            self.assertAlmostEqual(result["latency_split"]["end_to_end_seconds"], 3.9)

    def test_verify_session_artifacts_fails_when_call_closed_but_no_policy_accepted_turn(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-accept-missing-001"
            (session_dir / "transport-supervisor").mkdir(parents=True, exist_ok=True)
            (session_dir / "transport-supervisor" / "transport-state.json").write_text("{}", encoding="utf-8")
            (session_dir / "worker-turns.jsonl").write_text('{"ok": true}\n', encoding="utf-8")
            (session_dir / "runtime-audio-delivery.jsonl").write_text('{"event_type": "call_closed"}\n', encoding="utf-8")
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "audio_seen_at": 0.1,
                        "first_partial_at": 0.4,
                        "final_transcript_at": 0.6,
                        "committed_at": 0.7,
                        "session_reply_done_at": 0.9,
                        "assistant_reply_ready_at": 1.0,
                        "tts_ready_at": 1.4,
                        "wav_ready_at": 1.6,
                        "spool_updated_at": 2.0,
                        "ausrc_switch_requested_at": 3.0,
                        "ausrc_switch_confirmed_at": 4.0,
                        "assistant_audible_start_est_at": 4.0,
                        "call_closed_at": 5.0,
                    }
                ),
                encoding="utf-8",
            )

            result = verify_session_artifacts(session_dir)

            self.assertFalse(result["ok"])
            self.assertIn("segment_policy_accepted_at", result["missing_timing_fields"])

    def test_verify_session_artifacts_reports_missing_and_null_fields(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-002"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "audio_seen_at": 0.1,
                        "first_partial_at": 0.3,
                        "final_transcript_at": 0.5,
                        "committed_at": 0.6,
                        "segment_policy_accepted_at": 0.8,
                        "assistant_reply_ready_at": 1.0,
                        "spool_updated_at": None,
                    }
                ),
                encoding="utf-8",
            )

            result = verify_session_artifacts(session_dir)

            self.assertFalse(result["ok"])
            self.assertIn("ausrc_switch_requested_at", result["missing_timing_fields"])
            self.assertIn("spool_updated_at", result["null_timing_fields"])

    def test_verify_session_artifacts_fails_when_required_field_is_null_even_if_present(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-live-003"
            (session_dir / "transport-supervisor").mkdir(parents=True, exist_ok=True)
            (session_dir / "transport-supervisor" / "transport-state.json").write_text("{}", encoding="utf-8")
            (session_dir / "worker-turns.jsonl").write_text('{"ok": true}\n', encoding="utf-8")
            (session_dir / "runtime-audio-delivery.jsonl").write_text('{"event_type": "call_closed"}\n', encoding="utf-8")
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "audio_seen_at": 0.1,
                        "first_partial_at": 0.4,
                        "final_transcript_at": 0.6,
                        "committed_at": 0.7,
                        "segment_policy_accepted_at": 0.8,
                        "session_reply_done_at": 0.9,
                        "assistant_reply_ready_at": 1.0,
                        "tts_ready_at": 1.4,
                        "wav_ready_at": 1.6,
                        "spool_updated_at": None,
                        "ausrc_switch_requested_at": 3.0,
                        "ausrc_switch_confirmed_at": 4.0,
                        "assistant_audible_start_est_at": 4.0,
                        "call_closed_at": 5.0,
                    }
                ),
                encoding="utf-8",
            )

            result = verify_session_artifacts(session_dir)

            self.assertFalse(result["ok"])
            self.assertEqual(result["missing_timing_fields"], [])
            self.assertEqual(result["null_timing_fields"], ["spool_updated_at"])

    def test_verify_bridge_session_artifacts_checks_session_and_conversation_files(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base_dir = Path(tmp_dir)
            session_dir = base_dir / "sessions"
            conversation_dir = base_dir / "conversations"
            session_dir.mkdir(parents=True, exist_ok=True)
            conversation_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "sip-control-001.json").write_text('{"stage": "upsell"}', encoding="utf-8")
            (conversation_dir / "order-control-001.jsonl").write_text('{"event": "conversation_reply"}\n', encoding="utf-8")

            with patch(
                "app.config.Settings",
                return_value=SimpleNamespace(
                    binotel_sip_bridge_session_dir=str(session_dir),
                    conversation_log_dir=str(conversation_dir),
                ),
            ):
                result = verify_bridge_session_artifacts("sip-control-001", "order-control-001")

            self.assertTrue(result["ok"])
            self.assertTrue(result["bridge_session_exists"])
            self.assertTrue(result["conversation_log_exists"])


if __name__ == "__main__":
    unittest.main()
