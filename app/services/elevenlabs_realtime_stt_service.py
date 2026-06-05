from __future__ import annotations

import asyncio
import audioop
import base64
import io
import json
import time
import urllib.parse
import wave
from dataclasses import dataclass

from fastapi import HTTPException
import websockets

from app.config import Settings


@dataclass
class ElevenLabsRealtimeTranscriptionResult:
    transcript: str
    raw_transcript: str
    detected_language: str | None
    first_partial_latency_ms: float | None
    first_committed_latency_ms: float | None
    final_transcript_latency_ms: float | None


class ElevenLabsRealtimeSTTService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "uk",
        stage_hint: str | None = None,
    ) -> ElevenLabsRealtimeTranscriptionResult:
        result = await self._transcribe_once(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            language=language,
            stage_hint=stage_hint,
        )
        if not result.transcript:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Speech was not recognized. Please speak louder, closer to the microphone, "
                    "and mention city / branch in one short phrase."
                ),
            )
        return result

    async def transcribe_best_effort(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "uk",
        stage_hint: str | None = None,
    ) -> ElevenLabsRealtimeTranscriptionResult:
        return await self._transcribe_once(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            language=language,
            stage_hint=stage_hint,
        )

    async def _transcribe_once(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str,
        stage_hint: str | None,
    ) -> ElevenLabsRealtimeTranscriptionResult:
        if not self.settings.elevenlabs_api_key:
            raise HTTPException(status_code=400, detail="ELEVENLABS_API_KEY is not configured")
        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Audio file is empty")
        raw_pcm, sample_rate = self._read_audio_as_pcm16(audio_bytes=audio_bytes, mime_type=mime_type)
        if len(raw_pcm) < 256:
            raise HTTPException(
                status_code=422,
                detail="Recording is too short or empty. Please speak for 1-2 seconds and try again.",
            )
        raw_pcm, sample_rate = self._ensure_min_duration(raw_pcm, sample_rate)
        query = urllib.parse.urlencode(
            {
                "model_id": self.settings.elevenlabs_stt_model,
                "include_timestamps": "true",
                "include_language_detection": "true",
                "audio_format": "pcm_16000",
                "language_code": self._normalize_language(language),
            }
        )
        websocket_url = f"{self.settings.elevenlabs_stt_realtime_url}?{query}"
        chunk_size = int(sample_rate * 2 * (self.settings.elevenlabs_stt_chunk_ms / 1000.0))

        started_at = time.perf_counter()
        partial_events: list[dict[str, object]] = []
        committed_events: list[dict[str, object]] = []
        detected_language: str | None = None
        first_partial_at: float | None = None
        first_committed_at: float | None = None
        error_payload: dict[str, object] | None = None

        async with websockets.connect(
            websocket_url,
            additional_headers={"xi-api-key": self.settings.elevenlabs_api_key},
            max_size=10_000_000,
        ) as websocket:
            async def receiver() -> None:
                nonlocal first_partial_at, first_committed_at, error_payload, detected_language
                while True:
                    try:
                        message = await websocket.recv()
                    except websockets.ConnectionClosed:
                        break
                    now = time.perf_counter()
                    payload = json.loads(message)
                    message_type = str(payload.get("message_type") or "")
                    if message_type == "partial_transcript":
                        if first_partial_at is None:
                            first_partial_at = now
                        partial_events.append(payload)
                    elif message_type in {"committed_transcript", "committed_transcript_with_timestamps"}:
                        if first_committed_at is None:
                            first_committed_at = now
                        committed_events.append(payload)
                        detected_language = self._resolve_detected_language(
                            payload.get("language_code"),
                            fallback_language=language,
                        )
                    elif message_type == "error":
                        error_payload = payload
                        break

            receiver_task = asyncio.create_task(receiver())
            try:
                previous_text = self._build_previous_text(stage_hint)
                for offset in range(0, len(raw_pcm), chunk_size):
                    chunk = raw_pcm[offset : offset + chunk_size]
                    if not chunk:
                        continue
                    payload: dict[str, object] = {
                        "message_type": "input_audio_chunk",
                        "audio_base_64": base64.b64encode(chunk).decode("ascii"),
                        "sample_rate": sample_rate,
                    }
                    if offset == 0 and previous_text:
                        payload["previous_text"] = previous_text
                    await websocket.send(json.dumps(payload))
                    if self.settings.elevenlabs_stt_pace > 0:
                        await asyncio.sleep((self.settings.elevenlabs_stt_chunk_ms / 1000.0) / self.settings.elevenlabs_stt_pace)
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
                deadline = time.perf_counter() + self.settings.elevenlabs_stt_max_wait_seconds
                while time.perf_counter() < deadline:
                    if error_payload is not None:
                        break
                    if first_committed_at is not None and (time.perf_counter() - first_committed_at) > 0.5:
                        break
                    await asyncio.sleep(0.05)
            finally:
                await websocket.close()
                await receiver_task

        if error_payload is not None:
            detail = str(error_payload.get("error") or error_payload.get("detail") or error_payload)
            raise HTTPException(status_code=502, detail=detail)

        final_committed_text = str(committed_events[-1].get("text") or "").strip() if committed_events else ""
        final_partial_text = str(partial_events[-1].get("text") or "").strip() if partial_events else ""
        final_transcript = final_committed_text or final_partial_text
        final_transcript_at = first_committed_at or first_partial_at
        return ElevenLabsRealtimeTranscriptionResult(
            transcript=final_transcript,
            raw_transcript=final_transcript,
            detected_language=detected_language or self._normalize_language(language),
            first_partial_latency_ms=round((first_partial_at - started_at) * 1000, 1) if first_partial_at else None,
            first_committed_latency_ms=round((first_committed_at - started_at) * 1000, 1)
            if first_committed_at
            else None,
            final_transcript_latency_ms=round((final_transcript_at - started_at) * 1000, 1)
            if final_transcript_at
            else None,
        )

    def _read_audio_as_pcm16(self, *, audio_bytes: bytes, mime_type: str) -> tuple[bytes, int]:
        normalized_mime = str(mime_type or "").lower().strip()
        if "wav" not in normalized_mime and "wave" not in normalized_mime:
            raise HTTPException(
                status_code=400,
                detail="ElevenLabs realtime STT currently supports WAV input only in the SIP runtime path.",
            )
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as wav_file:
                channels = wav_file.getnchannels()
                sample_width = wav_file.getsampwidth()
                sample_rate = wav_file.getframerate()
                frame_count = wav_file.getnframes()
                raw_frames = wav_file.readframes(frame_count)
        except wave.Error as exc:
            raise HTTPException(status_code=400, detail=f"Invalid WAV payload: {exc}") from exc
        if channels > 1:
            raw_frames = audioop.tomono(raw_frames, sample_width, 0.5, 0.5)
            channels = 1
        if sample_width != 2:
            raw_frames = audioop.lin2lin(raw_frames, sample_width, 2)
            sample_width = 2
        if sample_rate != 16000:
            raw_frames, _ = audioop.ratecv(raw_frames, sample_width, channels, sample_rate, 16000, None)
            sample_rate = 16000
        return raw_frames, sample_rate

    def _ensure_min_duration(self, raw_pcm: bytes, sample_rate: int) -> tuple[bytes, int]:
        min_bytes = int(self.settings.elevenlabs_stt_min_stream_seconds * sample_rate) * 2
        if len(raw_pcm) < min_bytes:
            raw_pcm += b"\x00" * (min_bytes - len(raw_pcm))
        return raw_pcm, sample_rate

    def _build_previous_text(self, stage_hint: str | None) -> str | None:
        normalized_stage = str(stage_hint or "").strip().lower()
        if normalized_stage in {"order_confirmation", "clarify_order"}:
            return "order confirmation short yes/no answer"
        if normalized_stage in {"delivery", "delivery_capture", "review_delivery_details"}:
            return "delivery details with city branch or address"
        return None

    def _normalize_language(self, language: str | None) -> str:
        normalized = str(language or "").strip().lower()
        return normalized if normalized in {"uk", "ru"} else "uk"

    def _resolve_detected_language(self, detected_language: object, fallback_language: str) -> str:
        normalized = str(detected_language or "").strip().lower()
        if normalized in {"uk", "ru"}:
            return normalized
        return self._normalize_language(fallback_language)
