import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quality.live_harness_verifier import build_live_harness_report


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class LiveHarnessVerifierS3CloseSafetyTests(unittest.TestCase):
    def test_surfaces_step_when_call_closes_before_closing_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sip-gc-live-big-test-s3-close"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                session_dir / "runtime-audio-delivery.json",
                {"call_closed_at": 12.0, "turns": {"1": {"segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}}},
            )

            sip_payload = {
                "order_id": "order-s3-close-test",
                "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                "conversation_state": {"stage": "upsell", "transcript": []},
            }

            records = [
                {"event": "conversation_reply", "request": {"user_message": "1"}, "response": {"suggested_action": "a", "state": {"stage": "delivery"}}},
                {"event": "conversation_reply", "request": {"user_message": "2"}, "response": {"suggested_action": "a", "state": {"stage": "delivery"}}},
                {"event": "conversation_reply", "request": {"user_message": "3"}, "response": {"suggested_action": "a", "state": {"stage": "delivery"}}},
                {"event": "conversation_reply", "request": {"user_message": "4"}, "response": {"suggested_action": "a", "state": {"stage": "delivery"}}},
                {"event": "conversation_reply", "request": {"user_message": "5"}, "response": {"suggested_action": "a", "state": {"stage": "delivery"}}},
            ]

            with patch(
                "quality.live_harness_verifier._load_sip_bridge_session_payload",
                return_value=sip_payload,
            ), patch(
                "quality.live_harness_verifier._load_conversation_log",
                return_value=records,
            ):
                report = build_live_harness_report(session_dir)

            self.assertEqual(report["checks"]["close_safety"], "fail_call_closed_before_closing_stage")
            detail = report["failure_details"]["fail_call_closed_before_closing_stage"]
            self.assertEqual(detail["spoken_script_id"], "S3-UA-RESILIENCE-FALLBACK-BIG-001")
            self.assertEqual(detail["final_stage"], "upsell")
            self.assertEqual(detail["processed_user_turns"], 5)
            self.assertEqual(detail["last_completed_step"], 5)
            self.assertEqual(detail["next_expected_step"], 6)


if __name__ == "__main__":
    unittest.main()

