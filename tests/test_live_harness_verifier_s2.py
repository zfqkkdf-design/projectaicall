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


class LiveHarnessVerifierS2Tests(unittest.TestCase):
    def test_s2_checks_surface_address_service_fallback_and_upsell_accept_after_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s2"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "turns": {
                        "1": {
                            "segment_policy_accepted_at": 1.0,
                            "assistant_audible_start_est_at": 1.2,
                        }
                    }
                },
            )
            _write_jsonl(session_dir / "worker-turns.jsonl", [])

            sip_payload = {
                "order_id": "order-s2-test",
                "conversation_state": {
                    "stage": "closing",
                    "delivery_method": "ukrposhta",
                    "delivery_address": "Тернопіль, вулиця Шевченка 10, будинок 5, квартира 12",
                    "upsell_accepted": True,
                    "bounded_llm_fallback_last_used_transcript_len": 12,
                    "bounded_llm_fallback_last_bucket": "upsell",
                    "transcript": [
                        "user: Укрпошта",
                        "user: Тернопіль, вулиця Шевченка 10, будинок 5, квартира 12",
                        "user: Скільки днів доставка?",
                        "assistant: 1-2 дні.",
                        "user: Так, давайте покращену версію",
                        "assistant: Добре.",
                    ],
                },
            }

            records = [
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "Скільки днів доставка?"},
                    "response": {
                        "suggested_action": "explain_delivery_options",
                        "state": {},
                    },
                },
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "Так"},
                    "response": {
                        "suggested_action": "explain_upsell",
                        "state": {
                            "bounded_llm_fallback_last_used_transcript_len": 12,
                            "bounded_llm_fallback_last_bucket": "upsell",
                        },
                    },
                },
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "Так, давайте покращену версію"},
                    "response": {
                        "suggested_action": "accept_upsell",
                        "state": {"stage": "closing"},
                    },
                },
            ]

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=records,
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["scenario_s2"], "observed")
            self.assertEqual(report["checks"]["s2_ukrposhta_address_captured"], "ok")
            self.assertEqual(report["checks"]["s2_service_question_survived"], "ok")
            self.assertEqual(report["checks"]["s2_bounded_fallback_used_once"], "ok")
            self.assertEqual(report["checks"]["s2_upsell_accept_after_fallback"], "ok")

    def test_s2_blocked_by_order_confirm_carry_over_is_not_reported_as_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s2-carryover"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {"1": {"assistant_audible_start_est_at": 1.0}}})
            _write_jsonl(session_dir / "worker-turns.jsonl", [])

            sip_payload = {"order_id": "order-s2-carryover-test", "conversation_state": {"stage": "order_confirmation"}}
            records = [
                {
                    "event": "conversation_reply",
                    "request": {
                        "state": {
                            "stage": "delivery",
                            "order_confirmed": True,
                            "transcript": ["assistant: тест", "user: тест"],
                        },
                        "user_message": "угу",
                    },
                    "response": {"suggested_action": "ask_delivery", "state": {}},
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

            self.assertEqual(report["checks"]["order_confirm_carry_over"], "fail_order_confirm_carry_over")
            self.assertEqual(report["checks"]["scenario_s2"], "fail_order_confirm_carry_over")
            self.assertIn("fail_order_confirm_carry_over", report["failures"])

    def test_s2_blocked_by_assistant_progressed_before_first_meaningful_user_turn_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s2-early-progress"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {"1": {"assistant_audible_start_est_at": 1.0}}})
            _write_jsonl(session_dir / "worker-turns.jsonl", [])

            sip_payload = {"order_id": "order-s2-early-progress-test", "conversation_state": {"stage": "order_confirmation"}}
            records = [
                {
                    "event": "conversation_reply",
                    "request": {
                        "state": {"stage": "order_confirmation", "order_confirmed": False, "transcript": ["assistant: тест"]},
                        "user_message": "Алло, слухаю",
                    },
                    "response": {
                        "suggested_action": "confirm_order",
                        "state": {"stage": "delivery", "order_confirmed": True, "transcript": ["assistant: тест"]},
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

            self.assertEqual(
                report["checks"]["assistant_progressed_before_first_meaningful_user_turn"],
                "fail_assistant_progressed_before_first_meaningful_user_turn",
            )
            self.assertEqual(report["checks"]["scenario_s2"], "fail_assistant_progressed_before_first_meaningful_user_turn")
            self.assertIn("fail_assistant_progressed_before_first_meaningful_user_turn", report["failures"])

    def test_s2_blocked_by_first_turn_noise_false_positive_is_not_reported_as_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s2-first-turn-noise"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {"1": {"assistant_audible_start_est_at": 1.0}}})
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "suggested_action": "confirm_order",
                        "transcript": "Алло, слухаю",
                        "assistant_reply": "Підтверджуєте замовлення?",
                        "audio_dump": "rtp-0001-0002.wav",
                    }
                ],
            )

            sip_payload = {"order_id": "order-s2-first-turn-noise-test", "conversation_state": {"stage": "order_confirmation"}}

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=[],
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["first_turn_noise_false_positive"], "fail_first_turn_noise_false_positive")
            self.assertEqual(report["checks"]["scenario_s2"], "fail_first_turn_noise_false_positive")
            self.assertIn("fail_first_turn_noise_false_positive", report["failures"])

    def test_s2_second_delivery_turn_transcribed_but_not_accepted_before_close_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s2-early-close"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "call_closed_at": 3.4,
                    "turns": {"1": {"segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}},
                },
            )
            _write_jsonl(
                session_dir / "segment-journal.jsonl",
                [
                    {"ts": 1.1, "status": "transcribed", "token": "t-1", "transcript": "Укрпошта"},
                    {"ts": 1.2, "status": "accepted", "token": "t-1"},
                    {
                        "ts": 3.1,
                        "status": "transcribed",
                        "token": "t-2",
                        "transcript": "Тернопіль, вулиця Шевченка 10",
                    },
                ],
            )
            _write_jsonl(session_dir / "worker-turns.jsonl", [])

            sip_payload = {"order_id": "order-s2-early-close-test", "conversation_state": {"stage": "order_confirmation"}}

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=[],
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(
                report["checks"]["second_delivery_turn_not_accepted_before_call_closed"],
                "fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed",
            )
            self.assertEqual(
                report["checks"]["scenario_s2"],
                "fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed",
            )
            self.assertIn("fail_s2_second_delivery_turn_transcribed_not_accepted_before_call_closed", report["failures"])

    def test_s2_service_question_breaking_stage_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s2-service-question-broke"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {"1": {"assistant_audible_start_est_at": 1.0}}})
            _write_jsonl(session_dir / "worker-turns.jsonl", [])

            sip_payload = {
                "order_id": "order-s2-service-question-broke-test",
                "conversation_state": {
                    "stage": "delivery",
                    "delivery_method": "ukrposhta",
                    "delivery_address": "Тернопіль, вулиця Шевченка 10, будинок 5, квартира 12",
                    "transcript": [
                        "user: Укрпошта",
                        "user: Тернопіль, вулиця Шевченка 10, будинок 5, квартира 12",
                        "user: Скільки днів доставка?",
                    ],
                },
            }

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=[],
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["s2_service_question_survived"], "fail_s2_service_question_broke_stage")
            self.assertEqual(report["checks"]["scenario_s2"], "fail_s2_service_question_broke_stage")
            self.assertEqual(report["verdict"], "fail_s2_service_question_broke_stage")
            self.assertIn("fail_s2_service_question_broke_stage", report["failures"])


if __name__ == "__main__":
    unittest.main()
