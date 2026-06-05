import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class LiveHarnessVerifierDuplicateSuppressionRecoveryTests(unittest.TestCase):
    def test_recovered_after_duplicate_suppression_is_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-duplicate-suppression"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {"turns": {"1": {"segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}}},
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "suggested_action": "confirm_order",
                        "transcript": "Так.",
                        "assistant_reply": "Підтверджуєте замовлення?",
                        "audio_dump": "rtp-0001-decode.wav",
                    },
                    {
                        "turn_index": 2,
                        "suggested_action": "confirm_order",
                        "transcript": "Так, підтверджую.",
                        "assistant_reply": "Підтверджуєте замовлення?",
                        "audio_dump": "rtp-0002-decode.wav",
                    },
                ],
            )

            report = build_live_harness_report(session_dir)
            self.assertEqual(report["checks"]["duplicate_step_reply"], "survived_duplicate_step_reply")
            self.assertEqual(report["checks"]["recovered_after_duplicate_suppression"], "survived_after_duplicate_suppression")
            self.assertEqual(report["verdict"], "survived_duplicate_step_reply")


if __name__ == "__main__":
    unittest.main()

