from __future__ import annotations

import argparse
import asyncio
import audioop
import base64
import json
import os
import time
import urllib.parse
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import websockets


DEFAULT_RUNTIME_ROOT = Path(".runtime")
DEFAULT_OUTPUT_ROOT = Path(".runtime/elevenlabs-realtime-stt-poc")
REALTIME_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
REALTIME_MODEL = "scribe_v2_realtime"
DEFAULT_MIN_STREAM_SECONDS = 2.2
DEFAULT_CHUNK_MS = 200


@dataclass
class CandidateCase:
    session_dir: str
    audio_path: str
    expected_transcript: str
    stage: str
    language: str
    source_kind: str
    audio_dump: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone ElevenLabs realtime STT POC on archived WAV artifacts.")
    parser.add_argument("--runtime-root", type=Path, default=DEFAULT_RUNTIME_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--chunk-ms", type=int, default=DEFAULT_CHUNK_MS)
    parser.add_argument("--min-stream-seconds", type=float, default=DEFAULT_MIN_STREAM_SECONDS)
    parser.add_argument("--pace", type=float, default=1.0, help="1.0 = realtime pacing, 0 = firehose.")
    parser.add_argument("--language", default=None, help="Override language_code sent to ElevenLabs.")
    parser.add_argument("--case-filter", default=None, help="Only include session dirs containing this substring.")
    parser.add_argument("--max-wait-seconds", type=float, default=8.0)
    return parser.parse_args()


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _discover_candidate_cases(runtime_root: Path, limit: int, case_filter: str | None) -> list[CandidateCase]:
    candidates: list[CandidateCase] = []
    for bootstrap_path in sorted(runtime_root.glob("**/session-bootstrap.json")):
        session_dir = bootstrap_path.parent
        if case_filter and case_filter not in str(session_dir):
            continue
        try:
            bootstrap = _load_json(bootstrap_path)
        except Exception:
            continue
        bootstrap_payload = bootstrap.get("bootstrap") if isinstance(bootstrap.get("bootstrap"), dict) else bootstrap
        state = ((bootstrap_payload.get("conversation_start") or {}).get("state") or {})
        if str(state.get("stage") or "").strip() != "order_confirmation":
            continue
        worker_turns_path = session_dir / "worker-turns.jsonl"
        worker_turns = _load_jsonl(worker_turns_path)
        turn_one = next((item for item in worker_turns if int(item.get("turn_index") or 0) == 1), None)
        if not turn_one:
            continue
        audio_dump = str(turn_one.get("audio_dump") or "").strip()
        if not audio_dump:
            continue
        audio_path = session_dir / "baresip-dumps" / audio_dump
        if not audio_path.exists():
            continue
        expected_transcript = str(turn_one.get("transcript") or "").strip()
        lowered_expected = expected_transcript.lower()
        if not expected_transcript:
            continue
        if len(expected_transcript) > 48:
            continue
        if "доброго дня" in lowered_expected or "интернет-магазин" in lowered_expected or "інтернет-магазин" in lowered_expected:
            continue
        language = str(state.get("language") or "uk").strip().lower() or "uk"
        source_kind = "replay" if "replay" in str(session_dir).lower() else "live"
        candidates.append(
            CandidateCase(
                session_dir=str(session_dir),
                audio_path=str(audio_path),
                expected_transcript=expected_transcript,
                stage="order_confirmation",
                language=language,
                source_kind=source_kind,
                audio_dump=audio_dump,
            )
        )
        if len(candidates) >= limit:
            break
    return candidates


def _read_wav_as_pcm16(audio_path: Path, target_rate: int = 16000, min_stream_seconds: float = DEFAULT_MIN_STREAM_SECONDS) -> tuple[bytes, int, dict[str, Any]]:
    with wave.open(str(audio_path), "rb") as wav_file:
        channels = wav_file.getnchannels()
        sample_width = wav_file.getsampwidth()
        sample_rate = wav_file.getframerate()
        original_sample_rate = sample_rate
        frame_count = wav_file.getnframes()
        raw_frames = wav_file.readframes(frame_count)

    if channels > 1:
        raw_frames = audioop.tomono(raw_frames, sample_width, 0.5, 0.5)
        channels = 1
    if sample_width != 2:
        raw_frames = audioop.lin2lin(raw_frames, sample_width, 2)
        sample_width = 2
    if sample_rate != target_rate:
        raw_frames, _ = audioop.ratecv(raw_frames, sample_width, channels, sample_rate, target_rate, None)
        sample_rate = target_rate

    min_bytes = int(min_stream_seconds * sample_rate) * sample_width * channels
    if len(raw_frames) < min_bytes:
        raw_frames += b"\x00" * (min_bytes - len(raw_frames))

    metadata = {
        "original_sample_rate": original_sample_rate,
        "target_sample_rate": target_rate,
        "sample_width": sample_width,
        "channels": channels,
        "padded_duration_seconds": round(len(raw_frames) / (sample_rate * sample_width * channels), 3),
        "original_frame_count": frame_count,
    }
    return raw_frames, sample_rate, metadata


async def _run_realtime_case(
    *,
    api_key: str,
    case: CandidateCase,
    output_dir: Path,
    language_override: str | None,
    chunk_ms: int,
    min_stream_seconds: float,
    pace: float,
    max_wait_seconds: float,
) -> dict[str, Any]:
    raw_pcm, sample_rate, audio_meta = _read_wav_as_pcm16(
        Path(case.audio_path),
        target_rate=16000,
        min_stream_seconds=min_stream_seconds,
    )
    chunk_size = int(sample_rate * 2 * (chunk_ms / 1000.0))
    output_dir.mkdir(parents=True, exist_ok=True)

    query = urllib.parse.urlencode(
        {
            "model_id": REALTIME_MODEL,
            "include_timestamps": "true",
            "include_language_detection": "true",
            "audio_format": "pcm_16000",
            "language_code": (language_override or case.language),
        }
    )
    websocket_url = f"{REALTIME_URL}?{query}"
    partial_events: list[dict[str, Any]] = []
    committed_events: list[dict[str, Any]] = []
    all_events: list[dict[str, Any]] = []

    started_at = time.perf_counter()
    first_partial_at: float | None = None
    first_committed_at: float | None = None
    session_started_at: float | None = None
    session_id: str | None = None
    error_payload: dict[str, Any] | None = None

    async with websockets.connect(
        websocket_url,
        additional_headers={"xi-api-key": api_key},
        max_size=10_000_000,
    ) as websocket:
        async def receiver() -> None:
            nonlocal first_partial_at, first_committed_at, session_started_at, session_id, error_payload
            while True:
                try:
                    message = await websocket.recv()
                except websockets.ConnectionClosed:
                    break
                now = time.perf_counter()
                payload = json.loads(message)
                payload["_received_after_ms"] = round((now - started_at) * 1000, 1)
                all_events.append(payload)
                message_type = str(payload.get("message_type") or "")
                if message_type == "session_started":
                    session_started_at = now
                    session_id = str(payload.get("session_id") or "")
                elif message_type == "partial_transcript":
                    if first_partial_at is None:
                        first_partial_at = now
                    partial_events.append(payload)
                elif message_type in {"committed_transcript", "committed_transcript_with_timestamps"}:
                    if first_committed_at is None:
                        first_committed_at = now
                    committed_events.append(payload)
                elif message_type == "error":
                    error_payload = payload
                    break

        receiver_task = asyncio.create_task(receiver())
        try:
            previous_text = "order confirmation short yes/no answer"
            for offset in range(0, len(raw_pcm), chunk_size):
                chunk = raw_pcm[offset : offset + chunk_size]
                if not chunk:
                    continue
                payload: dict[str, Any] = {
                    "message_type": "input_audio_chunk",
                    "audio_base_64": base64.b64encode(chunk).decode("ascii"),
                    "sample_rate": sample_rate,
                }
                if offset == 0:
                    payload["previous_text"] = previous_text
                await websocket.send(json.dumps(payload))
                if pace > 0:
                    await asyncio.sleep((chunk_ms / 1000.0) / pace)

            await websocket.send(
                json.dumps(
                    {
                        "message_type": "input_audio_chunk",
                        "audio_base_64": "",
                        "sample_rate": sample_rate,
                        "commit": True,
                    }
                )
            )
            commit_sent_at = time.perf_counter()
            deadline = commit_sent_at + max_wait_seconds
            while time.perf_counter() < deadline:
                if error_payload is not None:
                    break
                if first_committed_at is not None and (time.perf_counter() - first_committed_at) > 0.5:
                    break
                await asyncio.sleep(0.1)
        finally:
            await websocket.close()
            await receiver_task

    partial_path = output_dir / "partial_events.jsonl"
    committed_path = output_dir / "committed_events.jsonl"
    all_events_path = output_dir / "all_events.jsonl"
    partial_path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in partial_events), encoding="utf-8")
    committed_path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in committed_events), encoding="utf-8")
    all_events_path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in all_events), encoding="utf-8")

    summary = {
        "case": asdict(case),
        "session_id": session_id,
        "partial_count": len(partial_events),
        "committed_count": len(committed_events),
        "first_partial_latency_ms": round((first_partial_at - started_at) * 1000, 1) if first_partial_at else None,
        "first_committed_latency_ms": round((first_committed_at - started_at) * 1000, 1) if first_committed_at else None,
        "session_started_latency_ms": round((session_started_at - started_at) * 1000, 1) if session_started_at else None,
        "final_partial_text": partial_events[-1].get("text") if partial_events else None,
        "final_committed_text": committed_events[-1].get("text") if committed_events else None,
        "error": error_payload,
        "audio": audio_meta,
        "chunk_ms": chunk_ms,
        "pace": pace,
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


async def _async_main(args: argparse.Namespace) -> int:
    api_key = os.getenv("ELEVENLABS_API_KEY")
    if not api_key:
        raise SystemExit("ELEVENLABS_API_KEY is not configured")

    candidates = _discover_candidate_cases(args.runtime_root, args.limit, args.case_filter)
    if not candidates:
        raise SystemExit("No order_confirmation first-turn candidates found")

    run_dir = args.output_root / f"run-{int(time.time())}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "cases.json").write_text(
        json.dumps([asdict(case) for case in candidates], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    summaries: list[dict[str, Any]] = []
    for index, case in enumerate(candidates, start=1):
        case_dir = run_dir / f"{index:02d}-{Path(case.session_dir).name}"
        print(f"[{index}/{len(candidates)}] {case.audio_dump} :: {case.session_dir}")
        summary = await _run_realtime_case(
            api_key=api_key,
            case=case,
            output_dir=case_dir,
            language_override=args.language,
            chunk_ms=args.chunk_ms,
            min_stream_seconds=args.min_stream_seconds,
            pace=args.pace,
            max_wait_seconds=args.max_wait_seconds,
        )
        summaries.append(summary)
        print(
            json.dumps(
                {
                    "session": Path(case.session_dir).name,
                    "expected": case.expected_transcript,
                    "partial_count": summary["partial_count"],
                    "committed_count": summary["committed_count"],
                    "final_committed_text": summary["final_committed_text"],
                    "first_committed_latency_ms": summary["first_committed_latency_ms"],
                    "error": summary["error"],
                },
                ensure_ascii=False,
            )
        )

    (run_dir / "results.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in summaries),
        encoding="utf-8",
    )
    aggregate = {
        "case_count": len(summaries),
        "successful_commits": sum(1 for item in summaries if item.get("committed_count")),
        "with_partial": sum(1 for item in summaries if item.get("partial_count")),
        "avg_first_partial_latency_ms": _avg([item.get("first_partial_latency_ms") for item in summaries]),
        "avg_first_committed_latency_ms": _avg([item.get("first_committed_latency_ms") for item in summaries]),
        "run_dir": str(run_dir),
    }
    (run_dir / "aggregate.json").write_text(json.dumps(aggregate, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(aggregate, ensure_ascii=False, indent=2))
    return 0


def _avg(values: list[Any]) -> float | None:
    filtered = [float(item) for item in values if isinstance(item, (int, float))]
    if not filtered:
        return None
    return round(sum(filtered) / len(filtered), 1)


def main() -> int:
    args = parse_args()
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
