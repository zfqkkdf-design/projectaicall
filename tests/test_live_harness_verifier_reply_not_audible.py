import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class LiveHarnessVerifierReplyNotAudibleTests(unittest.TestCase):
    def test_reply_generated_but_not_audible_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-reply-not-audible"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {"turns": {"1": {"segment_policy_accepted_at": 1.0}}},
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "suggested_action": "confirm_order",
                        "transcript": "Так, замовлення актуальне.",
                        "assistant_reply": "Добре, підкажіть, будь ласка, доставку Новою поштою чи Укрпоштою?",
                        "audio_dump": "dump-2026-06-03-21-40-52-dec.wav",
                    }
                ],
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_reply_generated_not_audible")
            self.assertEqual(report["checks"]["reply_generated_not_audible"], "fail_reply_generated_not_audible")
            self.assertEqual(report["checks"]["feel"], "fail_reply_generated_not_audible")
            self.assertIn("fail_reply_generated_not_audible", report["failures"])

    def test_generated_reply_not_audible_event_is_surfaced_without_segment_accept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-reply-not-audible-event"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "call_closed_at": 20.0,
                    "turns": {
                        "1": {
                            "turn_index": 1,
                            "session_reply_done_at": 10.0,
                            "tts_ready_at": 10.2,
                            "wav_ready_at": 10.4,
                            "spool_updated_at": 10.6,
                            "generated_reply_not_audible_at": 20.0,
                            "not_audible_reason": "spool_updated_without_audibility",
                        }
                    },
                },
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "suggested_action": "confirm_order",
                        "transcript": "Так, замовлення актуальне.",
                        "assistant_reply": "Добре, підкажіть, будь ласка, доставку Новою поштою чи Укрпоштою?",
                        "audio_dump": "dump-2026-06-03-21-40-52-dec.wav",
                    }
                ],
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_reply_generated_not_audible")
            detail = report["failure_details"]["fail_reply_generated_not_audible"]
            self.assertEqual(detail["reason"], "reply_generated_but_not_audible")
            self.assertEqual(len(detail["not_audible_turns"]), 1)
            self.assertEqual(detail["not_audible_turns"][0]["turn_index"], 1)

    def test_multiple_generated_replies_not_audible_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-reply-not-audible-multi"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "call_closed_at": 30.0,
                    "turns": {
                        "1": {
                            "turn_index": 1,
                            "spool_updated_at": 10.6,
                            "generated_reply_not_audible_at": 30.0,
                            "not_audible_reason": "spool_updated_without_audibility",
                        },
                        "2": {
                            "turn_index": 2,
                            "spool_updated_at": 12.1,
                            "generated_reply_not_audible_at": 30.0,
                            "not_audible_reason": "spool_updated_without_audibility",
                        },
                    },
                },
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "suggested_action": "confirm_order",
                        "transcript": "Так, замовлення актуальне.",
                        "assistant_reply": "Підкажіть спосіб доставки.",
                        "audio_dump": "dump-1.wav",
                    },
                    {
                        "turn_index": 2,
                        "suggested_action": "ask_delivery",
                        "transcript": "Нова пошта.",
                        "assistant_reply": "Місто, будь ласка.",
                        "audio_dump": "dump-2.wav",
                    },
                ],
            )
            report = build_live_harness_report(session_dir)
            detail = report["failure_details"]["fail_reply_generated_not_audible"]
            self.assertEqual([row["turn_index"] for row in detail["not_audible_turns"]], [1, 2])


if __name__ == "__main__":
    unittest.main()
