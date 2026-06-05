import json
import tempfile
import unittest
from pathlib import Path

from quality.live_harness_verifier import PROJECT_ROOT, extract_s3_signals


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


def _build_conversation_reply(*, user_message: str, bucket: str | None, fallback_len: int, stage: str = "upsell") -> dict:
    state = {
        "stage": stage,
        "bounded_llm_fallback_last_used_transcript_len": fallback_len,
        "bounded_llm_fallback_last_bucket": bucket,
    }
    return {
        "event": "conversation_reply",
        "request": {"user_message": user_message},
        "response": {"state": state, "suggested_action": "explain_upsell"},
    }


class TestLiveHarnessVerifierS3FallbackTarget(unittest.TestCase):
    def test_target_step_10(self) -> None:
        session_id = "sip-test-s3-fallback-target-001"
        order_id = "order-test-s3-fallback-target-001"
        sip_session_path = PROJECT_ROOT / "data" / "binotel_sip_bridge_sessions" / f"{session_id}.json"
        conversation_path = PROJECT_ROOT / "data" / "conversation_logs" / f"{order_id}.jsonl"
        sip_session_path.parent.mkdir(parents=True, exist_ok=True)
        conversation_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            _write_json(
                sip_session_path,
                {
                    "session_id": session_id,
                    "order_id": order_id,
                    "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                    "conversation_state": {
                        "bounded_llm_fallback_last_used_transcript_len": -1,
                        "bounded_llm_fallback_last_bucket": None,
                    },
                },
            )

            rows: list[dict] = []
            for idx in range(12):
                if idx == 9:
                    rows.append(
                        _build_conversation_reply(
                            user_message="А якщо я часто сушу волосся, що ви б порадили без зайвої переплати?",
                            bucket="upsell",
                            fallback_len=120,
                        )
                    )
                else:
                    rows.append(
                        _build_conversation_reply(
                            user_message=f"turn-{idx}",
                            bucket=None,
                            fallback_len=-1,
                        )
                    )
            rows.append(
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "Добре, тоді давайте покращену версію."},
                    "response": {
                        "suggested_action": "accept_upsell",
                        "state": {
                            "stage": "closing",
                            "bounded_llm_fallback_last_used_transcript_len": 120,
                            "bounded_llm_fallback_last_bucket": "upsell",
                        },
                    },
                }
            )
            _write_jsonl(conversation_path, rows)

            with tempfile.TemporaryDirectory() as tmp:
                session_dir = Path(tmp) / session_id
                session_dir.mkdir(parents=True, exist_ok=True)
                _write_jsonl(
                    session_dir / "worker-turns.jsonl",
                    [
                        {
                            "turn_index": 2,
                            "audio_dump": "rtp-0002-decode.wav",
                            "suggested_action": "ask_delivery_correction",
                            "transcript": "Ні, інше місто.",
                            "assistant_reply": "Добре, підкажіть правильне місто.",
                        }
                    ],
                )
                signals = extract_s3_signals(session_dir)
                self.assertEqual(signals["fallback_target_status"], "target")
                self.assertEqual(signals["fallback_target_detail"]["fallback_target_step"], 10)
                self.assertEqual(signals["fallback_target_detail"]["first_upsell_fallback_step"], 10)
        finally:
            if sip_session_path.exists():
                sip_session_path.unlink()
            if conversation_path.exists():
                conversation_path.unlink()

    def test_backup_step_11(self) -> None:
        session_id = "sip-test-s3-fallback-backup-001"
        order_id = "order-test-s3-fallback-backup-001"
        sip_session_path = PROJECT_ROOT / "data" / "binotel_sip_bridge_sessions" / f"{session_id}.json"
        conversation_path = PROJECT_ROOT / "data" / "conversation_logs" / f"{order_id}.jsonl"
        sip_session_path.parent.mkdir(parents=True, exist_ok=True)
        conversation_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            _write_json(
                sip_session_path,
                {
                    "session_id": session_id,
                    "order_id": order_id,
                    "metadata": {"spoken_script_id": "S3-UA-RESILIENCE-FALLBACK-BIG-001"},
                    "conversation_state": {
                        "bounded_llm_fallback_last_used_transcript_len": -1,
                        "bounded_llm_fallback_last_bucket": None,
                    },
                },
            )

            rows: list[dict] = []
            for idx in range(12):
                if idx == 10:
                    rows.append(
                        _build_conversation_reply(
                            user_message="А якби ви брали для щоденного користування, що порадите без зайвої переплати?",
                            bucket="upsell",
                            fallback_len=220,
                        )
                    )
                else:
                    rows.append(
                        _build_conversation_reply(
                            user_message=f"turn-{idx}",
                            bucket=None,
                            fallback_len=-1,
                        )
                    )
            rows.append(
                {
                    "event": "conversation_reply",
                    "request": {"user_message": "Добре, тоді давайте покращену версію."},
                    "response": {
                        "suggested_action": "accept_upsell",
                        "state": {
                            "stage": "closing",
                            "bounded_llm_fallback_last_used_transcript_len": 220,
                            "bounded_llm_fallback_last_bucket": "upsell",
                        },
                    },
                }
            )
            _write_jsonl(conversation_path, rows)

            with tempfile.TemporaryDirectory() as tmp:
                session_dir = Path(tmp) / session_id
                session_dir.mkdir(parents=True, exist_ok=True)
                _write_jsonl(
                    session_dir / "worker-turns.jsonl",
                    [
                        {
                            "turn_index": 2,
                            "audio_dump": "rtp-0002-decode.wav",
                            "suggested_action": "ask_delivery_correction",
                            "transcript": "Ні, інше місто.",
                            "assistant_reply": "Добре, підкажіть правильне місто.",
                        }
                    ],
                )
                signals = extract_s3_signals(session_dir)
                self.assertEqual(signals["fallback_target_status"], "backup_only")
                self.assertEqual(signals["fallback_target_detail"]["fallback_target_step"], 10)
                self.assertEqual(signals["fallback_target_detail"]["first_upsell_fallback_step"], 11)
        finally:
            if sip_session_path.exists():
                sip_session_path.unlink()
            if conversation_path.exists():
                conversation_path.unlink()


if __name__ == "__main__":
    unittest.main()

