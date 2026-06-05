import json
import contextlib
import tempfile
import unittest
import wave
from pathlib import Path

from scripts.build_ingest_timeline_report import build_report


class BuildIngestTimelineReportTests(unittest.TestCase):
    def _write_json(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _write_jsonl(self, path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _write_wav(self, path: Path, *, duration_seconds: float, rate: int = 8000) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        frames = max(1, int(duration_seconds * rate))
        with contextlib.closing(wave.open(str(path), "wb")) as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(rate)
            wav_file.writeframes(b"\x00\x00" * frames)

    def test_legacy_row_uses_final_recovery_instead_of_first_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-live-sniffer-024"
            self._write_json(session_dir / "session-bootstrap.json", {"accept_audio_after_ts": 123.0})
            self._write_jsonl(
                session_dir / "worker-turns.jsonl",
                [
                    {"audio_dump": "rtp-0001-decode.wav", "skipped": True, "stage": "before_accept_window"},
                    {
                        "turn_index": 1,
                        "audio_dump": "rtp-0003-decode.wav",
                        "transcript": "Вы тут?",
                        "assistant_reply": "Подскажите, пожалуйста, заказ ещё актуален?",
                    },
                ],
            )

            report = build_report(Path(tmp_dir), limit=None)

            self.assertEqual(report["count_observability"], 0)
            self.assertEqual(report["count_legacy"], 1)
            legacy_row = report["legacy_rows"][0]
            self.assertFalse(legacy_row["has_observability"])
            self.assertEqual(legacy_row["verdict"], "accepted")
            self.assertTrue(legacy_row["final_accepted"])
            self.assertEqual(legacy_row["first_skip_reason"], "before_accept_window")
            self.assertTrue(legacy_row["later_recovered"])

    def test_observability_breakdown_ignores_legacy_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            legacy_dir = root / "sip-gc-live-sniffer-100"
            self._write_json(legacy_dir / "session-bootstrap.json", {"accept_audio_after_ts": 100.0})
            self._write_jsonl(
                legacy_dir / "worker-turns.jsonl",
                [{"audio_dump": "rtp-0001-decode.wav", "skipped": True, "stage": "before_accept_window"}],
            )

            observability_dir = root / "sip-gc-live-sniffer-101"
            self._write_json(
                observability_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 200.0,
                    "first_segment_seen_at": 201.0,
                    "first_segment_accepted_at": 203.0,
                },
            )
            self._write_jsonl(
                observability_dir / "segment-journal.jsonl",
                [
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "seen",
                    },
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "before_accept_window",
                    },
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "accepted",
                        "transcript": "Алло",
                        "reached_stt": True,
                        "accepted_by_policy": True,
                    },
                ],
            )

            report = build_report(root, limit=None)

            self.assertEqual(report["count_total"], 2)
            self.assertEqual(report["count_observability"], 1)
            self.assertEqual(report["count_legacy"], 1)
            self.assertEqual(len(report["rows"]), 1)
            self.assertEqual(report["rows"][0]["call_id"], "sip-gc-live-sniffer-101")
            self.assertEqual(report["rows"][0]["verdict"], "accepted_after_buffer")
            self.assertEqual(
                report["observability_breakdown"]["seen_before_accept_window_but_recovered_later"],
                1,
            )
            self.assertEqual(
                report["observability_breakdown"]["accepted_after_buffer"],
                1,
            )
            self.assertEqual(report["observability_breakdown"]["still_buffered_at_end"], 0)
            self.assertEqual(report["observability_breakdown"]["expired_before_accept_window"], 0)

    def test_no_observability_sessions_produce_empty_breakdown_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-live-sniffer-200"
            self._write_json(session_dir / "session-bootstrap.json", {"accept_audio_after_ts": 321.0})
            self._write_jsonl(
                session_dir / "worker-turns.jsonl",
                [{"audio_dump": "rtp-0001-decode.wav", "skipped": True, "stage": "before_accept_window"}],
            )

            report = build_report(Path(tmp_dir), limit=None)

            self.assertEqual(report["rows"], [])
            self.assertEqual(report["observability_rows"], [])
            self.assertEqual(
                report["observability_breakdown"]["verdict_breakdown"],
                {},
            )

    def test_observability_breakdown_distinguishes_still_buffered_and_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            still_buffered_dir = root / "sip-obs-live-201"
            self._write_json(
                still_buffered_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": None,
                    "first_segment_seen_at": 200.0,
                    "first_segment_buffered_at": 200.1,
                },
            )
            self._write_jsonl(
                still_buffered_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "before_accept_window",
                    },
                ],
            )

            expired_dir = root / "sip-obs-live-202"
            self._write_json(
                expired_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 300.0,
                    "first_segment_seen_at": 299.0,
                    "first_segment_buffered_at": 299.1,
                    "first_segment_discarded_at": 312.0,
                    "drop_reason": "before_accept_window",
                },
            )
            self._write_jsonl(
                expired_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "before_accept_window",
                    },
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "expired",
                        "reason": "before_accept_window",
                    },
                ],
            )

            direct_accept_dir = root / "sip-obs-live-203"
            self._write_json(
                direct_accept_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 400.0,
                    "first_segment_seen_at": 401.0,
                    "first_segment_accepted_at": 401.5,
                },
            )
            self._write_jsonl(
                direct_accept_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0002-decode.wav", "audio_dump": "rtp-0002-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0002-decode.wav",
                        "audio_dump": "rtp-0002-decode.wav",
                        "status": "accepted",
                        "transcript": "Алло",
                        "reached_stt": True,
                        "accepted_by_policy": True,
                    },
                ],
            )

            report = build_report(root, limit=None)

            rows = {row["call_id"]: row for row in report["observability_rows"]}
            self.assertEqual(rows["sip-obs-live-201"]["verdict"], "still_buffered_at_end")
            self.assertEqual(rows["sip-obs-live-202"]["verdict"], "expired_before_accept_window")
            self.assertEqual(rows["sip-obs-live-203"]["verdict"], "accepted_without_buffer")
            self.assertEqual(report["observability_breakdown"]["still_buffered_at_end"], 1)
            self.assertEqual(report["observability_breakdown"]["expired_before_accept_window"], 1)
            self.assertEqual(report["observability_breakdown"]["accepted_without_buffer"], 1)
            self.assertEqual(report["observability_breakdown"]["final_accepted_true"], 1)

    def test_report_marks_semantically_suspicious_order_confirmation_accepts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            suspicious_dir = root / "sip-obs-live-301"
            self._write_json(
                suspicious_dir / "session-bootstrap.json",
                {
                    "bootstrap": {
                        "conversation_start": {
                            "state": {
                                "stage": "order_confirmation",
                            }
                        }
                    }
                },
            )
            self._write_json(
                suspicious_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 500.0,
                    "first_segment_seen_at": 501.0,
                    "first_segment_accepted_at": 502.0,
                },
            )
            self._write_jsonl(
                suspicious_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "accepted",
                        "transcript": "Как я вас слушаю?",
                        "reached_stt": True,
                        "accepted_by_policy": True,
                    },
                ],
            )

            valid_dir = root / "sip-obs-live-302"
            self._write_json(
                valid_dir / "session-bootstrap.json",
                {
                    "bootstrap": {
                        "conversation_start": {
                            "state": {
                                "stage": "order_confirmation",
                            }
                        }
                    }
                },
            )
            self._write_json(
                valid_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 600.0,
                    "first_segment_seen_at": 601.0,
                    "first_segment_accepted_at": 602.0,
                },
            )
            self._write_jsonl(
                valid_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0002-decode.wav", "audio_dump": "rtp-0002-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0002-decode.wav",
                        "audio_dump": "rtp-0002-decode.wav",
                        "status": "accepted",
                        "transcript": "Так, актуально.",
                        "reached_stt": True,
                        "accepted_by_policy": True,
                    },
                ],
            )

            report = build_report(root, limit=None)

            rows = {row["call_id"]: row for row in report["observability_rows"]}
            self.assertFalse(rows["sip-obs-live-301"]["semantic_valid_for_stage"])
            self.assertEqual(rows["sip-obs-live-301"]["semantic_warning"], "listening_backchannel")
            self.assertTrue(rows["sip-obs-live-302"]["semantic_valid_for_stage"])
            self.assertIsNone(rows["sip-obs-live-302"]["semantic_warning"])
            self.assertEqual(report["observability_breakdown"]["semantic_valid_true"], 1)
            self.assertEqual(report["observability_breakdown"]["semantic_valid_false"], 1)
            self.assertEqual(
                report["observability_breakdown"]["semantic_warning_breakdown"]["listening_backchannel"],
                1,
            )

    def test_report_marks_truncated_assistant_reply_as_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            session_dir = root / "sip-gc-live-prodready-f-001"
            media_dir = session_dir / "media"
            wav_1 = media_dir / "assistant-turn-01.wav"
            wav_2 = media_dir / "assistant-turn-02.wav"
            self._write_wav(wav_1, duration_seconds=4.0)
            self._write_wav(wav_2, duration_seconds=1.0)
            self._write_json(
                session_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 100.0,
                    "first_segment_seen_at": 101.0,
                    "first_segment_accepted_at": 102.0,
                },
            )
            self._write_jsonl(
                session_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "accepted",
                        "transcript": "Так.",
                        "reached_stt": True,
                        "accepted_by_policy": True,
                    },
                ],
            )
            self._write_jsonl(
                session_dir / "runtime-audio-delivery.jsonl",
                [
                    {"ts": 9.0, "event_type": "spool_updated", "turn_index": 1, "assistant_wav_path": str(wav_1)},
                    {"ts": 10.0, "event_type": "assistant_audible_start_est", "turn_index": 1},
                    {"ts": 11.0, "event_type": "spool_updated", "turn_index": 2, "assistant_wav_path": str(wav_2)},
                    {"ts": 12.0, "event_type": "assistant_audible_start_est", "turn_index": 2},
                ],
            )

            report = build_report(root, limit=None)
            rows = {row["call_id"]: row for row in report["observability_rows"]}
            self.assertEqual(rows["sip-gc-live-prodready-f-001"]["verdict"], "accepted_without_buffer")
            self.assertEqual(rows["sip-gc-live-prodready-f-001"]["final_verdict"], "fail_truncated_assistant_reply")
            self.assertEqual(
                rows["sip-gc-live-prodready-f-001"]["residual_reason_class"],
                "fail_truncated_assistant_reply",
            )

    def test_report_assigns_final_verdict_for_residual_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            before_accept_dir = root / "sip-obs-live-401"
            self._write_json(
                before_accept_dir / "session-bootstrap.json",
                {
                    "await_call_established_for_audio": True,
                    "accept_audio_after_ts": 110.0,
                    "call_established_ts": 100.0,
                },
            )
            self._write_json(
                before_accept_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 110.0,
                    "first_segment_seen_at": 105.0,
                    "first_segment_buffered_at": 105.1,
                },
            )
            self._write_jsonl(
                before_accept_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "before_accept_window",
                    },
                ],
            )

            replay_seed_dir = root / "sip-obs-live-402"
            self._write_json(
                replay_seed_dir / "session-bootstrap.json",
                {
                    "await_call_established_for_audio": True,
                    "accept_audio_after_ts": None,
                    "call_established_ts": None,
                },
            )
            self._write_json(
                replay_seed_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": None,
                    "first_segment_seen_at": 205.0,
                    "first_segment_buffered_at": 205.1,
                },
            )
            self._write_jsonl(
                replay_seed_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "before_accept_window",
                    },
                ],
            )

            noise_dead_end_dir = root / "sip-obs-live-403"
            self._write_json(
                noise_dead_end_dir / "session-bootstrap.json",
                {
                    "await_call_established_for_audio": True,
                    "accept_audio_after_ts": 310.0,
                    "call_established_ts": 300.0,
                },
            )
            self._write_json(
                noise_dead_end_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 310.0,
                    "first_segment_seen_at": 305.0,
                    "first_segment_buffered_at": 305.1,
                },
            )
            self._write_jsonl(
                noise_dead_end_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "before_accept_window",
                    },
                    {
                        "token": "rtp-0002-decode.wav",
                        "audio_dump": "rtp-0002-decode.wav",
                        "status": "transcribe_failed",
                        "reason": "Transcript looks like noise or backchannel speech.",
                    },
                ],
            )
            self._write_jsonl(
                noise_dead_end_dir / "worker-turns.jsonl",
                [
                    {"audio_dump": "rtp-0001-decode.wav", "skipped": True, "stage": "before_accept_window"},
                    {
                        "audio_dump": "rtp-0002-decode.wav",
                        "skipped": True,
                        "stage": "transcribe",
                        "error": "Transcript looks like noise or backchannel speech.",
                    },
                ],
            )

            short_dead_end_dir = root / "sip-obs-live-404"
            self._write_json(
                short_dead_end_dir / "session-bootstrap.json",
                {
                    "await_call_established_for_audio": True,
                    "accept_audio_after_ts": 410.0,
                    "call_established_ts": 400.0,
                },
            )
            self._write_json(
                short_dead_end_dir / "ingest-timeline.json",
                {
                    "accept_audio_after_ts": 410.0,
                    "first_segment_seen_at": 405.0,
                    "first_segment_buffered_at": 405.1,
                },
            )
            self._write_jsonl(
                short_dead_end_dir / "segment-journal.jsonl",
                [
                    {"token": "rtp-0001-decode.wav", "audio_dump": "rtp-0001-decode.wav", "status": "seen"},
                    {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "status": "buffered",
                        "reason": "short_utterance_waiting",
                    },
                    {
                        "token": "rtp-0002-decode.wav",
                        "audio_dump": "rtp-0002-decode.wav",
                        "status": "transcribe_failed",
                        "reason": "Transcript looks like noise or backchannel speech.",
                    },
                ],
            )

            report = build_report(root, limit=None)

            rows = {row["call_id"]: row for row in report["observability_rows"]}
            self.assertEqual(rows["sip-obs-live-401"]["final_verdict"], "before_accept_window")
            self.assertEqual(rows["sip-obs-live-401"]["residual_reason_class"], "before_accept_window")
            self.assertEqual(rows["sip-obs-live-402"]["final_verdict"], "null_accept_window_replay_seed")
            self.assertEqual(rows["sip-obs-live-403"]["final_verdict"], "noise_or_backchannel_dead_end")
            self.assertEqual(rows["sip-obs-live-404"]["final_verdict"], "short_utterance_dead_end")
            self.assertEqual(report["observability_breakdown"]["residual_reason_breakdown"]["before_accept_window"], 1)
            self.assertEqual(
                report["observability_breakdown"]["residual_reason_breakdown"]["null_accept_window_replay_seed"],
                1,
            )
            self.assertEqual(
                report["observability_breakdown"]["residual_reason_breakdown"]["noise_or_backchannel_dead_end"],
                1,
            )
            self.assertEqual(
                report["observability_breakdown"]["residual_reason_breakdown"]["short_utterance_dead_end"],
                1,
            )


if __name__ == "__main__":
    unittest.main()
