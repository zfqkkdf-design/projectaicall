import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


class TestLiveHarnessVerifierSessionReply500(unittest.TestCase):
    def test_surfaces_session_reply_exception_500(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-test-500"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(session_dir / "runtime-audio-delivery.json", {"turns": {}})
            _write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {
                        "audio_dump": "rtp-0002-decode.wav",
                        "skipped": True,
                        "stage": "session_reply_exception",
                        "error": "Internal Server Error",
                        "error_class": "HTTPStatusError",
                        "status_code": 500,
                        "transcript": "Нова пошта.",
                    }
                ],
            )

            report = build_live_harness_report(session_dir)
            self.assertEqual(report["checks"]["session_reply_exception_500"], "fail_session_reply_exception_500")
            self.assertEqual(report["verdict"], "fail_session_reply_exception_500")
            self.assertEqual(report["failure_details"]["fail_session_reply_exception_500"]["status_code"], 500)


if __name__ == "__main__":
    unittest.main()

