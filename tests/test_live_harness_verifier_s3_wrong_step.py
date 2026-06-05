import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class LiveHarnessVerifierS3WrongStepTests(unittest.TestCase):
    def test_s3_bounded_fallback_wrong_step_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s3-wrong-step"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {"turns": {"1": {"segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}}},
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 2,
                        "suggested_action": "ask_delivery_correction",
                        "transcript": "Нннула пошта.",
                        "assistant_reply": "Правильно почула: Нова пошта чи Укрпошта?",
                        "audio_dump": "rtp-0002-decode.wav",
                    }
                ],
            )

            sip_payload = {
                "order_id": "order-s3-wrong-step-test",
                "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                "conversation_state": {
                    "stage": "upsell",
                    "bounded_llm_fallback_last_used_transcript_len": 100,
                    "bounded_llm_fallback_last_bucket": "upsell",
                },
            }
            records = [
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "turn-1"},
                    "response": {
                        "suggested_action": "explain_upsell",
                        "state": {
                            "stage": "upsell",
                            "bounded_llm_fallback_last_used_transcript_len": 100,
                            "bounded_llm_fallback_last_bucket": "upsell",
                        },
                    },
                }
            ]

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=records,
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["s3_fallback_target_step"], "fail_s3_bounded_fallback_wrong_step")
            self.assertEqual(report["checks"]["scenario_s3"], "fail_s3_bounded_fallback_wrong_step")
            self.assertEqual(report["verdict"], "fail_s3_bounded_fallback_wrong_step")
            self.assertIn("fail_s3_bounded_fallback_wrong_step", report["failures"])


if __name__ == "__main__":
    unittest.main()

