import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class LiveHarnessVerifierAudibleAttributionTests(unittest.TestCase):
    def test_flags_audible_without_generation_timing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-audible-mismatch"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "turns": {
                        "1": {"turn_index": 1, "spool_updated_at": 10.0},
                        "2": {"turn_index": 2, "assistant_audible_start_est_at": 12.0},
                    }
                },
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_audible_attribution_mismatch")
            self.assertEqual(report["checks"]["audible_attribution"], "fail_audible_attribution_mismatch")
            self.assertIn("fail_audible_attribution_mismatch", report["failures"])
            detail = report["failure_details"]["fail_audible_attribution_mismatch"]
            self.assertEqual(detail["reason"], "audible_attribution_mismatch")

    def test_allows_audible_with_spool_or_wav_timing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-audible-ok"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {
                    "turns": {
                        "1": {"turn_index": 1, "spool_updated_at": 10.0, "assistant_audible_start_est_at": 12.0},
                    }
                },
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["checks"]["audible_attribution"], "ok")


if __name__ == "__main__":
    unittest.main()

