import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class LiveHarnessVerifierOpeningEchoTests(unittest.TestCase):
    def test_opening_playback_echo_is_surfaced_as_hard_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-opening-echo"
            session_dir.mkdir(parents=True, exist_ok=True)
            opening = (
                "Доброго дня, це інтернет-магазин. Підкажіть, будь ласка, можете зараз коротко "
                "підтвердити замовлення на Фен AirStyle Basic?"
            )
            _write_json(
                session_dir / "session-bootstrap.json",
                {"bootstrap": {"conversation_start": {"reply": opening}}},
            )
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
                        "transcript": opening,
                        "assistant_reply": "Так, підтвердіть, будь ласка.",
                        "audio_dump": "dump-2026-06-03-21-40-52-dec.wav",
                    }
                ],
            )

            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_opening_playback_echo")
            self.assertEqual(report["checks"]["opening_playback_echo"], "fail_opening_playback_echo")
            self.assertIn("fail_opening_playback_echo", report["failures"])


if __name__ == "__main__":
    unittest.main()

