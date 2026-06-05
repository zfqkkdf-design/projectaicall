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


class LiveHarnessVerifierS3CorrectionLostTests(unittest.TestCase):
    def test_s3_correction_lost_after_wrong_fact_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s3-correction-lost"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {"turns": {"1": {"segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}}},
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 5,
                        "suggested_action": "ask_delivery_correction",
                        "transcript": "Нннула пошта.",
                        "assistant_reply": "Правильно почула: Нова пошта чи Укрпошта?",
                        "audio_dump": "rtp-0005-0006.wav",
                    },
                    {
                        "turn_index": 6,
                        "suggested_action": "ask_delivery",
                        "transcript": "Укрпошта.",
                        "assistant_reply": "Добре, підкажіть адресу.",
                        "audio_dump": "rtp-0006-0007.wav",
                    },
                ],
            )

            sip_payload = {
                "order_id": "order-s3-correction-lost-test",
                "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                "conversation_state": {"stage": "upsell", "delivery_method": "nova_poshta"},
            }

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=[],
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["correction_lost_after_wrong_fact"], "fail_s3_correction_lost_after_wrong_fact")
            self.assertEqual(report["checks"]["scenario_s3"], "fail_s3_correction_lost_after_wrong_fact")
            self.assertEqual(report["verdict"], "fail_s3_correction_lost_after_wrong_fact")
            self.assertIn("fail_s3_correction_lost_after_wrong_fact", report["failures"])


if __name__ == "__main__":
    unittest.main()

