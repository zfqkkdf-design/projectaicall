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


class LiveHarnessVerifierS3MissingCorrectionTests(unittest.TestCase):
    def test_s3_missing_correction_is_surfaced_when_script_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s3-missing-correction"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {"1": {"assistant_audible_start_est_at": 1.0}}})
            _write_jsonl(session_dir / "worker-turns.jsonl", [])

            sip_payload = {
                "order_id": "order-s3-missing-correction-test",
                "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                "conversation_state": {"stage": "delivery"},
            }

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=[],
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["s3_correction_seen"], "fail_s3_missing_correction")
            self.assertEqual(report["checks"]["scenario_s3"], "fail_s3_missing_correction")
            self.assertEqual(report["verdict"], "fail_s3_missing_correction")
            self.assertIn("fail_s3_missing_correction", report["failures"])


if __name__ == "__main__":
    unittest.main()

