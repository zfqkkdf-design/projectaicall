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


class LiveHarnessVerifierS3Tests(unittest.TestCase):
    def test_s3_surfaces_correction_fallback_once_recovery_and_explicit_accept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s3"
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
                    }
                ],
            )

            sip_payload = {
                "order_id": "order-s3-test",
                "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                "conversation_state": {
                    "stage": "closing",
                    "transcript": [
                        "user: Сроки доставки?",
                        "assistant: Зазвичай 1-2 дні, залежить від міста.",
                        "user: Так, давайте покращену версію",
                        "assistant: Добре.",
                    ],
                    "bounded_llm_fallback_last_used_transcript_len": 18,
                    "bounded_llm_fallback_last_bucket": "upsell",
                },
            }

            records = [
                {
                    "event": "conversation_reply",
                    "request": {"user_message": f"user-step-{idx}"},
                    "response": {"suggested_action": "ask_delivery", "state": {}},
                }
                for idx in range(1, 10)
            ]
            records.append(
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "угу"},
                    "response": {
                        "suggested_action": "explain_upsell_short",
                        "state": {
                            "bounded_llm_fallback_last_used_transcript_len": 18,
                            "bounded_llm_fallback_last_bucket": "upsell",
                        },
                    },
                }
            )
            records.append(
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "Так, давайте покращену версію"},
                    "response": {"suggested_action": "accept_upsell", "state": {"stage": "closing"}},
                }
            )

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=records,
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["scenario_s3"], "observed")
            self.assertEqual(report["checks"]["s3_correction_seen"], "ok")
            self.assertEqual(report["checks"]["s3_survived_after_correction"], "survived_after_correction")
            self.assertEqual(report["checks"]["s3_service_question_survived"], "ok")
            self.assertEqual(report["checks"]["s3_bounded_fallback_used_once"], "ok")
            self.assertEqual(report["checks"]["s3_post_fallback_recovery"], "ok")
            self.assertEqual(report["checks"]["s3_explicit_upsell_accept_seen"], "ok")
            self.assertEqual(report["checks"]["s3_explicit_accept_produced_accept_upsell"], "ok")

    def test_s3_service_question_about_delivery_deadline_breaking_flow_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s3-service-question-broke"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {"1": {"assistant_audible_start_est_at": 1.0}}})
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 4,
                        "suggested_action": "ask_delivery_correction",
                        "transcript": "Нннула пошта.",
                        "assistant_reply": "Правильно почула: Нова пошта чи Укрпошта?",
                        "audio_dump": "rtp-0004-decode.wav",
                    },
                    {
                        "turn_index": 5,
                        "suggested_action": "ask_delivery",
                        "transcript": "Сроки доставки?",
                        "assistant_reply": "Зазвичай 1-2 дні.",
                        "audio_dump": "rtp-0005-decode.wav",
                    },
                ],
            )

            sip_payload = {
                "order_id": "order-s3-service-question",
                "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                "conversation_state": {
                    "stage": "delivery",
                    "transcript": [
                        "assistant: Доставка?",
                        "user: Сроки доставки?",
                        "assistant: Зазвичай 1-2 дні.",
                    ],
                },
            }

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch("quality.live_harness_verifier._load_conversation_log", return_value=[]):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["scenario_s3"], "fail_s3_service_question_broke_stage")
            self.assertIn("fail_s3_service_question_broke_stage", report.get("failures", []))


if __name__ == "__main__":
    unittest.main()
