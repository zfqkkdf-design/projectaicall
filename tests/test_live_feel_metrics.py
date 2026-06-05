import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterable
import wave

from quality.live_harness_verifier import build_live_harness_report


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rows.append(json.loads(line))
    return rows


def _extract_call_closed_at(runtime_payload: dict[str, Any]) -> float | None:
    top_level = runtime_payload.get("call_closed_at")
    if isinstance(top_level, (int, float)) and top_level > 0:
        return float(top_level)
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict):
        return None
    values: list[float] = []
    for payload in turns.values():
        if not isinstance(payload, dict):
            continue
        value = payload.get("call_closed_at")
        if isinstance(value, (int, float)) and value > 0:
            values.append(float(value))
    return max(values) if values else None


def _iter_accepted_turns(worker_turns: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for row in worker_turns:
        if isinstance(row.get("turn_index"), int) and isinstance(row.get("suggested_action"), str):
            yield row


def _is_delivery_fact_turn(row: dict[str, Any]) -> bool:
    suggested = str(row.get("suggested_action") or "")
    if suggested not in {"review_delivery_details", "ask_delivery"} and not suggested.startswith("confirm_delivery:"):
        return False
    reply = str(row.get("assistant_reply") or "").lower()
    markers = (
        "зафіксувала",
        "звірю доставку",
        "правильно зрозуміла",
        "доставку зафіксувала",
    )
    if not any(marker in reply for marker in markers):
        return False
    if "(" in reply and ")" in reply:
        return True
    if re.search(r"(поштомат|постомат)\s*\d{3,}", reply):
        return True
    if re.search(r"(місто|город)\s+[а-яіїєґ]{3,}", reply):
        return True
    return False


def _extract_delivery_method(text: str) -> set[str]:
    lowered = str(text or "").lower()
    entities: set[str] = set()
    if "нова пошта" in lowered or "новою поштою" in lowered:
        entities.add("delivery_method:nova_poshta")
    if "укрпошта" in lowered or "укрпоштою" in lowered or "укрпочта" in lowered:
        entities.add("delivery_method:ukrposhta")
    return entities


def _extract_postomat_entities(text: str) -> set[str]:
    lowered = str(text or "").lower()
    entities: set[str] = set()
    for match in re.finditer(r"(поштомат|постомат)\s*([0-9][0-9\s]{2,})", lowered):
        digits = re.sub(r"\s+", "", match.group(2))
        if len(digits) >= 3:
            entities.add(f"postomat:{digits}")
    return entities


def _extract_city_from_reply(reply: str) -> set[str]:
    lowered = str(reply or "").lower()
    match = re.search(r"\(([^)]+)\)", lowered)
    if not match:
        return set()
    bracket = match.group(1)
    head = bracket.split(",")[0].strip()
    head = re.sub(r"\s{2,}", " ", re.sub(r"[^\w\s'’іїєґ-]+", " ", head)).strip()
    if not head or any(char.isdigit() for char in head):
        return set()
    return {f"city:{head}"}


def _is_plausible_city_token(token: str) -> bool:
    token = str(token or "").strip().lower()
    if len(token) < 3:
        return False
    if any(char.isdigit() for char in token):
        return False
    if re.search(r"(.)\1\1", token):
        return False
    return True


def _extract_city_from_transcript(transcript: str) -> set[str]:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return set()
    tokens = [token for token in cleaned.split() if _is_plausible_city_token(token)]
    if not tokens:
        return set()
    if len(tokens) == 1:
        return set()
    if len(tokens) <= 3:
        return {f"city:{' '.join(tokens)}"}
    return set()


def _extract_entities_from_transcript(transcript: str) -> set[str]:
    return _extract_delivery_method(transcript) | _extract_city_from_transcript(transcript) | _extract_postomat_entities(
        transcript
    )


def _extract_entities_from_reply(reply: str) -> set[str]:
    return _extract_delivery_method(reply) | _extract_city_from_reply(reply) | _extract_postomat_entities(reply)


def compute_semantic_integrity_verdict(session_dir: Path) -> str:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    confirmed_memory: set[str] = set()
    for row in _iter_accepted_turns(worker_turns):
        if not _is_delivery_fact_turn(row):
            continue
        transcript = str(row.get("transcript") or "")
        reply = str(row.get("assistant_reply") or "")
        transcript_entities = _extract_entities_from_transcript(transcript)
        reply_entities = _extract_entities_from_reply(reply)
        introduced = reply_entities - transcript_entities - confirmed_memory
        introduced = {entity for entity in introduced if entity.split(":", 1)[0] in {"city", "postomat", "delivery_method"}}
        if introduced:
            return "fail_hallucinated_delivery_detail"
        if transcript_entities and reply_entities <= (transcript_entities | confirmed_memory):
            confirmed_memory |= transcript_entities
    return "ok"


def compute_silence_verdict(session_dir: Path) -> str | None:
    runtime_path = session_dir / "runtime-audio-delivery.json"
    if not runtime_path.exists():
        return None
    runtime_payload = _read_json(runtime_path)
    call_closed_at = _extract_call_closed_at(runtime_payload)
    if call_closed_at is None:
        return None
    turns = runtime_payload.get("turns")
    has_policy_accept = False
    if isinstance(turns, dict):
        has_policy_accept = any(
            isinstance(turn.get("segment_policy_accepted_at"), (int, float)) and turn.get("segment_policy_accepted_at")
            for turn in turns.values()
            if isinstance(turn, dict)
        )
    if has_policy_accept:
        return None
    journal_statuses = {str(row.get("status") or "") for row in _read_jsonl(session_dir / "segment-journal.jsonl")}
    stt_like_statuses = {"transcribed", "accepted", "validation_failed", "transcribe_failed"}
    timeline_events = {str(row.get("event") or "") for row in _read_jsonl(session_dir / "ingest-timeline.jsonl")}
    has_stt = bool(journal_statuses & stt_like_statuses) or "transcribe_start" in timeline_events
    return "silence_after_stt" if has_stt else "silence_no_stt"


def compute_feel_verdict(session_dir: Path) -> str:
    silence_subtype = compute_silence_verdict(session_dir)
    if silence_subtype is not None:
        return "fail_silence"
    runtime_payload = _read_json(session_dir / "runtime-audio-delivery.json")
    call_closed_at = _extract_call_closed_at(runtime_payload)
    turns = runtime_payload.get("turns")
    if not isinstance(turns, dict) or not turns:
        return "fail_silence"
    if call_closed_at is not None:
        call_closed_ts = float(call_closed_at)
        for turn in turns.values():
            if not isinstance(turn, dict):
                continue
            accepted_at = turn.get("segment_policy_accepted_at")
            if isinstance(accepted_at, (int, float)) and float(accepted_at) > call_closed_ts:
                return "fail_reply_after_close"
            audible_at = turn.get("assistant_audible_start_est_at")
            if isinstance(audible_at, (int, float)) and float(audible_at) > call_closed_ts:
                return "fail_reply_after_close"
    accepted = [
        turn
        for turn in turns.values()
        if isinstance(turn, dict)
        and isinstance(turn.get("segment_policy_accepted_at"), (int, float))
        and isinstance(turn.get("assistant_audible_start_est_at"), (int, float))
        and isinstance(turn.get("session_reply_done_at"), (int, float))
    ]
    if not accepted:
        return "fail_silence"
    first = min(accepted, key=lambda item: int(item.get("turn_index") or 10**9))
    session_reply_done_at = float(first["session_reply_done_at"])
    assistant_audible_start_est_at = float(first["assistant_audible_start_est_at"])
    delta = assistant_audible_start_est_at - session_reply_done_at
    if delta <= 2.5:
        return "ok"
    if delta <= 4.0:
        return "degraded"
    return "fail_late_reply"


def _looks_like_greeting_like_first_turn(transcript: str, error: str | None) -> bool:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        cleaned = ""
    lowered_error = str(error or "").lower()
    greeting_markers = (
        "добрий день",
        "доброго дня",
        "добрый день",
        "здравствуйте",
        "здрастуйте",
        "привіт",
        "привет",
    )
    if any(marker in cleaned for marker in greeting_markers):
        return True
    if "greeting/listening ack" in lowered_error or "unsafe for order confirmation" in lowered_error:
        return True
    return False


def compute_first_turn_retry_burn_verdict(session_dir: Path) -> str:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    accepted_turns = list(_iter_accepted_turns(worker_turns))
    if not accepted_turns:
        return "ok"
    first_turn_index = min(int(row.get("turn_index") or 10**9) for row in accepted_turns)
    first_accepted_pos = None
    for idx, row in enumerate(worker_turns):
        if int(row.get("turn_index") or -1) == first_turn_index and "suggested_action" in row:
            first_accepted_pos = idx
            break
    if first_accepted_pos is None:
        return "ok"
    for row in worker_turns[:first_accepted_pos]:
        if row.get("skipped") is not True:
            continue
        stage = str(row.get("stage") or "")
        if not stage.startswith("first_turn_"):
            continue
        if _looks_like_greeting_like_first_turn(str(row.get("transcript") or ""), str(row.get("error") or "")):
            return "degraded_first_turn_retry_burn"
    return "ok"


def _parse_rtp_sequence(audio_dump: str) -> int | None:
    match = re.search(r"rtp-(\d+)-", str(audio_dump or "").lower())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def compute_replay_order_verdict(session_dir: Path) -> str:
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    max_seq_seen: int | None = None
    saw_delivery_turn = False
    for row in _iter_accepted_turns(worker_turns):
        if _is_delivery_fact_turn(row):
            saw_delivery_turn = True
        seq = _parse_rtp_sequence(str(row.get("audio_dump") or ""))
        if seq is None:
            continue
        if max_seq_seen is None:
            max_seq_seen = seq
            continue
        if saw_delivery_turn and seq < max_seq_seen:
            return "fail_stale_replay_order"
        if seq > max_seq_seen:
            max_seq_seen = seq
    return "ok"


def _load_dialogue_language(session_dir: Path) -> str | None:
    state_path = session_dir / "worker-state.json"
    if state_path.exists():
        try:
            payload = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            language = str(payload.get("language") or "").strip().lower()
            if language:
                return language
    worker_turns = _read_jsonl(session_dir / "worker-turns.jsonl")
    for row in _iter_accepted_turns(worker_turns):
        language = str(row.get("language") or row.get("assistant_language") or "").strip().lower()
        if language:
            return language
    return None


def _detect_ack_language(text: str) -> str | None:
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return None

    ru_markers = (
        "пожалуйста",
        "секундочку",
        "секунду",
        "минутку",
        "сейчас",
        "подскажу",
        "проверю",
        "одну минуту",
    )
    uk_markers = (
        "будь ласка",
        "хвилинку",
        "зараз",
        "підкажу",
        "перевірю",
        "одну мить",
    )

    ru_score = 0
    uk_score = 0
    if any(marker in cleaned for marker in ru_markers):
        ru_score += 2
    if any(marker in cleaned for marker in uk_markers):
        uk_score += 2
    if re.search(r"[їєґі]", cleaned):
        uk_score += 1
    if re.search(r"[ыэёъ]", cleaned):
        ru_score += 1

    if ru_score >= 2 and ru_score >= uk_score + 1:
        return "ru"
    if uk_score >= 2 and uk_score >= ru_score + 1:
        return "uk"
    return None


def compute_ack_annoyance_verdict(session_dir: Path) -> str:
    dialogue_language = _load_dialogue_language(session_dir)
    if dialogue_language is None:
        return "ok"
    dialogue_language = dialogue_language.strip().lower()
    if dialogue_language not in {"uk", "ru"}:
        return "ok"

    rows = _read_jsonl(session_dir / "ingest-timeline.jsonl")
    ack_events: list[dict[str, Any]] = [
        row for row in rows if str(row.get("event") or "") == "processing_ack_published"
    ]
    if not ack_events:
        return "ok"

    ack_ts: list[float] = []
    mismatch_count = 0
    for row in ack_events:
        raw_ts = row.get("ts")
        if raw_ts is None and isinstance(row.get("payload"), dict):
            raw_ts = row["payload"].get("ts")
        try:
            ts = float(raw_ts) if raw_ts is not None else None
        except (TypeError, ValueError):
            ts = None
        if ts is not None:
            ack_ts.append(ts)
        ack_text = ""
        if isinstance(row.get("payload"), dict):
            ack_text = str(row["payload"].get("text") or "")
        ack_lang = _detect_ack_language(ack_text)
        if ack_lang is not None and ack_lang != dialogue_language:
            mismatch_count += 1

    ack_ts.sort()
    spam_verdict = "ok"
    if len(ack_events) >= 3:
        spam_verdict = "fail_ack_spam"
    elif len(ack_events) >= 2:
        spam_verdict = "degraded_ack_spam"

    wrong_lang_verdict = "ok"
    if mismatch_count >= 2:
        wrong_lang_verdict = "fail_wrong_language_ack"
    elif mismatch_count == 1:
        wrong_lang_verdict = "degraded_wrong_language_ack"

    if spam_verdict.startswith("fail") and wrong_lang_verdict.startswith("fail"):
        return "fail_ack_spam_and_wrong_language"
    if spam_verdict.startswith("fail"):
        return spam_verdict
    if wrong_lang_verdict.startswith("fail"):
        return wrong_lang_verdict
    if spam_verdict.startswith("degraded") and wrong_lang_verdict.startswith("degraded"):
        return "degraded_ack_spam_and_wrong_language"
    if wrong_lang_verdict.startswith("degraded"):
        return wrong_lang_verdict
    if spam_verdict.startswith("degraded"):
        return spam_verdict
    return "ok"


class LiveFeelMetricsTests(unittest.TestCase):
    def test_live_prodready_c_001_feel_ok_but_semantic_fail(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-prodready-c-001")
        if not session_dir.exists():
            self.skipTest("missing live session dir")
        self.assertEqual(compute_feel_verdict(session_dir), "fail_reply_after_close")
        self.assertEqual(compute_semantic_integrity_verdict(session_dir), "fail_hallucinated_delivery_detail")
        self.assertEqual(compute_first_turn_retry_burn_verdict(session_dir), "degraded_first_turn_retry_burn")

    def test_live_prodready_b_002_semantic_fail(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-prodready-b-002")
        if not session_dir.exists():
            self.skipTest("missing live session dir")
        self.assertEqual(compute_feel_verdict(session_dir), "ok")
        self.assertEqual(compute_semantic_integrity_verdict(session_dir), "fail_hallucinated_delivery_detail")
        self.assertEqual(compute_first_turn_retry_burn_verdict(session_dir), "ok")
        self.assertEqual(compute_replay_order_verdict(session_dir), "ok")

    def test_live_test_012_silence_fail(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-test-012")
        if not session_dir.exists():
            self.skipTest("missing live session dir")
        self.assertEqual(compute_silence_verdict(session_dir), "silence_after_stt")
        self.assertEqual(compute_feel_verdict(session_dir), "fail_silence")
        self.assertEqual(compute_semantic_integrity_verdict(session_dir), "ok")
        self.assertEqual(compute_first_turn_retry_burn_verdict(session_dir), "ok")

    def test_live_prodready_d_001_marks_first_turn_retry_burn(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-prodready-d-001")
        if not session_dir.exists():
            self.skipTest("missing live session dir")
        self.assertEqual(compute_first_turn_retry_burn_verdict(session_dir), "degraded_first_turn_retry_burn")

    def test_live_prodready_e_001_marks_stale_replay_order_fail(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-prodready-e-001")
        if not session_dir.exists():
            self.skipTest("missing live session dir")
        self.assertEqual(compute_replay_order_verdict(session_dir), "fail_stale_replay_order")

    def test_live_script_s1_002_marks_reply_after_close_fail(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-script-s1-002")
        if not session_dir.exists():
            self.skipTest("missing live session dir")
        self.assertEqual(compute_feel_verdict(session_dir), "fail_reply_after_close")


class LiveFeelAckAnnoyanceUnitTests(unittest.TestCase):
    def test_ack_annoyance_ok_when_no_events(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-state.json").write_text(json.dumps({"language": "uk"}), encoding="utf-8")
            (session_dir / "ingest-timeline.jsonl").write_text("", encoding="utf-8")
            self.assertEqual(compute_ack_annoyance_verdict(session_dir), "ok")


class SurviveLiveHarnessUnitTests(unittest.TestCase):
    def _write_wav(self, path: Path, *, duration_seconds: float, frame_rate: int = 8000) -> None:
        frames = int(max(duration_seconds, 0.0) * frame_rate)
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(frame_rate)
            wav_file.writeframes(b"\x00\x00" * frames)

    def test_live_harness_fails_on_truncated_assistant_reply(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            runtime = {
                "call_closed_at": 30.0,
                "turns": {
                    "1": {
                        "turn_index": 1,
                        "segment_policy_accepted_at": 1.0,
                        "assistant_audible_start_est_at": 1.0,
                        "session_reply_done_at": 0.8,
                    },
                    "2": {
                        "turn_index": 2,
                        "segment_policy_accepted_at": 3.0,
                        "assistant_audible_start_est_at": 4.0,
                        "session_reply_done_at": 3.8,
                    },
                },
            }
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            wav1 = session_dir / "media" / "assistant-turn-01.wav"
            wav2 = session_dir / "media" / "assistant-turn-02.wav"
            self._write_wav(wav1, duration_seconds=5.0)
            self._write_wav(wav2, duration_seconds=1.0)
            events = [
                {"ts": 0.9, "event_type": "wav_ready", "assistant_wav_path": str(wav1), "turn_index": 1},
                {"ts": 1.0, "event_type": "assistant_audible_start_est", "turn_index": 1},
                {"ts": 3.9, "event_type": "wav_ready", "assistant_wav_path": str(wav2), "turn_index": 2},
                {"ts": 4.0, "event_type": "assistant_audible_start_est", "turn_index": 2},
            ]
            (session_dir / "runtime-audio-delivery.jsonl").write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_truncated_assistant_reply")
            self.assertIn("fail_truncated_assistant_reply", report.get("failure_details", {}))
            self.assertIsNotNone(report.get("truncation_detail"))

    def test_live_harness_fails_on_postomat_capture(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            worker_turns = [
                {
                    "turn_index": 1,
                    "audio_dump": "rtp-0005-decode.wav",
                    "transcript": "поштомат 64 268",
                    "assistant_reply": "Добре.",
                    "suggested_action": "ask_delivery",
                }
            ]
            (session_dir / "worker-turns.jsonl").write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in worker_turns) + "\n",
                encoding="utf-8",
            )
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            runtime = {
                "call_closed_at": 30.0,
                "turns": {
                    "1": {
                        "turn_index": 1,
                        "segment_policy_accepted_at": 1.0,
                        "assistant_audible_start_est_at": 1.2,
                        "session_reply_done_at": 1.0,
                    }
                },
            }
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_postomat_capture")
            self.assertIn("fail_postomat_capture", report.get("failure_details", {}))

    def test_live_harness_fails_on_dead_end_without_reprompt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            journal = [{"ts": 5.0, "token": "rtp-0010-decode.wav", "status": "validation_failed"}]
            (session_dir / "segment-journal.jsonl").write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in journal) + "\n",
                encoding="utf-8",
            )
            runtime = {
                "call_closed_at": 20.0,
                "turns": {
                    "1": {
                        "turn_index": 1,
                        "segment_policy_accepted_at": 1.0,
                        "assistant_audible_start_est_at": 2.0,
                        "session_reply_done_at": 1.8,
                    }
                },
            }
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_dead_end_without_reprompt")

    def test_live_harness_fails_on_accept_after_call_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            runtime = {
                "call_closed_at": 10.0,
                "turns": {
                    "1": {
                        "turn_index": 1,
                        "segment_policy_accepted_at": 10.5,
                    }
                },
            }
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_reply_after_close")
            details = report.get("failure_details", {}).get("fail_reply_after_close") or {}
            self.assertGreaterEqual(len(details.get("late_accepted_turns") or []), 1)

    def test_live_harness_fails_on_audible_after_call_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            runtime = {
                "call_closed_at": 10.0,
                "turns": {
                    "1": {
                        "turn_index": 1,
                        "segment_policy_accepted_at": 1.0,
                        "assistant_audible_start_est_at": 10.25,
                    }
                },
            }
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report["verdict"], "fail_reply_after_close")
            details = report.get("failure_details", {}).get("fail_reply_after_close") or {}
            self.assertGreaterEqual(len(details.get("late_audible_turns") or []), 1)

    def test_live_harness_s2_signals(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "sip-gc-s2-unit-001"
            session_dir = Path(temp_dir) / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            runtime = {
                "call_closed_at": 30.0,
                "turns": {
                    "1": {
                        "turn_index": 1,
                        "segment_policy_accepted_at": 1.0,
                        "assistant_audible_start_est_at": 1.2,
                        "session_reply_done_at": 1.0,
                    }
                },
            }
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.jsonl").write_text("", encoding="utf-8")

            order_id = "order-s2-unit-001"
            bridge_dir = Path("/root/project/data/binotel_sip_bridge_sessions")
            convo_dir = Path("/root/project/data/conversation_logs")
            bridge_dir.mkdir(parents=True, exist_ok=True)
            convo_dir.mkdir(parents=True, exist_ok=True)
            bridge_path = bridge_dir / f"{session_id}.json"
            convo_path = convo_dir / f"{order_id}.jsonl"

            try:
                bridge_path.write_text(
                    json.dumps(
                        {
                            "order_id": order_id,
                            "conversation_state": {
                                "order_id": order_id,
                                "stage": "closing",
                                "order_confirmed": True,
                                "delivery_confirmed": True,
                                "delivery_method": "ukrposhta",
                                "delivery_city": "Велика Березовиця",
                                "delivery_address": "Тернопільська область, смт Велика Березовиця, вулиця Шевченка, будинок 14, квартира 6",
                                "upsell_offered": True,
                                "upsell_accepted": True,
                                "selected_variant": "pro",
                                "bounded_llm_fallback_last_used_transcript_len": 10,
                                "bounded_llm_fallback_last_bucket": "upsell",
                                "transcript": [
                                    "assistant: тест",
                                    "user: А приблизно за скільки днів дійде?",
                                    "assistant: Зазвичай 2-4 дні.",
                                    "user: А якби ви брали для щоденного користування, що порадите без зайвої переплати?",
                                    "assistant: Пораджу коротко…",
                                    "user: Добре, тоді давайте покращену версію.",
                                    "assistant: Чудово.",
                                ],
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                records = [
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "А приблизно за скільки днів дійде?", "state": {"stage": "upsell"}},
                        "response": {"suggested_action": "offer_upsell", "state": {"stage": "upsell", "bounded_llm_fallback_last_used_transcript_len": -1}},
                    },
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "А якби ви брали для щоденного користування, що порадите без зайвої переплати?", "state": {"stage": "upsell"}},
                        "response": {"suggested_action": "explain_upsell_short", "state": {"stage": "upsell", "bounded_llm_fallback_last_used_transcript_len": 10, "bounded_llm_fallback_last_bucket": "upsell"}},
                    },
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "Добре, тоді давайте покращену версію.", "state": {"stage": "upsell"}},
                        "response": {"suggested_action": "accept_upsell", "state": {"stage": "closing", "bounded_llm_fallback_last_used_transcript_len": 10, "bounded_llm_fallback_last_bucket": "upsell"}},
                    },
                ]
                convo_path.write_text(
                    "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
                    encoding="utf-8",
                )
                report = build_live_harness_report(session_dir)
                s2 = report["failure_details"]["scenario_s2"]
                self.assertTrue(s2["detected"])
                self.assertTrue(s2["ukrposhta_address_captured"])
                self.assertTrue(s2["upsell_stage_reached"])
                self.assertTrue(s2["bounded_fallback_used_once"])
                self.assertTrue(s2["upsell_accepted"])
                self.assertTrue(s2["service_question_survived"])
            finally:
                if bridge_path.exists():
                    bridge_path.unlink()
                if convo_path.exists():
                    convo_path.unlink()

    def test_live_harness_s2_fallback_not_reached_when_upsell_not_reached(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "sip-gc-s2-unit-002"
            session_dir = Path(temp_dir) / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            (session_dir / "runtime-audio-delivery.jsonl").write_text("", encoding="utf-8")
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps({"call_closed_at": 30.0, "turns": {}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            order_id = "order-s2-unit-002"
            bridge_dir = Path("/root/project/data/binotel_sip_bridge_sessions")
            bridge_dir.mkdir(parents=True, exist_ok=True)
            bridge_path = bridge_dir / f"{session_id}.json"
            try:
                bridge_path.write_text(
                    json.dumps(
                        {
                            "order_id": order_id,
                            "conversation_state": {
                                "order_id": order_id,
                                "stage": "delivery",
                                "order_confirmed": True,
                                "delivery_confirmed": True,
                                "delivery_method": "ukrposhta",
                                "delivery_city": "Велика Березовиця",
                                "delivery_address": "Тернопільська область, смт Велика Березовиця, вулиця Шевченка, будинок 14, квартира 6",
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                report = build_live_harness_report(session_dir)
                self.assertEqual(report.get("verdict"), "fail_s2_fallback_not_reached")
                self.assertEqual(report.get("checks", {}).get("scenario_s2"), "fail_s2_fallback_not_reached")
                s2 = report.get("failure_details", {}).get("scenario_s2") or {}
                self.assertTrue(s2.get("detected"))
                self.assertFalse(s2.get("upsell_stage_reached"))
            finally:
                if bridge_path.exists():
                    bridge_path.unlink()

    def test_live_harness_fails_when_ukrposhta_turn_transcribed_but_not_accepted_before_call_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "sip-gc-s2-unit-003"
            session_dir = Path(temp_dir) / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            runtime = {"call_closed_at": 10.0, "turns": {"1": {"turn_index": 1}}}
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(runtime, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.jsonl").write_text("", encoding="utf-8")
            journal = [
                {"ts": 1.0, "token": "tok-1", "status": "transcribed", "transcript": "Так.", "audio_dump": "rtp-0001-decode.wav"},
                {"ts": 1.4, "token": "tok-1", "status": "accepted", "transcript": "Так.", "audio_dump": "rtp-0001-decode.wav"},
                {"ts": 2.0, "token": "tok-2", "status": "transcribed", "transcript": "Укрпошта.", "audio_dump": "rtp-0002-decode.wav"},
            ]
            (session_dir / "segment-journal.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in journal) + "\n",
                encoding="utf-8",
            )

            order_id = "order-s2-unit-003"
            bridge_dir = Path("/root/project/data/binotel_sip_bridge_sessions")
            bridge_dir.mkdir(parents=True, exist_ok=True)
            bridge_path = bridge_dir / f"{session_id}.json"
            try:
                bridge_path.write_text(
                    json.dumps(
                        {
                            "order_id": order_id,
                            "conversation_state": {
                                "order_id": order_id,
                                "stage": "delivery",
                                "delivery_method": "",
                                "transcript": [
                                    "assistant: тест",
                                    "user: Так.",
                                    "assistant: Яка доставка?",
                                    "user: Укрпошта.",
                                ],
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                report = build_live_harness_report(session_dir)
                self.assertEqual(report.get("verdict"), "fail_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed")
                details = report.get("failure_details", {}).get(
                    "fail_s2_delivery_method_turn_transcribed_not_accepted_before_call_closed"
                )
                self.assertIsInstance(details, dict)
                self.assertEqual(details.get("reason"), "delivery_method_transcribed_but_not_accepted_before_call_closed")
            finally:
                if bridge_path.exists():
                    bridge_path.unlink()

    def test_live_harness_fails_post_fallback_recovery_when_accept_not_recognized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "sip-gc-post-fallback-unit-001"
            session_dir = Path(temp_dir) / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            (session_dir / "runtime-audio-delivery.jsonl").write_text("", encoding="utf-8")
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "call_closed_at": 30.0,
                        "turns": {"1": {"turn_index": 1, "segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            order_id = "order-post-fallback-unit-001"
            bridge_dir = Path("/root/project/data/binotel_sip_bridge_sessions")
            convo_dir = Path("/root/project/data/conversation_logs")
            bridge_dir.mkdir(parents=True, exist_ok=True)
            convo_dir.mkdir(parents=True, exist_ok=True)
            bridge_path = bridge_dir / f"{session_id}.json"
            convo_path = convo_dir / f"{order_id}.jsonl"

            try:
                bridge_path.write_text(
                    json.dumps({"order_id": order_id, "conversation_state": {}}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                records = [
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "Так.", "state": {"stage": "order_confirmation", "order_confirmed": False, "transcript": []}},
                        "response": {"suggested_action": "confirm_order", "state": {"stage": "order_confirmation"}},
                    },
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "А що краще взяти?", "state": {"stage": "upsell"}},
                        "response": {
                            "suggested_action": "explain_upsell_short",
                            "state": {"stage": "upsell", "bounded_llm_fallback_last_used_transcript_len": 10, "bounded_llm_fallback_last_bucket": "upsell"},
                        },
                    },
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "Добре, тоді давайте покращену версію.", "state": {"stage": "upsell"}},
                        "response": {"suggested_action": "explain_upsell_short", "state": {"stage": "upsell"}},
                    },
                ]
                convo_path.write_text(
                    "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
                    encoding="utf-8",
                )
                report = build_live_harness_report(session_dir)
                self.assertEqual(report.get("verdict"), "fail_post_fallback_recovery")
                self.assertIn("fail_post_fallback_recovery", report.get("failure_details", {}))
            finally:
                if bridge_path.exists():
                    bridge_path.unlink()
                if convo_path.exists():
                    convo_path.unlink()

    def test_live_harness_post_fallback_recovery_ok_when_accept_recognized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "sip-gc-post-fallback-unit-002"
            session_dir = Path(temp_dir) / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "worker-turns.jsonl").write_text("", encoding="utf-8")
            (session_dir / "segment-journal.jsonl").write_text("", encoding="utf-8")
            (session_dir / "runtime-audio-delivery.jsonl").write_text("", encoding="utf-8")
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "call_closed_at": 30.0,
                        "turns": {"1": {"turn_index": 1, "segment_policy_accepted_at": 1.0, "assistant_audible_start_est_at": 1.2}},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            order_id = "order-post-fallback-unit-002"
            bridge_dir = Path("/root/project/data/binotel_sip_bridge_sessions")
            convo_dir = Path("/root/project/data/conversation_logs")
            bridge_dir.mkdir(parents=True, exist_ok=True)
            convo_dir.mkdir(parents=True, exist_ok=True)
            bridge_path = bridge_dir / f"{session_id}.json"
            convo_path = convo_dir / f"{order_id}.jsonl"

            try:
                bridge_path.write_text(
                    json.dumps({"order_id": order_id, "conversation_state": {}}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                records = [
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "Так.", "state": {"stage": "order_confirmation", "order_confirmed": False, "transcript": []}},
                        "response": {"suggested_action": "confirm_order", "state": {"stage": "order_confirmation"}},
                    },
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "А що краще взяти?", "state": {"stage": "upsell"}},
                        "response": {
                            "suggested_action": "explain_upsell_short",
                            "state": {"stage": "upsell", "bounded_llm_fallback_last_used_transcript_len": 10, "bounded_llm_fallback_last_bucket": "upsell"},
                        },
                    },
                    {
                        "event": "conversation_reply",
                        "request": {"user_message": "Добре, тоді давайте покращену версію.", "state": {"stage": "upsell"}},
                        "response": {"suggested_action": "accept_upsell", "state": {"stage": "closing"}},
                    },
                ]
                convo_path.write_text(
                    "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
                    encoding="utf-8",
                )
                report = build_live_harness_report(session_dir)
                self.assertNotEqual(report.get("verdict"), "fail_post_fallback_recovery")
                self.assertEqual(report.get("checks", {}).get("post_fallback_recovery"), "ok")
            finally:
                if bridge_path.exists():
                    bridge_path.unlink()
                if convo_path.exists():
                    convo_path.unlink()

    def test_ack_annoyance_degraded_on_two_acks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-state.json").write_text(json.dumps({"language": "uk"}), encoding="utf-8")
            events = [
                {"ts": 1.0, "event": "processing_ack_published", "payload": {"text": "Зараз підкажу."}},
                {"ts": 5.0, "event": "processing_ack_published", "payload": {"text": "Зараз підкажу."}},
            ]
            (session_dir / "ingest-timeline.jsonl").write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(compute_ack_annoyance_verdict(session_dir), "degraded_ack_spam")

    def test_ack_annoyance_fail_on_three_acks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-state.json").write_text(json.dumps({"language": "uk"}), encoding="utf-8")
            events = [
                {"ts": 1.0, "event": "processing_ack_published", "payload": {"text": "Зараз підкажу."}},
                {"ts": 5.0, "event": "processing_ack_published", "payload": {"text": "Зараз підкажу."}},
                {"ts": 9.0, "event": "processing_ack_published", "payload": {"text": "Зараз підкажу."}},
            ]
            (session_dir / "ingest-timeline.jsonl").write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(compute_ack_annoyance_verdict(session_dir), "fail_ack_spam")

    def test_ack_annoyance_degraded_on_wrong_language(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-state.json").write_text(json.dumps({"language": "uk"}), encoding="utf-8")
            events = [
                {"ts": 1.0, "event": "processing_ack_published", "payload": {"text": "Секундочку, пожалуйста."}},
            ]
            (session_dir / "ingest-timeline.jsonl").write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(compute_ack_annoyance_verdict(session_dir), "degraded_wrong_language_ack")


class LiveHarnessDuplicateVerdictsUnitTests(unittest.TestCase):
    def test_survived_duplicate_delivery_confirmation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-turns.jsonl").write_text(
                "\n".join(
                    json.dumps(item, ensure_ascii=False)
                    for item in [
                        {
                            "turn_index": 1,
                            "audio_dump": "rtp-0001-decode.wav",
                            "transcript": "Поштомат 12345.",
                            "suggested_action": "review_delivery_details",
                            "assistant_reply": "Звірю доставку: поштомат 12345. Все правильно?",
                        },
                        {
                            "turn_index": 2,
                            "audio_dump": "rtp-0002-decode.wav",
                            "transcript": "Так.",
                            "suggested_action": "review_delivery_details",
                            "assistant_reply": "Звірю доставку: поштомат 12345. Все правильно?",
                        },
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "unit-dup-delivery-confirm",
                        "call_closed_at": 1000.0,
                        "turns": {
                            "1": {
                                "turn_index": 1,
                                "segment_policy_accepted_at": 10.0,
                                "session_reply_done_at": 10.0,
                                "wav_ready_at": 10.1,
                                "assistant_audible_start_est_at": 10.2,
                            },
                            "2": {
                                "turn_index": 2,
                                "segment_policy_accepted_at": 20.0,
                                "session_reply_done_at": 20.0,
                                "wav_ready_at": 20.1,
                                "assistant_audible_start_est_at": 20.2,
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report.get("verdict"), "survived_duplicate_delivery_confirmation")
            self.assertEqual(report.get("checks", {}).get("duplicate_delivery_confirmation"), "survived_duplicate_delivery_confirmation")

    def test_survived_duplicate_upsell_close(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir)
            (session_dir / "worker-turns.jsonl").write_text(
                "\n".join(
                    json.dumps(item, ensure_ascii=False)
                    for item in [
                        {
                            "turn_index": 1,
                            "audio_dump": "rtp-0001-decode.wav",
                            "transcript": "Ні, дякую.",
                            "suggested_action": "close_without_upsell",
                            "assistant_reply": "Добре, лишаємо без змін. Гарного дня.",
                        },
                        {
                            "turn_index": 2,
                            "audio_dump": "rtp-0002-decode.wav",
                            "transcript": "Дякую.",
                            "suggested_action": "close_without_upsell",
                            "assistant_reply": "Домовились, фіксую базову модель. Дякую вам.",
                        },
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "runtime-audio-delivery.json").write_text(
                json.dumps(
                    {
                        "session_id": "unit-dup-upsell-close",
                        "call_closed_at": 1000.0,
                        "turns": {
                            "1": {
                                "turn_index": 1,
                                "segment_policy_accepted_at": 10.0,
                                "session_reply_done_at": 10.0,
                                "wav_ready_at": 10.1,
                                "assistant_audible_start_est_at": 10.2,
                            },
                            "2": {
                                "turn_index": 2,
                                "segment_policy_accepted_at": 20.0,
                                "session_reply_done_at": 20.0,
                                "wav_ready_at": 20.1,
                                "assistant_audible_start_est_at": 20.2,
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            report = build_live_harness_report(session_dir)
            self.assertEqual(report.get("verdict"), "survived_duplicate_upsell_close")
            self.assertEqual(report.get("checks", {}).get("duplicate_upsell_close"), "survived_duplicate_upsell_close")


class LiveBigScenarioVerifierTests(unittest.TestCase):
    def test_big_call_scenario_verifier(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge-live-1010-proof/sip-gc-live-delivery-r7-1779913800")
        if not session_dir.exists():
            self.skipTest("missing big live session dir")
        report = build_live_harness_report(session_dir)
        if report.get("verdict") != "survived_semantic_degraded":
            self.fail(json.dumps(report, ensure_ascii=False, indent=2))
        steps = report.get("scenario_steps")
        self.assertIsInstance(steps, list)
        self.assertGreater(len(steps), 0)
        for step in steps[:5]:
            self.assertIn("turn_index", step)
            self.assertIn("suggested_action", step)
            self.assertIn("transcript", step)

    def test_big_call_upsell_state_bug_is_classified(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-big-003")
        if not session_dir.exists():
            self.skipTest("missing big upsell session dir")
        report = build_live_harness_report(session_dir)
        if report.get("verdict") != "fail_upsell_accept_after_show_prompt":
            self.fail(json.dumps(report, ensure_ascii=False, indent=2))
        failure_details = report.get("failure_details") or {}
        self.assertIn("fail_upsell_accept_after_show_prompt", failure_details)

    def test_duplicate_step_reply_can_be_survived_verdict(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-prodready-h-001")
        if not session_dir.exists():
            self.skipTest("missing duplicate-step session dir")
        report = build_live_harness_report(session_dir)
        if report.get("verdict") != "survived_duplicate_step_reply":
            self.fail(json.dumps(report, ensure_ascii=False, indent=2))
        failure_details = report.get("failure_details") or {}
        self.assertIn("survived_duplicate_step_reply", failure_details)

    def test_marks_accepted_turns_after_call_closed(self):
        session_dir = Path("/root/project/.runtime/binotel-media-bridge/sip-gc-live-big-004")
        if not session_dir.exists():
            self.skipTest("missing big call session dir")
        report = build_live_harness_report(session_dir)
        checks = report.get("checks") or {}
        self.assertEqual(checks.get("accepted_turns_after_call_closed"), "degraded")
        steps = report.get("scenario_steps") or []
        late_steps = [step for step in steps if step.get("accepted_after_call_closed")]
        self.assertGreater(len(late_steps), 0)
