import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class LiveHarnessVerifierFailPriorityTests(unittest.TestCase):
    def test_reply_after_close_is_not_masked_by_reply_generated_not_audible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-priority"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "call_closed_at": 10.0,
                    "turns": {"1": {"segment_policy_accepted_at": 12.0}},
                },
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "suggested_action": "confirm_order",
                        "transcript": "Так.",
                        "assistant_reply": "Добре.",
                        "audio_dump": "rtp-0001-decode.wav",
                    }
                ],
            )

            report = build_live_harness_report(session_dir)
            self.assertEqual(report["checks"]["reply_generated_not_audible"], "fail_reply_generated_not_audible")
            self.assertEqual(report["checks"]["feel"], "fail_reply_after_close")
            self.assertIn("fail_reply_generated_not_audible", report["failures"])
            self.assertIn("fail_reply_after_close", report["failures"])
            self.assertEqual(report["verdict"], "fail_reply_after_close")


if __name__ == "__main__":
    unittest.main()

