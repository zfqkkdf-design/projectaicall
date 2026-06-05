import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class TestLiveHarnessVerifierUniquePostomatRecovery(unittest.TestCase):
    def test_surfaces_missed_unique_postomat_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-unique-postomat"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "turns": {
                        "1": {
                            "segment_policy_accepted_at": 1.0,
                            "assistant_audible_start_est_at": 2.0,
                        }
                    }
                },
            )
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "turn_index": 1,
                        "audio_dump": "rtp-0001-decode.wav",
                        "transcript": "Поштомат 64268.",
                        "suggested_action": "ask_delivery",
                        "assistant_reply": "Добре, поштомат 64268 зафіксувала. Підкажіть, будь ласка, місто.",
                    }
                ],
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(
                report["checks"]["unique_postomat_recovery"],
                "survived_missed_unique_postomat_recovery",
            )
            self.assertEqual(report["checks"]["delivered_wrong_step_recovery"], "survived_delivered_wrong_step_recovery")
            self.assertEqual(report["verdict"], "survived_missed_unique_postomat_recovery")


if __name__ == "__main__":
    unittest.main()
