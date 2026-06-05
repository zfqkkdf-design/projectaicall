import json
import shutil
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import httpx
import scripts.binotel_baresip_audio_worker as audio_worker_module
from app.text_normalizer import validate_transcript_text

from scripts.binotel_baresip_audio_worker import (
    maybe_rescue_first_turn_confirmation_ambiguity,
    process_audio_dump,
    resolve_confirmation_ambiguity_head_windows,
    resolve_stage_hint,
    resolve_stage_hint_for_transcribe,
    resolve_worker_stage_mode,
    resolve_short_first_turn_min_seconds,
    run_worker_loop,
)


class _FakeHttpClient:
    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeBackendAudioWorkerClient:
    def __init__(self, api_client) -> None:
        self.api_client = api_client

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Так, актуально", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        return {
            "session_id": session_id,
            "suggested_action": "confirm_order",
            "reply": "Підкажіть, будь ласка, місто і відділення.",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }

    def synthesize(self, *, text: str, language: str, voice_id: str | None, voice_profile: str | None = None):
        return b"fake-mp3-response"


class _FakeBackendAudioWorkerClientSlowFinalTts(_FakeBackendAudioWorkerClient):
    def synthesize(self, *, text: str, language: str, voice_id: str | None, voice_profile: str | None = None):
        if str(text or "").startswith("Підкажіть"):
            time.sleep(1.0)
        return super().synthesize(text=text, language=language, voice_id=voice_id, voice_profile=voice_profile)


class _FakeBackendAudioWorkerClientRuReply(_FakeBackendAudioWorkerClientSlowFinalTts):
    def session_reply(self, *, session_id: str, user_message: str):
        payload = super().session_reply(session_id=session_id, user_message=user_message)
        payload["language"] = "ru"
        return payload


class _FakeBackendAudioWorkerClient422(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        response = httpx.Response(422, request=request, json={"detail": "Speech was not recognized."})
        raise httpx.HTTPStatusError("422", request=request, response=response)


class _FakeBackendAudioWorkerClient422Noise(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        response = httpx.Response(422, request=request, json={"detail": "Transcript looks like noise or backchannel speech."})
        raise httpx.HTTPStatusError("422", request=request, response=response)


class _FakeBackendAudioWorkerClient422Meaningless(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        response = httpx.Response(422, request=request, json={"detail": "Transcript contains no meaningful tokens."})
        raise httpx.HTTPStatusError("422", request=request, response=response)


class StageModeTurn0InvariantTests(unittest.TestCase):
    def test_turn0_stage_mode_is_waiting_user_without_bridge_state(self) -> None:
        state = {"turn_index": 0}
        self.assertEqual(resolve_worker_stage_mode(state, None), "order_confirmation_waiting_user")
        self.assertEqual(resolve_stage_hint_for_transcribe(state, None), "order_confirmation")

    def test_turn0_stage_mode_is_waiting_user_with_order_confirmation_stage(self) -> None:
        state = {"turn_index": 0}
        bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}
        self.assertEqual(resolve_worker_stage_mode(state, bridge_session), "order_confirmation_waiting_user")
        self.assertEqual(resolve_stage_hint_for_transcribe(state, bridge_session), "order_confirmation")

    def test_turn1_stage_mode_tracks_bridge_stage(self) -> None:
        state = {"turn_index": 1, "meaningful_user_turn_confirmed": True}
        bridge_session = {"conversation_state": {"stage": "delivery", "order_confirmed": True, "delivery_method": "nova_poshta"}}
        self.assertEqual(resolve_worker_stage_mode(state, bridge_session), "delivery_capture")
        self.assertEqual(resolve_stage_hint_for_transcribe(state, bridge_session), "delivery_capture")


class _FakeBackendAudioWorkerClientReleasedUnrecognizedThenCombinedYes(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[str] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(audio_path.name)
        if audio_path.name == "first-turn-buffer.wav":
            return {"transcript": "Так.", "detected_language": language}
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        response = httpx.Response(422, request=request, json={"detail": "Speech was not recognized."})
        raise httpx.HTTPStatusError("422", request=request, response=response)


class _FakeBackendAudioWorkerClientUpsellShortYesRescue(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        if stage_hint == "upsell" and skip_validation and best_effort:
            return {"transcript": "Так.", "detected_language": language}
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        response = httpx.Response(422, request=request, json={"detail": "Transcript looks like noise or backchannel speech."})
        raise httpx.HTTPStatusError("422", request=request, response=response)

    def session_reply(self, *, session_id: str, user_message: str):
        return {
            "session_id": session_id,
            "suggested_action": "accept_upsell",
            "reply": "Чудово, додаю AirStyle Pro до замовлення.",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientUpsellCloseWithoutOffer(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Ні.", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        return {
            "session_id": session_id,
            "suggested_action": "close_without_upsell",
            "reply": "Добре, без додаткового товару.",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientConfirmDeliveryCityKryvyiRih(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Кривий Ріг.", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        return {
            "session_id": session_id,
            "suggested_action": "confirm_delivery_city:Кривий Ріг",
            "reply": "Правильно почула: Кривий Ріг?",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientOpeningEcho(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {
            "transcript": "Доброго дня, це інтернет-магазин щодо вашого замовлення на Fan AirStyle Basic. Вам зараз зручно коротко підтвердити?",
            "detected_language": language,
        }


class _FakeBackendAudioWorkerClientBuffered(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        if audio_path.name != "first-turn-buffer.wav":
            raise AssertionError(f"expected combined first-turn buffer, got {audio_path.name}")
        return {"transcript": "Так, актуально", "detected_language": language}


class _FakeBackendAudioWorkerClientBackchannel(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Ага, слушаю", "detected_language": language}


class _FakeBackendAudioWorkerClientDeliveryCapture(_FakeBackendAudioWorkerClient):
    last_session_reply_user_message: str | None = None

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Кривий рік п'ятнадцята.", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        _FakeBackendAudioWorkerClientDeliveryCapture.last_session_reply_user_message = user_message
        return {
            "session_id": session_id,
            "reply": "Добре, зафіксувала доставку. Чи бажаєте ще покращену версію?",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientDeliveryAskDelivery(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {
            "transcript": "Тернопільська область, смт Велика Березовиця, вулиця Шевченка, будинок 14, квартира 6.",
            "detected_language": language,
        }

    def session_reply(self, *, session_id: str, user_message: str):
        return {
            "session_id": session_id,
            "suggested_action": "ask_delivery",
            "reply": "Підкажіть, будь ласка, доставку ще раз: місто і адресу одним реченням.",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientDeliveryMethodAskDelivery(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        return {"transcript": "Мабуть, Новою поштою.", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        return {
            "session_id": session_id,
            "suggested_action": "ask_delivery",
            "reply": "Добре. Тоді підкажіть, будь ласка, місто та номер відділення або поштомата.",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientShouldNotTranscribe(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        raise AssertionError("transcribe should not be called for buffered short first turn")


class _FakeBackendAudioWorkerClientShortYes(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        return {"transcript": "Так.", "detected_language": language}


class _FakeBackendAudioWorkerClientTranscribeRescue(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if audio_path.name == "first-turn-buffer.wav" and not best_effort:
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(422, request=request, json={"detail": "Speech was not recognized."})
            raise httpx.HTTPStatusError("422", request=request, response=response)
        if best_effort and audio_path.name.startswith("order-confirmation-rescue-head-"):
            if audio_path.name.endswith("1.wav"):
                return {"transcript": "Так,", "detected_language": language}
            return {"transcript": "", "detected_language": language}
        return {"transcript": "", "detected_language": language}


class _FakeBackendAudioWorkerClientMeaninglessTranscribeRescue(_FakeBackendAudioWorkerClientTranscribeRescue):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        if audio_path.name == "first-turn-buffer.wav" and not best_effort:
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(422, request=request, json={"detail": "Transcript contains no meaningful tokens."})
            raise httpx.HTTPStatusError("422", request=request, response=response)
        return super().transcribe(
            audio_path=audio_path,
            language=language,
            stage_hint=stage_hint,
            skip_validation=skip_validation,
            best_effort=best_effort,
            provider=provider,
        )


class _FakeBackendAudioWorkerClientDeliveryTranscribeRescue(_FakeBackendAudioWorkerClient):
    last_session_reply_user_message: str | None = None

    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if stage_hint == "delivery_capture" and not skip_validation and not best_effort:
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(
                422,
                request=request,
                json={"detail": "Transcript does not contain enough delivery details."},
            )
            raise httpx.HTTPStatusError("422", request=request, response=response)
        if stage_hint == "delivery_capture" and skip_validation and best_effort:
            return {"transcript": "Нова Галичина відділення 3", "detected_language": language}
        return {"transcript": "", "detected_language": language}

    def session_reply(self, *, session_id: str, user_message: str):
        _FakeBackendAudioWorkerClientDeliveryTranscribeRescue.last_session_reply_user_message = user_message
        return {
            "session_id": session_id,
            "suggested_action": "review_delivery_details",
            "reply": "Підтверджую: Нова пошта, смт Нова Галещина, відділення 3. Все правильно?",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientDeliveryDigitBuffer(_FakeBackendAudioWorkerClient):
    last_session_reply_user_message: str | None = None

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        if audio_path.name == "delivery-capture-buffer.wav":
            return {"transcript": "Шість чотири два шість вісім", "detected_language": language, "provider": "deepgram"}
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        response = httpx.Response(422, request=request, json={"detail": "Speech was not recognized."})
        raise httpx.HTTPStatusError("422", request=request, response=response)

    def session_reply(self, *, session_id: str, user_message: str):
        _FakeBackendAudioWorkerClientDeliveryDigitBuffer.last_session_reply_user_message = user_message
        return {
            "session_id": session_id,
            "suggested_action": "confirm_pickup_machine_number:64268",
            "reply": "Поштомат 64268, все вірно?",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientFirstTurnBestOfBuffer(_FakeBackendAudioWorkerClient):
    last_session_reply_user_message: str | None = None
    transcribe_call_index: int = 0

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        if audio_path.name.startswith(
            (
                "order-confirmation-rescue-head-",
                "order-confirmation-head-",
                "order-confirmation-tail-",
                "order-confirmation-rescue-head-",
            )
        ):
            return {"transcript": "", "detected_language": language, "provider": "elevenlabs_realtime"}
        index = int(_FakeBackendAudioWorkerClientFirstTurnBestOfBuffer.transcribe_call_index)
        _FakeBackendAudioWorkerClientFirstTurnBestOfBuffer.transcribe_call_index = index + 1
        if index == 0:
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(
                422,
                request=request,
                json={"detail": "Transcript contains no meaningful tokens."},
            )
            raise httpx.HTTPStatusError("422", request=request, response=response)
        if index == 1:
            return {"transcript": "Добрий день!", "detected_language": language, "provider": "elevenlabs_realtime"}
        return {"transcript": "Дзвінок.", "detected_language": language, "provider": "elevenlabs_realtime"}

    def session_reply(self, *, session_id: str, user_message: str):
        _FakeBackendAudioWorkerClientFirstTurnBestOfBuffer.last_session_reply_user_message = user_message
        return {
            "session_id": session_id,
            "suggested_action": "clarify_order",
            "reply": "Підкажіть, будь ласка, замовлення ще актуальне, так чи ні?",
            "language": "uk",
            "speech_config": {"tts_default_voice_id": "voice-001"},
        }


class _FakeBackendAudioWorkerClientElevenLabs(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        return {
            "transcript": "Так, актуально",
            "detected_language": language,
            "provider": provider or "deepgram",
            "first_partial_latency_ms": 180.0,
            "first_committed_latency_ms": 260.0,
            "final_transcript_latency_ms": 310.0,
        }


class _FakeBackendAudioWorkerClientValidationRescue(_FakeBackendAudioWorkerClientTranscribeRescue):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if audio_path.name == "first-turn-buffer.wav" and not best_effort:
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(
                422,
                request=request,
                json={"detail": "Transcript looks like noise or backchannel speech."},
            )
            raise httpx.HTTPStatusError("422", request=request, response=response)
        if best_effort and audio_path.name.startswith("order-confirmation-rescue-head-"):
            if audio_path.name.endswith("1.wav"):
                return {"transcript": "Так,", "detected_language": language}
            return {"transcript": "", "detected_language": language}
        return {"transcript": "", "detected_language": language}


class _FakeBackendAudioWorkerClientValidationRescueActuality(_FakeBackendAudioWorkerClientTranscribeRescue):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if audio_path.name == "rtp-0002-decode.wav" and not best_effort:
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(
                422,
                request=request,
                json={"detail": "Transcript looks like noise or backchannel speech."},
            )
            raise httpx.HTTPStatusError("422", request=request, response=response)
        if best_effort and audio_path.name.startswith("order-confirmation-rescue-head-"):
            if audio_path.name.endswith("1.wav"):
                return {"transcript": "Актуально", "detected_language": language}
            return {"transcript": "", "detected_language": language}
        return {"transcript": "", "detected_language": language}


class _FakeBackendAudioWorkerClientAmbiguity:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "provider": provider,
            }
        )
        if audio_path.name == "order-confirmation-head-1.wav":
            return {"transcript": "Так, я", "detected_language": language}
        if audio_path.name == "order-confirmation-head-2.wav":
            return {"transcript": "Здравствуйте", "detected_language": "ru"}
        return {"transcript": "", "detected_language": language}


class _FakeBackendAudioWorkerClientAmbiguityEmpty:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "provider": provider,
            }
        )
        return {"transcript": "", "detected_language": language}


class _FakeBackendAudioWorkerClientElevenLabsFallback(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if provider == "elevenlabs_realtime":
            request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
            response = httpx.Response(422, request=request, json={"detail": "Speech was not recognized."})
            raise httpx.HTTPStatusError("422", request=request, response=response)
        return {
            "transcript": "Так, актуально",
            "detected_language": language,
            "provider": provider or "deepgram",
        }


class _FakeBackendAudioWorkerClientElevenLabsValidationFallback(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if provider == "elevenlabs_realtime":
            return {
                "transcript": "Ага, слухаю",
                "detected_language": language,
                "provider": "elevenlabs_realtime",
            }
        return {
            "transcript": "Так, актуально",
            "detected_language": language,
            "provider": provider or "deepgram",
        }


class _FakeBackendAudioWorkerClientElevenLabsMixedAckValidationFallback(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if provider == "elevenlabs_realtime":
            return {
                "transcript": "Да, я вас слушаю.",
                "detected_language": language,
                "provider": "elevenlabs_realtime",
            }
        return {
            "transcript": "Так, актуально",
            "detected_language": language,
            "provider": provider or "deepgram",
        }


class _FakeBackendAudioWorkerClientElevenLabsRescueProvider(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        request = httpx.Request("POST", "http://127.0.0.1:8002/api/audio/transcribe")
        if best_effort and audio_path.name.startswith("order-confirmation-rescue-head-"):
            return {"transcript": "", "detected_language": language}
        response = httpx.Response(422, request=request, json={"detail": "Speech was not recognized."})
        raise httpx.HTTPStatusError("422", request=request, response=response)


class _FakeBackendAudioWorkerClientElevenLabsGreetingOnly(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        return {
            "transcript": "Добрий день!",
            "detected_language": language,
            "provider": provider or "deepgram",
        }


class _FakeBackendAudioWorkerClientGreetingThenTailYes(_FakeBackendAudioWorkerClient):
    def __init__(self, api_client) -> None:
        super().__init__(api_client)
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        self.calls.append(
            {
                "audio_path": audio_path.name,
                "language": language,
                "stage_hint": stage_hint,
                "skip_validation": skip_validation,
                "best_effort": best_effort,
                "provider": provider,
            }
        )
        if audio_path.name.startswith("order-confirmation-tail-"):
            return {"transcript": "Так.", "detected_language": language, "provider": provider or "deepgram"}
        return {"transcript": "Добрий день!", "detected_language": language, "provider": provider or "deepgram"}


class _FakeBackendAudioWorkerClientFirstGreetingThenYes(_FakeBackendAudioWorkerClient):
    def transcribe(
        self,
        *,
        audio_path: Path,
        language: str,
        stage_hint: str | None = None,
        skip_validation: bool = False,
        best_effort: bool = False,
        provider: str | None = None,
    ):
        if audio_path.name == "rtp-0002-decode.wav":
            return {"transcript": "Так.", "detected_language": language, "provider": provider or "deepgram"}
        return {"transcript": "Добрий день!", "detected_language": language, "provider": provider or "deepgram"}


class BinotelBaresipAudioWorkerTests(unittest.TestCase):
    def test_validate_transcript_text_allows_long_confirmation_starting_with_tak(self):
        self.assertIsNone(
            validate_transcript_text(
                "Так, усе правильно, можете оформляти.",
                "uk",
            )
        )

    def test_resolve_short_first_turn_min_seconds_uses_lower_threshold_for_elevenlabs_realtime(self):
        self.assertEqual(resolve_short_first_turn_min_seconds("deepgram"), 1.8)
        self.assertEqual(
            resolve_short_first_turn_min_seconds("deepgram", stage_hint="order_confirmation"),
            1.4,
        )
        self.assertEqual(resolve_short_first_turn_min_seconds("elevenlabs_realtime"), 1.2)

    def test_match_dump_direction_treats_decode_as_dec(self):
        self.assertTrue(audio_worker_module._match_dump_direction("rtp-0001-decode.wav", "dec"))
        self.assertTrue(audio_worker_module._match_dump_direction("dump-abc-decode.wav", "dec"))
        self.assertTrue(audio_worker_module._match_dump_direction("rtp-0001-dec.wav", "dec"))

    def test_is_neutral_listening_ack_transcript_is_detected_in_delivery(self):
        self.assertTrue(
            audio_worker_module.is_neutral_listening_ack_transcript(
                transcript="Так, слухаю вас.",
                stage_hint="delivery",
            )
        )
        self.assertTrue(
            audio_worker_module.is_neutral_listening_ack_transcript(
                transcript="Алло.",
                stage_hint="delivery_capture",
            )
        )
        self.assertFalse(
            audio_worker_module.is_neutral_listening_ack_transcript(
                transcript="Ви тут?",
                stage_hint="delivery",
            )
        )
        self.assertFalse(
            audio_worker_module.is_neutral_listening_ack_transcript(
                transcript="Мабуть, новою поштою.",
                stage_hint="delivery",
            )
        )

    def test_is_unsafe_first_turn_greeting_or_listening_ack_blocks_yes_prefixed_listening_ack(self):
        self.assertTrue(
            audio_worker_module.is_unsafe_first_turn_greeting_or_listening_ack(
                transcript="Да, я вас слушаю.",
                stage_hint="order_confirmation",
                provider="elevenlabs_realtime",
                state={"turn_index": 0},
            )
        )
        self.assertTrue(
            audio_worker_module.is_unsafe_first_turn_greeting_or_listening_ack(
                transcript="Здравствуйте, я вас слушаю.",
                stage_hint="order_confirmation",
                provider="elevenlabs_realtime",
                state={"turn_index": 0},
            )
        )
        self.assertFalse(
            audio_worker_module.is_unsafe_first_turn_greeting_or_listening_ack(
                transcript="Так, актуально.",
                stage_hint="order_confirmation",
                provider="elevenlabs_realtime",
                state={"turn_index": 0},
            )
        )
        self.assertFalse(
            audio_worker_module.is_unsafe_first_turn_greeting_or_listening_ack(
                transcript="Так, можу говорити, замовлення актуальне.",
                stage_hint="order_confirmation",
                provider="elevenlabs_realtime",
                state={"turn_index": 0},
            )
        )

    def test_should_soft_retry_first_turn_greeting_ack_is_limited_to_one_attempt(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            wav_path = Path(tmp_dir) / "rtp-0001-decode.wav"
            self._write_test_wav(wav_path, duration_frames=16_000)
            self.assertTrue(
                audio_worker_module.should_soft_retry_first_turn_greeting_ack(
                    transcript="Алло.",
                    stage_hint="order_confirmation",
                    provider="elevenlabs_realtime",
                    state={"turn_index": 0, "first_turn_failure_count": 0},
                    audio_path=wav_path,
                )
            )
            self.assertFalse(
                audio_worker_module.should_soft_retry_first_turn_greeting_ack(
                    transcript="Алло.",
                    stage_hint="order_confirmation",
                    provider="elevenlabs_realtime",
                    state={"turn_index": 0, "first_turn_failure_count": 1},
                    audio_path=wav_path,
                )
            )

    def test_should_soft_retry_first_turn_greeting_ack_does_not_trigger_for_short_yes(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            wav_path = Path(tmp_dir) / "rtp-0001-decode.wav"
            self._write_test_wav(wav_path, duration_frames=16_000)
            self.assertFalse(
                audio_worker_module.should_soft_retry_first_turn_greeting_ack(
                    transcript="Так.",
                    stage_hint="order_confirmation",
                    provider="elevenlabs_realtime",
                    state={"turn_index": 0, "first_turn_failure_count": 0},
                    audio_path=wav_path,
                )
            )

    def test_first_turn_best_transcript_overrides_short_ack(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-first-turn-best"
            session_dir.mkdir(parents=True, exist_ok=True)
            state: dict[str, object] = {"turn_index": 0}
            token = "rtp-0001-decode.wav"
            long = "Так, можу говорити, замовлення актуальне."
            audio_worker_module.maybe_update_first_turn_best_transcript(
                state=state,
                transcript="Так.",
                stage_hint="order_confirmation",
                audio_dump_name=token,
                session_dir=session_dir,
                token=token,
            )
            audio_worker_module.maybe_update_first_turn_best_transcript(
                state=state,
                transcript=long,
                stage_hint="order_confirmation",
                audio_dump_name="rtp-0002-decode.wav",
                session_dir=session_dir,
                token=token,
            )
            overridden = audio_worker_module.maybe_override_first_turn_transcript_with_best(
                state=state,
                transcript="Так.",
                stage_hint="order_confirmation",
                session_dir=session_dir,
                token=token,
                audio_dump_name="rtp-0003-decode.wav",
            )
            self.assertEqual(overridden, long)
            timeline_path = session_dir / "ingest-timeline.jsonl"
            self.assertTrue(timeline_path.exists())
            timeline_text = timeline_path.read_text(encoding="utf-8")
            self.assertIn('"event": "first_turn_best_transcript_updated"', timeline_text)
            self.assertIn('"event": "first_turn_best_transcript_used"', timeline_text)

    def test_resolve_confirmation_ambiguity_head_windows_is_shorter_for_elevenlabs_realtime(self):
        self.assertEqual(resolve_confirmation_ambiguity_head_windows("deepgram"), (0.5, 0.55, 0.7, 1.0))
        self.assertEqual(resolve_confirmation_ambiguity_head_windows("elevenlabs_realtime"), (0.5, 0.7))

    @staticmethod
    def _write_test_wav(path: Path, *, duration_frames: int = 800) -> None:
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(8000)
            wav_file.writeframes(b"\x00\x00" * duration_frames)

    @staticmethod
    def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
        wav_path.write_bytes(b"RIFFreply")

    @staticmethod
    def _fake_append_silence_tail(
        source_wav_path: Path,
        output_wav_path: Path,
        *,
        tail_seconds: float,
        sample_rate: int = 8000,
        channels: int = 1,
    ) -> None:
        output_wav_path.write_bytes(b"RIFFreply-tail")

    def test_buffered_segment_expiry_extends_past_future_retry_after(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-buffer-expiry"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=1600)
            state: dict[str, object] = {}
            now = time.time()
            future_retry_after = now + 20.0

            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=dump_path.name,
                audio_dump=dump_path,
                reason="assistant_playback_window",
                retry_after_ts=future_retry_after,
            )

            buffered = state["segment_buffer"][dump_path.name]
            self.assertGreaterEqual(buffered["retry_after_ts"], future_retry_after)
            self.assertGreater(buffered["expires_at"], buffered["retry_after_ts"])

    def test_confirmation_ambiguity_rescue_prefers_short_yes_head(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            media_dir = Path(tmp_dir) / "media"
            media_dir.mkdir(parents=True, exist_ok=True)
            latest_audio_path = media_dir / "rtp-0004-decode.wav"
            self._write_test_wav(latest_audio_path, duration_frames=9000)
            client = _FakeBackendAudioWorkerClientAmbiguity()

            rescued = maybe_rescue_first_turn_confirmation_ambiguity(
                client=client,
                primary_transcript="Так, я вас слухаю.",
                latest_audio_path=latest_audio_path,
                language="uk",
                stage_hint="order_confirmation",
                media_dir=media_dir,
            )

            self.assertEqual(rescued, "Так.")
            self.assertTrue(client.calls)
            self.assertTrue(all(bool(call["skip_validation"]) for call in client.calls))
            self.assertTrue(all(call["stage_hint"] == "order_confirmation" for call in client.calls))

    def test_confirmation_ambiguity_rescue_keeps_ack_without_short_yes_head(self):
        class _GreetingOnlyClient(_FakeBackendAudioWorkerClientAmbiguity):
            def transcribe(
                self,
                *,
                audio_path: Path,
                language: str,
                stage_hint: str | None = None,
                skip_validation: bool = False,
            ):
                self.calls.append(
                    {
                        "audio_path": audio_path.name,
                        "language": language,
                        "stage_hint": stage_hint,
                        "skip_validation": skip_validation,
                    }
                )
                return {"transcript": "Здравствуйте", "detected_language": "ru"}

        with tempfile.TemporaryDirectory() as tmp_dir:
            media_dir = Path(tmp_dir) / "media"
            media_dir.mkdir(parents=True, exist_ok=True)
            latest_audio_path = media_dir / "rtp-0004-decode.wav"
            self._write_test_wav(latest_audio_path, duration_frames=9000)
            client = _GreetingOnlyClient()

            rescued = maybe_rescue_first_turn_confirmation_ambiguity(
                client=client,
                primary_transcript="Здравствуйте, я вас слушаю.",
                latest_audio_path=latest_audio_path,
                language="uk",
                stage_hint="order_confirmation",
                media_dir=media_dir,
            )

            self.assertEqual(rescued, "Здравствуйте, я вас слушаю.")

    def test_confirmation_ambiguity_rescue_skips_head_probes_for_explicit_yes(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            media_dir = Path(tmp_dir) / "media"
            media_dir.mkdir(parents=True, exist_ok=True)
            latest_audio_path = media_dir / "rtp-0004-decode.wav"
            self._write_test_wav(latest_audio_path, duration_frames=9000)
            client = _FakeBackendAudioWorkerClientAmbiguity()

            rescued = maybe_rescue_first_turn_confirmation_ambiguity(
                client=client,
                primary_transcript="Так.",
                latest_audio_path=latest_audio_path,
                language="uk",
                stage_hint="order_confirmation",
                media_dir=media_dir,
            )

            self.assertEqual(rescued, "Так.")
            self.assertFalse(client.calls)

    def test_process_audio_dump_creates_next_assistant_wav(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-001"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            Path(dump_path).touch()
            Path(dump_path).chmod(0o644)
            import os

            os.utime(dump_path, (old_time, old_time))

            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live", "fast_voice_policy": "true"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                wav_path.write_bytes(b"RIFFreply")

            def _fake_append_silence_tail(
                source_wav_path: Path,
                output_wav_path: Path,
                *,
                tail_seconds: float,
                sample_rate: int = 8000,
                channels: int = 1,
            ) -> None:
                self.assertEqual(source_wav_path.read_bytes(), b"RIFFreply")
                self.assertEqual(tail_seconds, audio_worker_module.FAST_VOICE_TURN_PLAYBACK_TAIL_SECONDS)
                output_wav_path.write_bytes(b"RIFFreply-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", _fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", _fake_append_silence_tail
            ), patch(
                "scripts.binotel_baresip_audio_worker.latency_instrumentation_enabled", return_value=True
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            assert artifact is not None
            self.assertEqual(artifact.session_id, "sip-gc-media-001")
            self.assertEqual(artifact.processed_file, "dump-01-decode.wav")
            self.assertEqual(artifact.transcript, "Так, актуально.")
            self.assertTrue(artifact.assistant_wav_path.exists())
            self.assertEqual(latest_assistant_wav.read_bytes(), b"RIFFreply-tail")
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            self.assertIn("dump-01-decode.wav", state["processed_files"])
            timeline = json.loads((session_dir / "ingest-timeline.json").read_text(encoding="utf-8"))
            self.assertIsNotNone(timeline["first_segment_seen_at"])
            self.assertIsNotNone(timeline["first_segment_transcribed_at"])
            self.assertIsNotNone(timeline["first_segment_accepted_at"])
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "seen"', journal)
            self.assertIn('"status": "transcribed"', journal)
            self.assertIn('"status": "accepted"', journal)
            turns_log = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"suggested_action": "confirm_order"', turns_log)
            timing_summary = json.loads((session_dir / "runtime-audio-delivery.json").read_text(encoding="utf-8"))
            self.assertIsNotNone(timing_summary["audio_seen_at"])
            self.assertIsNotNone(timing_summary["first_partial_at"])
            self.assertIsNotNone(timing_summary["final_transcript_at"])
            self.assertIsNotNone(timing_summary["committed_at"])
            self.assertIsNotNone(timing_summary["segment_policy_accepted_at"])
            self.assertIsNotNone(timing_summary["session_reply_done_at"])
            self.assertIsNotNone(timing_summary["assistant_reply_ready_at"])
            self.assertIsNotNone(timing_summary["tts_ready_at"])
            self.assertIsNotNone(timing_summary["wav_ready_at"])
            self.assertIsNotNone(timing_summary["spool_updated_at"])
            self.assertIn("latency_split", timing_summary)

    def test_process_audio_dump_forwards_non_default_stt_provider_and_logs_provider_latencies(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-elevenlabs"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            dump_path.write_bytes(b"R" * 4096)
            old_time = time.time() - 5
            Path(dump_path).touch()
            Path(dump_path).chmod(0o644)

            import os

            os.utime(dump_path, (old_time, old_time))

            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-elevenlabs",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _FakeBackendAudioWorkerClientElevenLabs(None)

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            assert artifact is not None
            self.assertTrue(fake_client.calls)
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stt_provider": "elevenlabs_realtime"', journal)
            self.assertIn('"first_partial_latency_ms": 180.0', journal)
            self.assertIn('"first_committed_latency_ms": 260.0', journal)
            self.assertIn('"final_transcript_latency_ms": 310.0', journal)

    def test_process_audio_dump_routes_only_first_order_confirmation_turn_to_stt_first_turn_provider(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-override"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-override",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabs(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stt_provider": "elevenlabs_realtime"', journal)
            self.assertIn('"stt_provider_fallback_from": null', journal)

    def test_process_audio_dump_keeps_stt_first_turn_provider_during_order_confirmation_retry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-override-retry"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-override-retry",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabs(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stt_provider": "elevenlabs_realtime"', journal)

    def test_process_audio_dump_does_not_buffer_1_38s_first_turn_for_elevenlabs_realtime_override(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-no-buffer"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=11040)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-no-buffer",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabs(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["audio_path"], "dump-01-decode.wav")
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "first_turn_short_utterance_buffered"', turns)

    def test_process_audio_dump_keeps_delivery_stage_on_baseline_when_first_turn_override_is_configured(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-baseline"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-baseline",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabs(None)
            bridge_session = {
                "conversation_state": {
                    "stage": "delivery",
                    "order_confirmed": True,
                    "delivery_method": "nova_poshta",
                    "delivery_confirmation_pending": False,
                }
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertIsNone(fake_client.calls[0]["provider"])
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stt_provider": "deepgram"', journal)

    def test_process_audio_dump_uses_realtime_provider_for_fast_voice_delivery_stage(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-fast-stage"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-fast-stage",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                            "metadata": {
                                "runtime_channel": "sip_live",
                                "fast_voice_policy": "true",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabs(None)
            bridge_session = {
                "conversation_state": {
                    "stage": "delivery",
                    "order_confirmed": True,
                    "delivery_method": "",
                    "delivery_confirmation_pending": False,
                }
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["stage_hint"], "delivery")
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stt_provider": "elevenlabs_realtime"', journal)

    def test_process_audio_dump_falls_back_from_first_turn_elevenlabs_to_baseline_provider(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-fallback"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-fallback",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabsFallback(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            self.assertIn(None, [call["provider"] for call in fake_client.calls[1:]])
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stt_provider": "deepgram"', journal)
            self.assertIn('"stt_provider_fallback_from": "elevenlabs_realtime"', journal)
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn("segment_stt_provider_fallback_succeeded", timeline)

    def test_process_audio_dump_validation_falls_back_to_baseline_provider_and_keeps_guardrails(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-validation-fallback"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-validation-fallback",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabsValidationFallback(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            self.assertIn(None, [call["provider"] for call in fake_client.calls[1:]])
            self.assertEqual(artifact.transcript, "Так, актуально.")

    def test_process_audio_dump_falls_back_on_mixed_ack_and_weak_yes_from_realtime_provider(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-mixed-ack-fallback"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-mixed-ack-fallback",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabsMixedAckValidationFallback(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(fake_client.calls[0]["provider"], "elevenlabs_realtime")
            self.assertIn(None, [call["provider"] for call in fake_client.calls[1:]])
            self.assertEqual(artifact.transcript, "Так, актуально.")

    def test_process_audio_dump_prefers_realtime_provider_for_first_turn_transcribe_failure_rescue(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=12320)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-rescue",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabsRescueProvider(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            rescue_calls = [call for call in fake_client.calls if call["best_effort"]]
            self.assertTrue(rescue_calls)
            self.assertTrue(all(call["provider"] == "elevenlabs_realtime" for call in rescue_calls))
            non_rescue_calls = [call for call in fake_client.calls if not call["best_effort"]]
            self.assertTrue(non_rescue_calls)
            self.assertTrue(all(call["provider"] == "elevenlabs_realtime" for call in non_rescue_calls))
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_buffered"', turns)
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn("segment_stt_provider_fallback_skipped", timeline)

    def test_process_audio_dump_buffers_realtime_greeting_only_first_turn_instead_of_false_action(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-greeting-hold"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=12320)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-greeting-hold",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                                "stt_first_turn_provider": "elevenlabs_realtime",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_client = _FakeBackendAudioWorkerClientElevenLabsGreetingOnly(None)
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 0)
            self.assertEqual(int(state.get("first_turn_greeting_soft_retry_count") or 0), 1)
            self.assertNotIn("pending_first_turn_inputs", state)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_greeting_soft_retry"', turns)
            self.assertNotIn("acknowledge_greeting", turns)
            self.assertTrue(fake_client.calls)
            self.assertTrue(all(call["provider"] == "elevenlabs_realtime" for call in fake_client.calls))

    def test_maybe_rescue_first_turn_confirmation_ambiguity_limits_realtime_head_windows(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            media_dir = Path(tmp_dir) / "media"
            media_dir.mkdir(parents=True, exist_ok=True)
            latest_audio_path = media_dir / "latest.wav"
            with wave.open(str(latest_audio_path), "wb") as wav_file:
                wav_file.setnchannels(1)
                wav_file.setsampwidth(2)
                wav_file.setframerate(8000)
                wav_file.writeframes(b"\x00\x00" * 12000)

            fake_client = _FakeBackendAudioWorkerClientAmbiguityEmpty()
            rescued = maybe_rescue_first_turn_confirmation_ambiguity(
                client=fake_client,
                primary_transcript="Добрий день!",
                latest_audio_path=latest_audio_path,
                language="uk",
                stage_hint="order_confirmation",
                media_dir=media_dir,
                provider="elevenlabs_realtime",
            )

            self.assertEqual(rescued, "Добрий день!")
            self.assertEqual(
                [call["audio_path"] for call in fake_client.calls],
                ["order-confirmation-head-1.wav", "order-confirmation-head-2.wav"],
            )

    def test_process_audio_dump_falls_back_to_speaker_capture(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-003"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            speaker_capture = session_dir / "speaker.wav"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            speaker_capture.write_bytes(b"S" * 4096)
            old_time = time.time() - 5
            import os

            os.utime(speaker_capture, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-003",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                wav_path.write_bytes(b"RIFFreply")

            def _fake_append_silence_tail(
                source_wav_path: Path,
                output_wav_path: Path,
                *,
                tail_seconds: float,
                sample_rate: int = 8000,
                channels: int = 1,
            ) -> None:
                output_wav_path.write_bytes(b"RIFFreply-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            assert artifact is not None
            self.assertEqual(artifact.processed_file, "speaker.wav")
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertTrue(any(item.startswith("speaker.wav:") for item in state["processed_files"]))

    def test_run_worker_loop_returns_empty_when_no_stable_files(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-002"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-002",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    }
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    poll_interval=0.01,
                    max_iterations=1,
                )

            self.assertEqual(results, [])

    def test_run_worker_loop_stops_after_supervisor_signal_when_idle(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-stop"
            session_dir.mkdir(parents=True, exist_ok=True)
            stop_event = threading.Event()
            stop_event.set()

            with patch("scripts.binotel_baresip_audio_worker.process_audio_dump", return_value=None), patch(
                "scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None
            ):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    poll_interval=0.01,
                    max_iterations=5,
                    stop_event=stop_event,
                )

            self.assertEqual(results, [])

    def test_run_worker_loop_flushes_pending_first_turn_on_stop(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-stop-flush"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            pending_dump = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(pending_dump, duration_frames=800)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-stop-flush",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0002-decode.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0002-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            stop_event = threading.Event()
            stop_event.set()
            flushed_artifact = audio_worker_module.AudioWorkerArtifacts(
                session_id="sip-gc-media-stop-flush",
                processed_file="rtp-0002-decode.wav",
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            forced_release_calls = 0

            def _process_audio_dump(*args, **kwargs):
                nonlocal forced_release_calls
                if kwargs.get("force_release_pending_first_turn"):
                    forced_release_calls += 1
                    if forced_release_calls == 1:
                        return flushed_artifact
                    return None
                return None

            with patch(
                "scripts.binotel_baresip_audio_worker.process_audio_dump",
                side_effect=_process_audio_dump,
            ) as process_audio_dump_mock, patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    poll_interval=0.01,
                    max_iterations=5,
                    stop_event=stop_event,
                )

            self.assertEqual(results, [flushed_artifact])
            forced_calls = [
                call.kwargs
                for call in process_audio_dump_mock.call_args_list
                if call.kwargs.get("force_release_pending_first_turn")
            ]
            self.assertEqual(len(forced_calls), 1)
            self.assertEqual(forced_calls[0]["forced_audio_dump"], pending_dump)

    def test_run_worker_loop_flushes_pending_first_turn_when_stop_arrives_on_last_iteration(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-stop-last-iteration"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            pending_dump = dumps_dir / "rtp-0003-decode.wav"
            self._write_test_wav(pending_dump, duration_frames=800)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-stop-last-iteration",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0003-decode.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0003-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            stop_event = threading.Event()
            flushed_artifact = audio_worker_module.AudioWorkerArtifacts(
                session_id="sip-gc-media-stop-last-iteration",
                processed_file="rtp-0003-decode.wav",
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            forced_release_calls = 0

            def _process_audio_dump(*args, **kwargs):
                nonlocal forced_release_calls
                if kwargs.get("force_release_pending_first_turn"):
                    forced_release_calls += 1
                    if forced_release_calls == 1:
                        return flushed_artifact
                    return None
                stop_event.set()
                return None

            with patch(
                "scripts.binotel_baresip_audio_worker.process_audio_dump",
                side_effect=_process_audio_dump,
            ) as process_audio_dump_mock, patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                    poll_interval=0.01,
                    max_iterations=1,
                    stop_event=stop_event,
                )

            self.assertEqual(results, [flushed_artifact])
            forced_calls = [
                call.kwargs
                for call in process_audio_dump_mock.call_args_list
                if call.kwargs.get("force_release_pending_first_turn")
            ]
            self.assertEqual(len(forced_calls), 1)
            self.assertEqual(forced_calls[0]["forced_audio_dump"], pending_dump)

    def test_run_worker_loop_replays_pending_first_turn_in_active_loop_for_preferred_direction(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-active-replay"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            non_preferred_dump = dumps_dir / "rtp-0002-decode.wav"
            preferred_dump = dumps_dir / "rtp-0002-enc.wav"
            self._write_test_wav(non_preferred_dump, duration_frames=400)
            self._write_test_wav(preferred_dump, duration_frames=800)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-active-replay",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0002-decode.wav", "rtp-0002-enc.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0002-decode.wav", "rtp-0002-enc.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            replayed_artifact = audio_worker_module.AudioWorkerArtifacts(
                session_id="sip-gc-media-active-replay",
                processed_file="rtp-0002-enc.wav",
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            with patch(
                "scripts.binotel_baresip_audio_worker.process_audio_dump",
                side_effect=[replayed_artifact],
            ) as process_audio_dump_mock, patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    poll_interval=0.01,
                    max_iterations=1,
                )

            self.assertEqual(results, [replayed_artifact])
            forced_calls = [
                call.kwargs
                for call in process_audio_dump_mock.call_args_list
                if call.kwargs.get("force_release_pending_first_turn")
            ]
            self.assertEqual(len(forced_calls), 1)
            self.assertEqual(forced_calls[0]["forced_audio_dump"], preferred_dump)

    def test_run_worker_loop_active_pending_replay_dedupes_unchanged_dump(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-active-replay-dedupe"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            preferred_dump = dumps_dir / "rtp-0002-enc.wav"
            self._write_test_wav(preferred_dump, duration_frames=800)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-active-replay-dedupe",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0002-enc.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0002-enc.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch(
                "scripts.binotel_baresip_audio_worker.process_audio_dump",
                return_value=None,
            ) as process_audio_dump_mock, patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    poll_interval=0.01,
                    max_iterations=3,
                )

            self.assertEqual(results, [])
            self.assertEqual(process_audio_dump_mock.call_count, 4)
            forced_calls = [
                call.kwargs
                for call in process_audio_dump_mock.call_args_list
                if call.kwargs.get("force_release_pending_first_turn")
            ]
            self.assertEqual(len(forced_calls), 1)
            self.assertEqual(forced_calls[0]["forced_audio_dump"], preferred_dump)

    def test_process_audio_dump_waits_until_accept_audio_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-007"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-007",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": time.time() + 60.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["processed_files"], [])
            self.assertIn("rtp-0001-decode.wav", state["segment_buffer"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "before_accept_window"', turns)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "buffered"', journal)

    def test_process_audio_dump_waits_for_call_established_marker(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "await_call_established_for_audio": True,
                        "accept_audio_after_ts": None,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["processed_files"], [])
            self.assertIn("rtp-0001-decode.wav", state["segment_buffer"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "before_accept_window"', turns)

    def test_should_release_before_accept_window_buffer_waits_for_final_accept_window(self):
        now = time.time()
        state = {
            "segment_buffer": {
                "rtp-0001-decode.wav": {
                    "token": "rtp-0001-decode.wav",
                    "audio_dump": "rtp-0001-decode.wav",
                    "audio_mtime": now - 4.0,
                    "status": "buffered",
                    "buffer_reason": "before_accept_window",
                    "first_seen_at": now - 4.0,
                    "last_seen_at": now - 3.0,
                    "retry_after_ts": now - 1.0,
                    "expires_at": now + 10.0,
                }
            }
        }
        metadata = {
            "call_established_ts": now - 2.0,
            "accept_audio_after_ts": now + 2.0,
        }

        self.assertFalse(
            audio_worker_module.should_release_before_accept_window_buffer(
                state,
                metadata,
                "rtp-0001-decode.wav",
                now=now,
            )
        )
        self.assertTrue(
            audio_worker_module.should_release_before_accept_window_buffer(
                state,
                metadata,
                "rtp-0001-decode.wav",
                now=now + 2.1,
            )
        )

    def test_discover_audio_dump_prefers_post_answer_candidate_over_before_accept_buffer(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            before_accept = dumps_dir / "rtp-0001-decode.wav"
            post_answer = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(before_accept, duration_frames=8000)
            self._write_test_wav(post_answer, duration_frames=8000)
            now = time.time()
            import os

            os.utime(before_accept, (now - 6.0, now - 6.0))
            os.utime(post_answer, (now - 1.0, now - 1.0))
            state = {
                "turn_index": 0,
                "segment_buffer": {
                    "rtp-0001-decode.wav": {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "audio_mtime": now - 6.0,
                        "status": "buffered",
                        "buffer_reason": "before_accept_window",
                        "retry_after_ts": now - 0.5,
                    }
                },
            }
            metadata = {"call_established_ts": now - 2.0}

            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata=metadata,
                processed_files=set(),
                state=state,
                settle_seconds=0.0,
                preferred_direction="decode",
            )

            self.assertIsNotNone(selected)
            self.assertEqual(selected[1], "rtp-0002-decode.wav")

    def test_discover_audio_dump_prefers_latest_post_answer_directional_rtp_chunk_on_first_turn(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            early_noise = dumps_dir / "rtp-0001-decode.wav"
            mid_noise = dumps_dir / "rtp-0002-decode.wav"
            continuation = dumps_dir / "rtp-0003-decode.wav"
            self._write_test_wav(early_noise, duration_frames=8000)
            self._write_test_wav(mid_noise, duration_frames=8000)
            self._write_test_wav(continuation, duration_frames=8000)
            now = time.time()
            import os

            os.utime(early_noise, (now - 3.0, now - 3.0))
            os.utime(mid_noise, (now - 2.0, now - 2.0))
            os.utime(continuation, (now - 1.0, now - 1.0))
            metadata = {"call_established_ts": now - 4.0}

            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata=metadata,
                processed_files=set(),
                state={"turn_index": 0, "segment_buffer": {}},
                settle_seconds=0.0,
                preferred_direction="decode",
            )

            self.assertIsNotNone(selected)
            self.assertEqual(selected[1], "rtp-0003-decode.wav")

    def test_discover_audio_dump_defers_before_accept_buffer_until_post_answer_or_expiry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            before_accept = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(before_accept, duration_frames=8000)
            now = time.time()
            import os

            os.utime(before_accept, (now - 6.0, now - 6.0))
            state = {
                "turn_index": 0,
                "segment_buffer": {
                    "rtp-0001-decode.wav": {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "audio_mtime": now - 6.0,
                        "status": "buffered",
                        "buffer_reason": "before_accept_window",
                        "retry_after_ts": now - 0.5,
                        "expires_at": now + 5.0,
                    }
                },
            }
            metadata = {"call_established_ts": now - 2.0}

            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata=metadata,
                processed_files=set(),
                state=state,
                settle_seconds=0.0,
                preferred_direction="decode",
            )

            self.assertIsNone(selected)

    def test_discover_audio_dump_ignores_under_sized_file_until_it_grows(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            candidate = dumps_dir / "rtp-0001-enc.wav"
            candidate.write_bytes(b"R" * 512)
            now = time.time()
            import os

            os.utime(candidate, (now - 10.0, now - 10.0))
            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata={},
                processed_files=set(),
                state={"turn_index": 0, "segment_buffer": {}},
                settle_seconds=0.0,
                preferred_direction="enc",
            )
            self.assertIsNone(selected)

            candidate.write_bytes(b"R" * 2048)
            os.utime(candidate, (now - 10.0, now - 10.0))
            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata={},
                processed_files=set(),
                state={"turn_index": 0, "segment_buffer": {}},
                settle_seconds=0.0,
                preferred_direction="enc",
            )
            self.assertIsNotNone(selected)
            self.assertEqual(selected[1], "rtp-0001-enc.wav")

    def test_discover_audio_dump_prefers_latest_retry_ready_playback_window_candidate(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            older = dumps_dir / "rtp-0005-decode.wav"
            newer = dumps_dir / "rtp-0006-decode.wav"
            self._write_test_wav(older, duration_frames=8000)
            self._write_test_wav(newer, duration_frames=8000)
            now = time.time()
            import os

            os.utime(older, (now - 10.0, now - 10.0))
            os.utime(newer, (now - 9.0, now - 9.0))
            state = {
                "turn_index": 1,
                "assistant_playback_until_ts": now - 1.0,
                "segment_buffer": {
                    "rtp-0005-decode.wav": {
                        "token": "rtp-0005-decode.wav",
                        "audio_dump": "rtp-0005-decode.wav",
                        "audio_mtime": now - 10.0,
                        "status": "buffered",
                        "buffer_reason": "assistant_playback_window",
                        "retry_after_ts": now - 1.0,
                        "expires_at": now + 30.0,
                    },
                    "rtp-0006-decode.wav": {
                        "token": "rtp-0006-decode.wav",
                        "audio_dump": "rtp-0006-decode.wav",
                        "audio_mtime": now - 9.0,
                        "status": "buffered",
                        "buffer_reason": "assistant_playback_window",
                        "retry_after_ts": now - 1.0,
                        "expires_at": now + 30.0,
                    },
                },
            }

            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata={},
                processed_files=set(),
                state=state,
                settle_seconds=0.0,
                preferred_direction="decode",
            )
            self.assertIsNotNone(selected)
            assert selected is not None
            self.assertEqual(selected[1], "rtp-0006-decode.wav")

    def test_discover_audio_dump_prefers_dec_for_sip_live_dial_out_first_turn(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            assistant_tx_dump = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            caller_dump = dumps_dir / "dump-2026-06-03-21-40-52-dec.wav"
            self._write_test_wav(assistant_tx_dump, duration_frames=8000)
            self._write_test_wav(caller_dump, duration_frames=8000)
            now = time.time()
            import os

            os.utime(assistant_tx_dump, (now - 10.0, now - 10.0))
            os.utime(caller_dump, (now - 9.0, now - 9.0))
            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata={
                    "bootstrap": {
                        "provider": "binotel-sip-bridge",
                        "metadata": {
                            "runtime_channel": "sip_live",
                            "source": "baresip-media-bridge",
                        },
                    },
                    "await_call_established_for_audio": True,
                    "tx_audio_source_path": "/tmp/binotel-live-tx.wav",
                    "assistant_opening_wav": "/tmp/binotel-opening.wav",
                },
                processed_files=set(),
                state={"turn_index": 0, "segment_buffer": {}},
                settle_seconds=0.0,
                preferred_direction="enc",
            )

            self.assertIsNotNone(selected)
            self.assertEqual(selected[1], caller_dump.name)

    def test_replay_pending_first_turn_retries_when_dump_grows(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-replay-grow-001"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 1500)
            now = time.time()
            import os

            os.utime(dump_path, (now - 10.0, now - 10.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-replay-grow-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [dump_path.name],
                        "pending_snapshot_guard": {dump_path.name: {"size": 1400, "mtime_ms": int((now - 11.0) * 1000)}},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            sentinel = audio_worker_module.AudioWorkerArtifacts(
                session_id="sip-gc-media-replay-grow-001",
                processed_file=dump_path.name,
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            with patch("scripts.binotel_baresip_audio_worker.process_audio_dump", return_value=sentinel) as worker_mock:
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    allow_unstable_snapshot=True,
                )
                self.assertIs(artifact, sentinel)
                worker_mock.assert_called_once()

            with patch("scripts.binotel_baresip_audio_worker.process_audio_dump", return_value=sentinel) as worker_mock:
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    allow_unstable_snapshot=True,
                )
                self.assertIsNone(artifact)
                worker_mock.assert_not_called()

            dump_path.write_bytes(b"R" * 1600)
            os.utime(dump_path, (now - 9.0, now - 9.0))
            with patch("scripts.binotel_baresip_audio_worker.process_audio_dump", return_value=sentinel) as worker_mock:
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    allow_unstable_snapshot=True,
                )
                self.assertIs(artifact, sentinel)
                worker_mock.assert_called_once()

    def test_try_process_pending_first_turn_snapshot_prefers_dec_for_sip_live_dial_out(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-runtime-aware-first-turn"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            assistant_tx_dump = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            caller_dump = dumps_dir / "dump-2026-06-03-21-40-52-dec.wav"
            self._write_test_wav(assistant_tx_dump, duration_frames=8000)
            self._write_test_wav(caller_dump, duration_frames=8000)
            now = time.time()
            import os

            os.utime(assistant_tx_dump, (now - 10.0, now - 10.0))
            os.utime(caller_dump, (now - 9.0, now - 9.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "provider": "binotel-sip-bridge",
                            "session_id": "sip-gc-media-runtime-aware-first-turn",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {
                                "runtime_channel": "sip_live",
                                "source": "baresip-media-bridge",
                            },
                        },
                        "await_call_established_for_audio": True,
                        "tx_audio_source_path": "/tmp/binotel-live-tx.wav",
                        "assistant_opening_wav": "/tmp/binotel-opening.wav",
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [assistant_tx_dump.name, caller_dump.name],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            sentinel = audio_worker_module.AudioWorkerArtifacts(
                session_id="sip-gc-media-runtime-aware-first-turn",
                processed_file=caller_dump.name,
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            with patch("scripts.binotel_baresip_audio_worker.process_audio_dump", return_value=sentinel) as worker_mock:
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="enc",
                    allow_unstable_snapshot=True,
                )

            self.assertIs(artifact, sentinel)
            worker_mock.assert_called_once()
            self.assertEqual(worker_mock.call_args.kwargs["forced_audio_dump"].name, caller_dump.name)

    def test_run_worker_loop_replays_pending_first_turn_even_if_already_marked_processed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-pending-starve-001"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-pending-starve-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [dump_path.name],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [dump_path.name],
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ), patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    poll_interval=0.01,
                    max_iterations=1,
                )

            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].processed_file, dump_path.name)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertNotIn("pending_first_turn_inputs", state)

    def test_pending_snapshot_retry_after_no_artifact_does_not_get_blocked_by_guard(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-pending-snapshot-retry-001"
            dumps_dir = session_dir / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            dump_path = dumps_dir / "rtp-0001-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-pending-snapshot-retry-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [dump_path.name],
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            sentinel = audio_worker_module.AudioWorkerArtifacts(
                session_id="sip-gc-media-pending-snapshot-retry-001",
                processed_file=dump_path.name,
                transcript="Так.",
                assistant_reply="Добре.",
                assistant_mp3_path=session_dir / "media" / "assistant-turn-01.mp3",
                assistant_wav_path=session_dir / "media" / "assistant-turn-01.wav",
                latest_assistant_wav_path=session_dir / "media" / "playback-spool" / "latest-assistant.wav",
                state_path=session_dir / "worker-state.json",
                turns_log_path=session_dir / "worker-turns.jsonl",
            )

            with patch(
                "scripts.binotel_baresip_audio_worker.process_audio_dump",
                side_effect=[None, sentinel],
            ) as worker_mock:
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    allow_unstable_snapshot=True,
                )
                self.assertIsNone(artifact)
                state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
                self.assertNotIn("pending_snapshot_guard", state)

                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    allow_unstable_snapshot=True,
                )
                self.assertIs(artifact, sentinel)
                self.assertEqual(worker_mock.call_count, 2)

    def test_process_audio_dump_emits_dispatch_skipped_when_blocked_by_assistant_playback_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-dispatch-guard-playback-001"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0002-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-dispatch-guard-playback-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 1,
                        "segment_buffer": {},
                        "assistant_playback_until_ts": time.time() + 60.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShouldNotTranscribe
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="enc",
                )

            self.assertIsNone(artifact)
            events = [
                json.loads(line)
                for line in (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            names = [event.get("event") for event in events]
            self.assertIn("transcribe_dispatch_start", names)
            self.assertIn("transcribe_dispatch_skipped", names)
            self.assertNotIn("transcribe_start", names)
            skipped = [event for event in events if event.get("event") == "transcribe_dispatch_skipped"]
            self.assertTrue(any(event.get("reason") == "assistant_playback_window" for event in skipped))

    def test_process_audio_dump_emits_dispatch_skipped_when_blocked_before_accept_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-dispatch-guard-accept-001"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0002-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            accept_after_ts = time.time() + 60.0
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-dispatch-guard-accept-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after_ts,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 1,
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShouldNotTranscribe
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="enc",
                )

            self.assertIsNone(artifact)
            events = [
                json.loads(line)
                for line in (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            names = [event.get("event") for event in events]
            self.assertIn("transcribe_dispatch_start", names)
            self.assertIn("transcribe_dispatch_skipped", names)
            self.assertNotIn("transcribe_start", names)
            skipped = [event for event in events if event.get("event") == "transcribe_dispatch_skipped"]
            self.assertTrue(any(event.get("reason") == "before_accept_window" for event in skipped))

    def test_pending_snapshot_handoff_blocked_by_assistant_playback_window_is_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-dispatch-guard-snapshot-001"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-dispatch-guard-snapshot-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [dump_path.name],
                        "segment_buffer": {},
                        "assistant_playback_until_ts": time.time() + 60.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShouldNotTranscribe
            ):
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="enc",
                    allow_unstable_snapshot=True,
                )

            self.assertIsNone(artifact)
            events = [
                json.loads(line)
                for line in (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            names = [event.get("event") for event in events]
            self.assertIn("pending_snapshot_attempt", names)
            self.assertIn("snapshot_pickup", names)
            self.assertIn("transcribe_dispatch_start", names)
            self.assertIn("transcribe_dispatch_skipped", names)
            self.assertNotIn("transcribe_start", names)
            skipped = [event for event in events if event.get("event") == "transcribe_dispatch_skipped"]
            self.assertTrue(any(event.get("reason") == "assistant_playback_window" for event in skipped))

    def test_discover_audio_dump_allows_first_turn_growing_dump_snapshot_when_unstable(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            candidate = dumps_dir / "dump-2026-06-03-20-00-00-enc.wav"
            self._write_test_wav(candidate, duration_frames=1600)
            now = time.time()
            import os

            os.utime(candidate, (now - 0.05, now - 0.05))
            state: dict[str, object] = {"turn_index": 0, "segment_buffer": {}}
            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata={"accept_audio_after_ts": now - 1.0},
                processed_files=set(),
                state=state,
                settle_seconds=1.0,
                preferred_direction="enc",
            )

            self.assertIsNotNone(selected)
            assert selected is not None
            self.assertTrue(selected[1].startswith(f"{candidate.name}:growing:"))

    def test_is_post_answer_candidate_uses_late_open_margin(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            candidate = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(candidate, duration_frames=8000)
            now = time.time()
            import os

            os.utime(candidate, (now - 1.071, now - 1.071))
            metadata = {
                "call_established_ts": now - 1.0,
                "late_open_release_margin_seconds": 0.25,
            }

            self.assertTrue(audio_worker_module.is_post_answer_candidate(candidate, metadata))

    def test_process_audio_dump_opens_provisional_listen_window_after_rtp_timeout(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008p"
            dumps_dir = session_dir / "baresip-dumps"
            transport_dir = session_dir / "transport-supervisor"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            transport_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            import os

            audio_mtime = now - 5.0
            os.utime(dump_path, (audio_mtime, audio_mtime))
            (transport_dir / "ctrl-events.jsonl").write_text(
                json.dumps(
                    {
                        "ts": now - 4.0,
                        "kind": "message",
                        "event": True,
                        "type": "CALL_RTPESTAB",
                        "param": "audio",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008p",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "await_call_established_for_audio": True,
                        "accept_audio_after_ts": None,
                        "provisional_listen_timeout_seconds": 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            metadata = json.loads((session_dir / "session-bootstrap.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["provisional_accept_source_event"], "CALL_RTPESTAB")
            self.assertEqual(metadata["accept_audio_after_ts"], audio_mtime)
            timeline_events = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn("provisional_accept_window_opened", timeline_events)

    def test_process_audio_dump_does_not_open_provisional_listen_window_for_sip_live_fast_voice(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008pfv"
            dumps_dir = session_dir / "baresip-dumps"
            transport_dir = session_dir / "transport-supervisor"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            transport_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            import os

            audio_mtime = now - 5.0
            os.utime(dump_path, (audio_mtime, audio_mtime))
            (transport_dir / "ctrl-events.jsonl").write_text(
                json.dumps(
                    {
                        "ts": now - 4.0,
                        "kind": "message",
                        "event": True,
                        "type": "CALL_RTPESTAB",
                        "param": "audio",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008pfv",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {
                                "runtime_channel": "sip_live",
                                "fast_voice_policy": "true",
                            },
                        },
                        "await_call_established_for_audio": True,
                        "accept_audio_after_ts": None,
                        "provisional_listen_timeout_seconds": 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            metadata = json.loads((session_dir / "session-bootstrap.json").read_text(encoding="utf-8"))
            self.assertIsNone(metadata["accept_audio_after_ts"])
            timeline_events = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("provisional_accept_window_opened", timeline_events)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "before_accept_window"', turns)

    def test_process_audio_dump_skips_segments_recorded_before_accept_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            now = time.time()
            accept_after = now + 10.0
            old_time = now - 2.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.should_accept_incoming_audio", return_value=True):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertNotIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertIn("rtp-0001-decode.wav", state["segment_buffer"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "before_accept_window"', turns)

    def test_process_audio_dump_releases_buffered_segment_after_accept_window_retry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a-retry"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            accept_after = now - 1.0
            old_time = now - 5.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a-retry",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "before_accept_window",
                                "first_seen_at": now - 4.0,
                                "last_seen_at": now - 1.0,
                                "retry_after_ts": accept_after,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertEqual(state["segment_buffer"], {})
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "before_accept_window"', turns)

    def test_process_audio_dump_releases_late_open_segment_after_call_established(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a-late-open"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            call_established_ts = now - 0.25
            accept_after = now + 3.75
            old_time = call_established_ts - 1.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a-late-open",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "call_established_ts": call_established_ts,
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "before_accept_window",
                                "first_seen_at": old_time,
                                "last_seen_at": now - 0.1,
                                "retry_after_ts": accept_after,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertEqual(state["segment_buffer"], {})
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "before_accept_window"', turns)

    def test_discover_audio_dump_prefers_latest_before_accept_buffer_on_first_turn(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir) / "baresip-dumps"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            dump_three = dumps_dir / "rtp-0003-decode.wav"
            self._write_test_wav(dump_one, duration_frames=8000)
            self._write_test_wav(dump_two, duration_frames=8000)
            self._write_test_wav(dump_three, duration_frames=8000)
            now = time.time()
            call_established_ts = now - 0.25
            accept_after = now + 3.75
            import os

            mtimes = [call_established_ts - 0.20, call_established_ts - 0.10, call_established_ts - 0.02]
            for path, mtime in zip((dump_one, dump_two, dump_three), mtimes, strict=True):
                os.utime(path, (mtime, mtime))

            state = {
                "processed_files": [],
                "turn_index": 0,
                "segment_buffer": {
                    "rtp-0001-decode.wav": {
                        "token": "rtp-0001-decode.wav",
                        "audio_dump": "rtp-0001-decode.wav",
                        "audio_mtime": mtimes[0],
                        "buffer_reason": "before_accept_window",
                        "retry_after_ts": accept_after,
                    },
                    "rtp-0002-decode.wav": {
                        "token": "rtp-0002-decode.wav",
                        "audio_dump": "rtp-0002-decode.wav",
                        "audio_mtime": mtimes[1],
                        "buffer_reason": "before_accept_window",
                        "retry_after_ts": accept_after,
                    },
                    "rtp-0003-decode.wav": {
                        "token": "rtp-0003-decode.wav",
                        "audio_dump": "rtp-0003-decode.wav",
                        "audio_mtime": mtimes[2],
                        "buffer_reason": "before_accept_window",
                        "retry_after_ts": accept_after,
                    },
                },
            }
            metadata = {
                "call_established_ts": call_established_ts,
                "accept_audio_after_ts": accept_after,
            }

            selected = audio_worker_module.discover_audio_dump(
                dumps_dir,
                metadata=metadata,
                processed_files=set(),
                state=state,
                settle_seconds=0.0,
                preferred_direction="decode",
            )

            self.assertIsNotNone(selected)
            _, token = selected
            self.assertEqual(token, "rtp-0003-decode.wav")

    def test_process_audio_dump_does_not_rebuffer_released_before_accept_first_turn_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a-released-first-turn"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            accept_after = now - 1.0
            old_time = now - 5.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a-released-first-turn",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "before_accept_window",
                                "first_seen_at": old_time,
                                "last_seen_at": now - 0.1,
                                "retry_after_ts": accept_after,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}},
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertNotIn("pending_first_turn_inputs", state)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"fallback": true', turns)
            self.assertNotIn('"stage": "first_turn_buffered"', turns)

    def test_process_audio_dump_ignores_released_before_accept_first_turn_noise(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a-released-noise"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            accept_after = now - 1.0
            old_time = now - 5.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a-released-noise",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "before_accept_window",
                                "first_seen_at": old_time,
                                "last_seen_at": now - 0.1,
                                "retry_after_ts": accept_after,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422Noise
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}},
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_noise_ignored"', turns)
            self.assertNotIn('"fallback": true', turns)

    def test_process_audio_dump_ignores_released_before_accept_first_turn_meaningless_tokens(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a-released-meaningless"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            accept_after = now - 1.0
            old_time = now - 5.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a-released-meaningless",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "before_accept_window",
                                "first_seen_at": old_time,
                                "last_seen_at": now - 0.1,
                                "retry_after_ts": accept_after,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422Meaningless
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}},
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_noise_ignored"', turns)
            self.assertNotIn('"fallback": true', turns)

    def test_process_audio_dump_rebuffers_released_before_accept_first_turn_speech_not_recognized(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008a-released-unrecognized"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            next_dump_path = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            self._write_test_wav(next_dump_path, duration_frames=16000)
            now = time.time()
            accept_after = now - 1.0
            old_time = now - 5.0
            import os

            os.utime(dump_path, (old_time, old_time))
            os.utime(next_dump_path, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008a-released-unrecognized",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": accept_after,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "before_accept_window",
                                "first_seen_at": old_time,
                                "last_seen_at": now - 0.1,
                                "retry_after_ts": accept_after,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _FakeBackendAudioWorkerClientReleasedUnrecognizedThenCombinedYes(None)
            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}},
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )
                second_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            self.assertIsNotNone(second_artifact)
            self.assertEqual(second_artifact.transcript, "Так.")
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_grace_buffered"', turns)
            self.assertNotIn('"stage": "first_turn_noise_ignored"', turns)
            self.assertNotIn('"fallback": true', turns)
            self.assertEqual(fake_client.calls[0], "rtp-0001-decode.wav")
            self.assertIn("order-confirmation-rescue-head-1.wav", fake_client.calls)
            self.assertIn("first-turn-buffer.wav", fake_client.calls)

    def test_process_audio_dump_combines_buffered_first_turn_segments(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008b"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=8000)
            self._write_test_wav(dump_two, duration_frames=8000)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time - 1, old_time - 1))
            os.utime(dump_two, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008b",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {"processed_files": ["rtp-0001-decode.wav"], "turn_index": 0, "pending_first_turn_inputs": ["rtp-0001-decode.wav"]},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                wav_path.write_bytes(b"RIFFreply")

            def _fake_append_silence_tail(
                source_wav_path: Path,
                output_wav_path: Path,
                *,
                tail_seconds: float,
                sample_rate: int = 8000,
                channels: int = 1,
            ) -> None:
                output_wav_path.write_bytes(b"RIFFreply-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientBuffered
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            self.assertNotIn("pending_first_turn_inputs", state)
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertIn("rtp-0002-decode.wav", state["processed_files"])

    def test_process_audio_dump_uses_short_playback_tail_for_turn_reply(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008b-tail"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008b-tail",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            recorded_tail_seconds: list[float] = []

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                recorded_tail_seconds.append(tail_seconds)
                latest_wav_path.write_bytes(b"RIFFreply-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(recorded_tail_seconds, [audio_worker_module.TURN_PLAYBACK_TAIL_SECONDS])

    def test_process_audio_dump_publishes_processing_ack_when_tts_is_slow(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-processing-ack"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-processing-ack",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live", "processing_ack_threshold_seconds": 0.01},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            published_sources: list[str] = []

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                published_sources.append(source_wav_path.name)
                latest_wav_path.write_bytes(b"RIFFpublished")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientSlowFinalTts
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            time.sleep(0.35)
            self.assertIsNotNone(artifact)
            self.assertGreaterEqual(len(published_sources), 2)
            self.assertTrue(any("processing-ack-" in name for name in published_sources))
            self.assertTrue(any(name == "assistant-turn-01.wav" for name in published_sources))

    def test_processing_ack_does_not_override_final_reply_wav(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-processing-ack-order"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-processing-ack-order",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live", "processing_ack_threshold_seconds": 0.01},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            published_sources: list[str] = []

            def _fake_processing_ack_wav(*, base_url: str, media_dir: Path, language: str, voice_id: str | None, voice_profile: str | None):
                ack_path = media_dir / "processing-ack" / "processing-ack-uk-voice-001-default.wav"
                ack_path.parent.mkdir(parents=True, exist_ok=True)
                ack_path.write_bytes(b"RIFFack")
                return ack_path, "Секундочку."

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                published_sources.append(source_wav_path.name)
                if "processing-ack-" in source_wav_path.name:
                    latest_wav_path.write_bytes(b"RIFFack-published")
                else:
                    latest_wav_path.write_bytes(b"RIFFfinal-published")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientSlowFinalTts
            ), patch("scripts.binotel_baresip_audio_worker.ensure_processing_ack_wav", _fake_processing_ack_wav), patch(
                "scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            time.sleep(0.35)
            self.assertIsNotNone(artifact)
            self.assertTrue(any("processing-ack-" in name for name in published_sources))
            self.assertEqual(published_sources[-1], "assistant-turn-01.wav")
            self.assertEqual(latest_assistant_wav.read_bytes(), b"RIFFfinal-published")

    def test_processing_ack_uses_language_mode_over_reply_payload_language(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-processing-ack-lang"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            session_id = "sip-gc-media-processing-ack-lang"
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": session_id,
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live", "processing_ack_threshold_seconds": 0.01},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            project_root = Path(tmp_dir) / "project-root"
            session_store = project_root / "data" / "binotel_sip_bridge_sessions"
            session_store.mkdir(parents=True, exist_ok=True)
            (session_store / f"{session_id}.json").write_text(
                json.dumps(
                    {"conversation_state": {"language_mode": "uk", "last_explicit_language": None}},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            observed_languages: list[str] = []

            def _fake_processing_ack_wav(*, base_url: str, media_dir: Path, language: str, voice_id: str | None, voice_profile: str | None):
                observed_languages.append(language)
                ack_path = media_dir / "processing-ack" / "processing-ack-uk-voice-001-default.wav"
                ack_path.parent.mkdir(parents=True, exist_ok=True)
                ack_path.write_bytes(b"RIFFack")
                return ack_path, ""

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                latest_wav_path.write_bytes(b"RIFFpublished")

            with patch.object(audio_worker_module, "PROJECT_ROOT", project_root), patch(
                "scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient
            ), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientRuReply
            ), patch(
                "scripts.binotel_baresip_audio_worker.ensure_processing_ack_wav", _fake_processing_ack_wav
            ), patch(
                "scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            time.sleep(0.35)
            self.assertIsNotNone(artifact)
            self.assertEqual(observed_languages, ["uk"])

    def test_process_audio_dump_skips_processing_ack_when_tts_is_fast(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-processing-ack-fast"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-processing-ack-fast",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live", "processing_ack_threshold_seconds": 0.01},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            published_sources: list[str] = []

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                published_sources.append(source_wav_path.name)
                latest_wav_path.write_bytes(b"RIFFpublished")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            time.sleep(0.02)
            self.assertIsNotNone(artifact)
            self.assertEqual(published_sources, ["assistant-turn-01.wav"])

    def test_first_reply_publish_does_not_wait_on_stale_opening_playback_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-opening-playback-release"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-opening-playback-release",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "segment_buffer": {},
                        "observed_segments": [],
                        "assistant_playback_source": "fallback:opening",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            observed_allow_barge_in: list[bool] = []
            publish_started = {"value": False}

            def _fake_publish(
                source_wav_path: Path,
                latest_wav_path: Path,
                *,
                tail_seconds: float,
                allow_barge_in: bool = False,
                publish_source: str | None = None,
                **_,
            ) -> None:
                if publish_source == "reply":
                    observed_allow_barge_in.append(bool(allow_barge_in))
                latest_wav_path.write_bytes(b"RIFFpublished")

            real_append_timeline_event = audio_worker_module.append_timeline_event

            def _capture_publish_started(session_dir: Path, event: str, *args, **kwargs):
                if event == "publish_latest_assistant_wav_start":
                    publish_started["value"] = True
                return real_append_timeline_event(session_dir, event, *args, **kwargs)

            def _fake_get_assistant_playback_until_ts(state: dict[str, object]) -> float | None:
                if publish_started["value"]:
                    return time.time() + 10.0
                return None

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_timeline_event", _capture_publish_started
            ), patch(
                "scripts.binotel_baresip_audio_worker.get_assistant_playback_until_ts", _fake_get_assistant_playback_until_ts
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(observed_allow_barge_in, [True])

    def test_stale_playback_window_buffer_is_suppressed_after_newer_delivery_turn_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-stale-buffer-suppression"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            older_dump_1 = dumps_dir / "rtp-0005-decode.wav"
            older_dump_2 = dumps_dir / "rtp-0006-decode.wav"
            newer_dump = dumps_dir / "rtp-0007-decode.wav"
            self._write_test_wav(older_dump_1, duration_frames=16000)
            self._write_test_wav(older_dump_2, duration_frames=16000)
            self._write_test_wav(newer_dump, duration_frames=16000)
            now = time.time()
            import os

            assistant_playback_until_ts = now - 1.0
            os.utime(older_dump_1, (now - 10.0, now - 10.0))
            os.utime(older_dump_2, (now - 9.0, now - 9.0))
            os.utime(newer_dump, (now - 2.0, now - 2.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-stale-buffer-suppression",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            state: dict[str, object] = {
                "processed_files": [],
                "turn_index": 1,
                "segment_buffer": {},
                "assistant_playback_until_ts": assistant_playback_until_ts,
            }
            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=older_dump_1.name,
                audio_dump=older_dump_1,
                reason="assistant_playback_window",
                retry_after_ts=assistant_playback_until_ts - 3.0,
            )
            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=older_dump_2.name,
                audio_dump=older_dump_2,
                reason="assistant_playback_window",
                retry_after_ts=assistant_playback_until_ts + 2.0,
            )
            (session_dir / "worker-state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            bridge_session = {"conversation_state": {"stage": "upsell", "order_confirmed": True}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            stored_state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn(older_dump_1.name, stored_state["processed_files"])
            self.assertIn(older_dump_2.name, stored_state["processed_files"])
            self.assertNotIn(older_dump_1.name, stored_state.get("segment_buffer", {}))
            self.assertNotIn(older_dump_2.name, stored_state.get("segment_buffer", {}))
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "suppressed_stale"', journal)
            timeline_events = [
                json.loads(line)
                for line in (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(any(event.get("event") == "stale_buffer_suppressed" for event in timeline_events))

    def test_delivery_stage_does_not_suppress_playback_buffer_when_action_is_ask_delivery(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-playback-buffer-kept"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            older_dump_1 = dumps_dir / "rtp-0005-decode.wav"
            older_dump_2 = dumps_dir / "rtp-0006-decode.wav"
            newer_dump = dumps_dir / "rtp-0007-decode.wav"
            self._write_test_wav(older_dump_1, duration_frames=16000)
            self._write_test_wav(older_dump_2, duration_frames=16000)
            self._write_test_wav(newer_dump, duration_frames=16000)
            now = time.time()
            import os

            os.utime(older_dump_1, (now - 10.0, now - 10.0))
            os.utime(older_dump_2, (now - 9.0, now - 9.0))
            os.utime(newer_dump, (now - 2.0, now - 2.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-playback-buffer-kept",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            state: dict[str, object] = {
                "processed_files": [],
                "turn_index": 3,
                "segment_buffer": {},
                "assistant_playback_until_ts": now - 1.0,
            }
            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=older_dump_1.name,
                audio_dump=older_dump_1,
                reason="assistant_playback_window",
                retry_after_ts=now - 1.0,
            )
            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=older_dump_2.name,
                audio_dump=older_dump_2,
                reason="assistant_playback_window",
                retry_after_ts=now - 1.0,
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            bridge_session = {
                "conversation_state": {
                    "stage": "delivery",
                    "order_confirmed": True,
                    "delivery_confirmed": False,
                    "delivery_method": "ukrposhta",
                }
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientDeliveryAskDelivery
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            stored_state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn(newer_dump.name, stored_state["processed_files"])
            self.assertNotIn(older_dump_1.name, stored_state["processed_files"])
            self.assertNotIn(older_dump_2.name, stored_state["processed_files"])
            self.assertIn(older_dump_1.name, stored_state.get("segment_buffer", {}))
            self.assertIn(older_dump_2.name, stored_state.get("segment_buffer", {}))

    def test_process_audio_dump_suppresses_upsell_replay_buffer_after_close_without_upsell(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-upsell-close-suppresses-buffer"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            older_dump_1 = dumps_dir / "rtp-0005-decode.wav"
            older_dump_2 = dumps_dir / "rtp-0006-decode.wav"
            newer_dump = dumps_dir / "rtp-0007-decode.wav"
            self._write_test_wav(older_dump_1, duration_frames=16000)
            self._write_test_wav(older_dump_2, duration_frames=16000)
            self._write_test_wav(newer_dump, duration_frames=16000)
            now = time.time()
            import os

            os.utime(older_dump_1, (now - 10.0, now - 10.0))
            os.utime(older_dump_2, (now - 9.0, now - 9.0))
            os.utime(newer_dump, (now - 2.0, now - 2.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-upsell-close-suppresses-buffer",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            state: dict[str, object] = {
                "processed_files": [],
                "turn_index": 5,
                "segment_buffer": {},
                "assistant_playback_until_ts": now - 1.0,
            }
            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=older_dump_1.name,
                audio_dump=older_dump_1,
                reason="assistant_playback_window",
                retry_after_ts=now - 1.0,
            )
            audio_worker_module.buffer_segment_for_retry(
                session_dir=session_dir,
                state=state,
                token=older_dump_2.name,
                audio_dump=older_dump_2,
                reason="assistant_playback_window",
                retry_after_ts=now - 1.0,
            )
            (session_dir / "worker-state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            bridge_session = {
                "conversation_state": {"stage": "upsell", "order_confirmed": True, "delivery_confirmed": True, "upsell_offered": True}
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientUpsellCloseWithoutOffer,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            stored_state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn(older_dump_1.name, stored_state["processed_files"])
            self.assertIn(older_dump_2.name, stored_state["processed_files"])
            self.assertNotIn(older_dump_1.name, stored_state.get("segment_buffer", {}))
            self.assertNotIn(older_dump_2.name, stored_state.get("segment_buffer", {}))
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"suggested_action": "close_without_upsell"', turns)
            self.assertEqual(turns.count('"suggested_action": "close_without_upsell"'), 1)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn("stale_buffer_after_upsell_close", journal)

    def test_process_audio_dump_suppresses_duplicate_upsell_close_replay_after_first_close(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-upsell-close-dedup"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            older_dump = dumps_dir / "rtp-0005-decode.wav"
            newer_dump = dumps_dir / "rtp-0007-decode.wav"
            self._write_test_wav(older_dump, duration_frames=16000)
            self._write_test_wav(newer_dump, duration_frames=16000)
            now = time.time()
            import os

            os.utime(older_dump, (now - 10.0, now - 10.0))
            os.utime(newer_dump, (now - 9.0, now - 9.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-upsell-close-dedup",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 5,
                        "segment_buffer": {},
                        "assistant_playback_until_ts": now - 1.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {
                "conversation_state": {"stage": "upsell", "order_confirmed": True, "delivery_confirmed": True, "upsell_offered": True}
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientUpsellCloseWithoutOffer,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                first_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    forced_audio_dump=older_dump,
                )

                self.assertIsNotNone(first_artifact)
                stored_state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
                self.assertIn("last_slot_intent_signature", stored_state)
                self.assertIn(older_dump.name, stored_state.get("processed_files", []))
                self.assertNotIn(newer_dump.name, stored_state.get("processed_files", []))

                audio_worker_module.buffer_segment_for_retry(
                    session_dir=session_dir,
                    state=stored_state,
                    token=newer_dump.name,
                    audio_dump=newer_dump,
                    reason="assistant_playback_window",
                    retry_after_ts=time.time() - 1.0,
                )
                (session_dir / "worker-state.json").write_text(
                    json.dumps(stored_state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                second_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(second_artifact)
            turns_rows = [
                json.loads(line)
                for line in (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            accepted_close = [
                row
                for row in turns_rows
                if row.get("skipped") is not True and row.get("suggested_action") == "close_without_upsell"
            ]
            self.assertEqual(len(accepted_close), 1)
            suppressed_duplicate = [row for row in turns_rows if row.get("stage") == "duplicate_step_replay"]
            self.assertEqual(len(suppressed_duplicate), 1)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "suppressed_duplicate"', journal)
            self.assertIn("duplicate_step_replay", journal)

    def test_process_audio_dump_does_not_suppress_duplicate_delivery_method_entry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-method-entry"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            older_dump = dumps_dir / "rtp-0011-decode.wav"
            newer_dump = dumps_dir / "rtp-0012-decode.wav"
            self._write_test_wav(older_dump, duration_frames=16000)
            self._write_test_wav(newer_dump, duration_frames=16000)
            now = time.time()
            import os

            os.utime(older_dump, (now - 10.0, now - 10.0))
            os.utime(newer_dump, (now - 9.0, now - 9.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-method-entry",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 11,
                        "segment_buffer": {},
                        "assistant_playback_until_ts": now - 1.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {"conversation_state": {"stage": "delivery", "order_confirmed": True, "delivery_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientDeliveryMethodAskDelivery,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                first_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    forced_audio_dump=older_dump,
                )

                self.assertIsNotNone(first_artifact)
                stored_state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
                audio_worker_module.buffer_segment_for_retry(
                    session_dir=session_dir,
                    state=stored_state,
                    token=newer_dump.name,
                    audio_dump=newer_dump,
                    reason="assistant_playback_window",
                    retry_after_ts=time.time() - 1.0,
                )
                (session_dir / "worker-state.json").write_text(
                    json.dumps(stored_state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                second_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(second_artifact)
            turns_rows = [
                json.loads(line)
                for line in (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            suppressed_duplicate = [row for row in turns_rows if row.get("stage") == "duplicate_step_replay"]
            self.assertEqual(len(suppressed_duplicate), 0)

    def test_process_audio_dump_suppresses_duplicate_delivery_confirmation_replay_after_first_confirm(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-confirm-dedup"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            older_dump = dumps_dir / "rtp-0005-decode.wav"
            newer_dump = dumps_dir / "rtp-0007-decode.wav"
            self._write_test_wav(older_dump, duration_frames=16000)
            self._write_test_wav(newer_dump, duration_frames=16000)
            now = time.time()
            import os

            os.utime(older_dump, (now - 10.0, now - 10.0))
            os.utime(newer_dump, (now - 9.0, now - 9.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-confirm-dedup",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 7,
                        "segment_buffer": {},
                        "assistant_playback_until_ts": now - 1.0,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {
                "conversation_state": {"stage": "delivery_confirmation", "order_confirmed": True, "delivery_confirmed": False}
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientConfirmDeliveryCityKryvyiRih,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                first_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    forced_audio_dump=older_dump,
                )

                self.assertIsNotNone(first_artifact)
                stored_state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
                self.assertIn("last_slot_intent_signature", stored_state)
                self.assertIn(older_dump.name, stored_state.get("processed_files", []))
                self.assertNotIn(newer_dump.name, stored_state.get("processed_files", []))

                audio_worker_module.buffer_segment_for_retry(
                    session_dir=session_dir,
                    state=stored_state,
                    token=newer_dump.name,
                    audio_dump=newer_dump,
                    reason="assistant_playback_window",
                    retry_after_ts=time.time() - 1.0,
                )
                (session_dir / "worker-state.json").write_text(
                    json.dumps(stored_state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                second_artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(second_artifact)
            turns_rows = [
                json.loads(line)
                for line in (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            accepted_confirm = [
                row
                for row in turns_rows
                if row.get("skipped") is not True and row.get("suggested_action") == "confirm_delivery_city:Кривий Ріг"
            ]
            self.assertEqual(len(accepted_confirm), 1)
            suppressed_duplicate = [row for row in turns_rows if row.get("stage") == "duplicate_step_replay"]
            self.assertEqual(len(suppressed_duplicate), 1)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "suppressed_duplicate"', journal)
            self.assertIn("duplicate_step_replay", journal)

    def test_process_audio_dump_uses_shorter_tail_for_fast_voice_policy_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-fast-tail"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            dump_path = dumps_dir / "dump-01-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-fast-tail",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"runtime_channel": "sip_live", "fast_voice_policy": "true"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            recorded_tail_seconds: list[float] = []

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                recorded_tail_seconds.append(tail_seconds)
                latest_wav_path.write_bytes(b"RIFFreply-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(recorded_tail_seconds, [audio_worker_module.FAST_VOICE_TURN_PLAYBACK_TAIL_SECONDS])

    def test_process_audio_dump_buffers_ultra_short_first_turn_before_stt(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008c"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_one, duration_frames=800)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008c",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            published: list[bool] = []

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                published.append(True)
                latest_wav_path.write_bytes(b"RIFFfallback")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShouldNotTranscribe
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            self.assertEqual(state["pending_first_turn_inputs"], ["rtp-0001-decode.wav"])
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_short_utterance_buffered"', turns)
            self.assertTrue(published)

    def test_process_audio_dump_fast_accepts_short_confirmation_yes_before_buffering(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008c-fast-yes"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_one, duration_frames=800)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008c-fast-yes",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShortYes
            ) as client_cls, patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "first_turn_short_utterance_buffered"', turns)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn('"event": "transcribe_start"', timeline)
            self.assertIn('"event": "transcribe_end"', timeline)
            self.assertIn('"fast_path": "short_confirmation_best_effort"', timeline)

    def test_process_audio_dump_growing_first_turn_snapshot_creates_snapshot_dir_and_reaches_transcribe(self):
        class _RecordingClient(_FakeBackendAudioWorkerClient):
            def __init__(self, api_client) -> None:
                super().__init__(api_client)
                self.calls: list[dict[str, object]] = []

            def transcribe(
                self,
                *,
                audio_path: Path,
                language: str,
                stage_hint: str | None = None,
                skip_validation: bool = False,
                best_effort: bool = False,
                provider: str | None = None,
            ):
                self.calls.append(
                    {
                        "audio_path": str(audio_path),
                        "language": language,
                        "stage_hint": stage_hint,
                        "skip_validation": skip_validation,
                        "best_effort": best_effort,
                        "provider": provider,
                    }
                )
                return {"transcript": "Так, актуально", "detected_language": language}

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-growing-snapshot"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            import os

            os.utime(dump_path, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-growing-snapshot",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _RecordingClient(None)
            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=None
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                )

            self.assertIsNotNone(artifact)
            self.assertTrue(fake_client.calls)
            self.assertIn("first-turn-snapshots", str(fake_client.calls[0]["audio_path"]))
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn('"event": "first_turn_growing_dump_snapshot"', timeline)
            self.assertIn('"event": "transcribe_start"', timeline)

    def test_process_audio_dump_buffers_growing_first_turn_with_prepared_snapshot_input(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-growing-snapshot-buffered"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            self._write_test_wav(dump_path, duration_frames=800)
            now = time.time()
            import os

            os.utime(dump_path, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-growing-snapshot-buffered",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            published: list[bool] = []

            def _fake_publish(source_wav_path: Path, latest_wav_path: Path, *, tail_seconds: float, **_) -> None:
                published.append(True)
                latest_wav_path.write_bytes(b"RIFFfallback")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=None
            ), patch("scripts.binotel_baresip_audio_worker.publish_latest_assistant_wav", _fake_publish), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            if published:
                self.assertEqual(state["turn_index"], 1)
            else:
                self.assertEqual(state["turn_index"], 0)
            self.assertEqual(len(state["pending_first_turn_inputs"]), 1)
            self.assertTrue(state["pending_first_turn_inputs"][0].startswith("media/first-turn-snapshots/"))
            self.assertTrue((session_dir / state["pending_first_turn_inputs"][0]).exists())

    def test_dialout_first_turn_prefers_raw_rx_slice_over_aggregated_first_turn_buffer(self):
        class _RecordingClient(_FakeBackendAudioWorkerClient):
            def __init__(self, api_client) -> None:
                super().__init__(api_client)
                self.calls: list[str] = []

            def transcribe(
                self,
                *,
                audio_path: Path,
                language: str,
                stage_hint: str | None = None,
                skip_validation: bool = False,
                best_effort: bool = False,
                provider: str | None = None,
            ):
                self.calls.append(str(audio_path))
                assert "first-turn-buffer.wav" not in str(audio_path)
                assert "first-turn-snapshots" in str(audio_path)
                return {"transcript": "Так, актуально", "detected_language": language}

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-dialout-raw-rx"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            enc_path = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            dec_path = dumps_dir / "dump-2026-06-03-21-40-52-dec.wav"
            self._write_test_wav(enc_path, duration_frames=16000)
            self._write_test_wav(dec_path, duration_frames=16000)
            now = time.time()
            import os

            os.utime(enc_path, (now - 5.0, now - 5.0))
            os.utime(dec_path, (now - 5.0, now - 5.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "provider": "binotel-sip-bridge",
                            "session_id": "sip-gc-media-dialout-raw-rx",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"source": "baresip-media-bridge", "runtime_channel": "sip_live"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "hold_audio_source_path": "/tmp/hold.wav",
                        "tx_audio_source_path": "/tmp/tx.wav",
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [enc_path.name],
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _RecordingClient(None)
            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=None
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    forced_audio_dump=dec_path,
                )

            self.assertIsNotNone(artifact)
            self.assertTrue(fake_client.calls)
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn('"event": "first_turn_raw_rx_slice_selected"', timeline)

    def test_dialout_first_turn_raw_rx_slice_uses_dec_token(self):
        class _RecordingClient(_FakeBackendAudioWorkerClient):
            def __init__(self, api_client) -> None:
                super().__init__(api_client)
                self.calls: list[str] = []

            def transcribe(
                self,
                *,
                audio_path: Path,
                language: str,
                stage_hint: str | None = None,
                skip_validation: bool = False,
                best_effort: bool = False,
                provider: str | None = None,
            ):
                self.calls.append(str(audio_path))
                assert "-dec-slice-" in audio_path.name
                return {"transcript": "Так, актуально", "detected_language": language}

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-dialout-raw-rx-dec"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            enc_path = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            dec_path = dumps_dir / "dump-2026-06-03-21-40-52-dec.wav"
            self._write_test_wav(enc_path, duration_frames=16000)
            self._write_test_wav(dec_path, duration_frames=16000)
            now = time.time()
            import os

            os.utime(enc_path, (now - 5.0, now - 5.0))
            os.utime(dec_path, (now - 5.0, now - 5.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "provider": "binotel-sip-bridge",
                            "session_id": "sip-gc-media-dialout-raw-rx-dec",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "metadata": {"source": "baresip-media-bridge", "runtime_channel": "sip_live"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "hold_audio_source_path": "/tmp/hold.wav",
                        "tx_audio_source_path": "/tmp/tx.wav",
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [enc_path.name],
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _RecordingClient(None)
            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=None
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    forced_audio_dump=dec_path,
                )

            self.assertIsNotNone(artifact)
            self.assertTrue(fake_client.calls)

    def test_process_audio_dump_growing_first_turn_snapshot_failure_does_not_fallback_to_raw_dump(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-growing-snapshot-failure"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            import os

            os.utime(dump_path, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-growing-snapshot-failure",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShouldNotTranscribe
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=None
            ), patch(
                "scripts.binotel_baresip_audio_worker.write_wav_slice",
                side_effect=ValueError("fmt chunk and/or data chunk missing"),
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                )

            self.assertIsNone(artifact)
            events = [
                json.loads(line)
                for line in (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            names = [event.get("event") for event in events]
            self.assertIn("transcribe_dispatch_start", names)
            self.assertIn("first_turn_growing_dump_snapshot_failed", names)
            self.assertIn("transcribe_dispatch_skipped", names)
            self.assertIn("dispatch_returned_without_stt", names)
            self.assertNotIn("transcribe_start", names)
            skipped = [event for event in events if event.get("event") == "transcribe_dispatch_skipped"]
            self.assertTrue(any(event.get("reason") == "first_turn_snapshot_failed" for event in skipped))

    def test_try_process_pending_first_turn_snapshot_uses_snapshot_slice_for_forced_replay(self):
        class _RecordingClient(_FakeBackendAudioWorkerClient):
            def __init__(self, api_client) -> None:
                super().__init__(api_client)
                self.calls: list[dict[str, object]] = []

            def transcribe(
                self,
                *,
                audio_path: Path,
                language: str,
                stage_hint: str | None = None,
                skip_validation: bool = False,
                best_effort: bool = False,
                provider: str | None = None,
            ):
                self.calls.append(
                    {
                        "audio_path": str(audio_path),
                        "language": language,
                        "stage_hint": stage_hint,
                        "skip_validation": skip_validation,
                        "best_effort": best_effort,
                        "provider": provider,
                    }
                )
                return {"transcript": "Так, актуально", "detected_language": language}

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-pending-snapshot-slice"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "dump-2026-06-03-21-40-52-enc.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            import os

            os.utime(dump_path, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-pending-snapshot-slice",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 0,
                        "pending_first_turn_inputs": [dump_path.name],
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _RecordingClient(None)
            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=None
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = audio_worker_module.try_process_pending_first_turn_snapshot(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="enc",
                    allow_unstable_snapshot=True,
                )

            self.assertIsNotNone(artifact)
            self.assertTrue(fake_client.calls)
            self.assertIn("first-turn-snapshots", str(fake_client.calls[0]["audio_path"]))

    def test_process_audio_dump_does_not_buffer_1480ms_order_confirmation_short_turn(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008c-order-confirmation-threshold"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=11840)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008c-order-confirmation-threshold",
                            "language": "uk",
                            "speech_config": {
                                "tts_default_voice_id": "voice-001",
                                "stt_provider": "deepgram",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            self.assertNotIn("pending_first_turn_inputs", state)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "first_turn_short_utterance_buffered"', turns)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)

    def test_process_audio_dump_skips_segments_during_assistant_playback(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-009a"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 2
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-009a",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {"processed_files": [], "turn_index": 1, "assistant_playback_until_ts": time.time() + 10.0},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            artifact = process_audio_dump(
                base_url="http://127.0.0.1:8014",
                session_dir=session_dir,
                settle_seconds=1.0,
                preferred_direction="decode",
            )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertNotIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertIn("rtp-0001-decode.wav", state["segment_buffer"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "assistant_playback_window"', turns)

    def test_process_audio_dump_retries_buffered_segment_after_assistant_playback_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-009b-retry"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            now = time.time()
            playback_until = now - 1.0
            old_time = now - 5.0
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-009b-retry",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 1,
                        "assistant_playback_until_ts": playback_until,
                        "segment_buffer": {
                            "rtp-0001-decode.wav": {
                                "token": "rtp-0001-decode.wav",
                                "audio_dump": "rtp-0001-decode.wav",
                                "audio_mtime": old_time,
                                "status": "buffered",
                                "buffer_reason": "assistant_playback_window",
                                "first_seen_at": now - 4.0,
                                "last_seen_at": now - 1.0,
                                "retry_after_ts": playback_until,
                                "expires_at": now + 30.0,
                            }
                        },
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertEqual(state["segment_buffer"], {})
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)

    def test_publish_latest_assistant_wav_waits_for_previous_playback(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            source_wav = tmp_path / "assistant-turn-01.wav"
            latest_wav = tmp_path / "latest-assistant.wav"
            self._write_test_wav(source_wav, duration_frames=8000)
            state = {"assistant_playback_until_ts": time.time() + 0.05}

            def _copy_with_tail(src: Path, dst: Path, *, tail_seconds: float) -> None:
                shutil.copyfile(src, dst)

            started_at = time.time()
            with patch("scripts.binotel_baresip_audio_worker.append_silence_tail", _copy_with_tail):
                audio_worker_module.publish_latest_assistant_wav(
                    source_wav,
                    latest_wav,
                    tail_seconds=0.0,
                    state=state,
                )
            elapsed = time.time() - started_at
            self.assertTrue(elapsed >= 0.03)
            self.assertTrue(latest_wav.exists())

    def test_publish_latest_assistant_wav_bypasses_opening_playback_for_first_reply(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            source_wav = tmp_path / "assistant-turn-01.wav"
            latest_wav = tmp_path / "latest-assistant.wav"
            self._write_test_wav(source_wav, duration_frames=8000)
            state = {
                "assistant_playback_until_ts": time.time() + 10.0,
                "assistant_playback_source": "opening",
                "assistant_playback_set_at": time.time() - 0.5,
            }

            def _copy_with_tail(src: Path, dst: Path, *, tail_seconds: float) -> None:
                shutil.copyfile(src, dst)

            started_at = time.time()
            with patch("scripts.binotel_baresip_audio_worker.append_silence_tail", _copy_with_tail):
                audio_worker_module.publish_latest_assistant_wav(
                    source_wav,
                    latest_wav,
                    tail_seconds=0.0,
                    state=state,
                    allow_barge_in=False,
                    publish_source="reply",
                    turn_index=1,
                )
            elapsed = time.time() - started_at
            self.assertTrue(elapsed < 0.2)
            self.assertTrue(latest_wav.exists())

    def test_publish_latest_assistant_wav_does_not_bypass_active_reply_playback(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            source_wav = tmp_path / "assistant-turn-01.wav"
            latest_wav = tmp_path / "latest-assistant.wav"
            self._write_test_wav(source_wav, duration_frames=8000)
            state = {
                "assistant_playback_until_ts": time.time() + 0.05,
                "assistant_playback_source": "reply",
                "assistant_playback_set_at": time.time(),
            }

            def _copy_with_tail(src: Path, dst: Path, *, tail_seconds: float) -> None:
                shutil.copyfile(src, dst)

            started_at = time.time()
            with patch("scripts.binotel_baresip_audio_worker.append_silence_tail", _copy_with_tail):
                audio_worker_module.publish_latest_assistant_wav(
                    source_wav,
                    latest_wav,
                    tail_seconds=0.0,
                    state=state,
                    allow_barge_in=False,
                    publish_source="reply",
                    turn_index=2,
                )
            elapsed = time.time() - started_at
            self.assertTrue(elapsed >= 0.03)
            self.assertTrue(latest_wav.exists())

    def test_run_worker_loop_buffers_then_processes_segment_after_assistant_playback_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-playback-buffer-then-process"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=16000)
            import os

            start_ts = 1_000_000.0
            playback_until = start_ts + 0.5
            os.utime(dump_path, (start_ts - 10.0, start_ts - 10.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-playback-buffer-then-process",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 1,
                        "assistant_playback_until_ts": playback_until,
                        "segment_buffer": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}
            now = start_ts

            def _fake_time():
                return now

            def _fake_sleep(_):
                nonlocal now
                now = now + 1.0

            with patch("scripts.binotel_baresip_audio_worker.time.time", _fake_time), patch(
                "scripts.binotel_baresip_audio_worker.time.sleep",
                _fake_sleep,
            ), patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClient,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value=bridge_session,
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail",
                self._fake_append_silence_tail,
            ):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    poll_interval=0.01,
                    max_iterations=2,
                )

            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].processed_file, "rtp-0001-decode.wav")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"reason": "assistant_playback_window"', journal)
            self.assertIn('"status": "accepted"', journal)
            self.assertNotIn('"status": "expired"', journal)

    def test_process_audio_dump_does_not_silently_drop_expired_playback_buffer(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-playback-expired"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            now = time.time()
            token = "rtp-0009-decode.wav"
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-playback-expired",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": [],
                        "turn_index": 1,
                        "segment_buffer": {
                            token: {
                                "token": token,
                                "audio_dump": token,
                                "audio_mtime": now - 20.0,
                                "status": "buffered",
                                "buffer_reason": "assistant_playback_window",
                                "first_seen_at": now - 25.0,
                                "last_seen_at": now - 20.0,
                                "retry_after_ts": now - 10.0,
                                "expires_at": now - 1.0,
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            artifact = process_audio_dump(
                base_url="http://127.0.0.1:8014",
                session_dir=session_dir,
                settle_seconds=0.0,
                preferred_direction="decode",
            )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn(token, state["processed_files"])
            self.assertEqual(state["segment_buffer"], {})
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "expired"', journal)
            self.assertIn('"reason": "assistant_playback_window"', journal)
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn('"event": "segment_expired"', timeline)

    def test_process_audio_dump_accepts_short_confirmation_yes_without_validation_failed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-short-yes"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=18000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-short-yes",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientShortYes
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)
            self.assertNotIn('"status": "validation_failed"', journal)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "transcript_validation"', turns)

    def test_process_audio_dump_rescues_short_confirmation_from_ack_only_tail(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-short-tail-yes"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_path, duration_frames=18000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-short-tail-yes",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}
            fake_client = _FakeBackendAudioWorkerClientGreetingThenTailYes(None)

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(artifact.transcript, "Так.")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)
            self.assertNotIn('"status": "validation_failed"', journal)
            timeline = (session_dir / "ingest-timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn("segment_ack_tail_rescued", timeline)
            self.assertEqual(fake_client.calls[0]["audio_path"], "rtp-0001-decode.wav")
            self.assertIn("order-confirmation-head-1.wav", [call["audio_path"] for call in fake_client.calls])
            self.assertIn("order-confirmation-tail-1.wav", [call["audio_path"] for call in fake_client.calls])

    def test_process_audio_dump_soft_retries_first_turn_greeting_ack_and_accepts_next_chunk(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-greeting-soft-retry"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(dump_one, duration_frames=12800)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time - 1, old_time - 1))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-greeting-soft-retry",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                lambda api_client: _FakeBackendAudioWorkerClientFirstGreetingThenYes(api_client),
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                first = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(first)
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn("first_turn_greeting_soft_retry", journal)
            self.assertNotIn('"status": "validation_failed"', journal)

    def test_process_audio_dump_rescues_short_confirmation_after_transcribe_failed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-short-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=6000)
            self._write_test_wav(dump_two, duration_frames=12000)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time - 1, old_time - 1))
            os.utime(dump_two, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-short-rescue",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {"processed_files": ["rtp-0001-decode.wav"], "turn_index": 0, "pending_first_turn_inputs": ["rtp-0001-decode.wav"]},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientTranscribeRescue
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(artifact.transcript, "Так.")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "transcribed"', journal)
            self.assertNotIn('"status": "transcribe_failed"', journal)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"stage": "first_turn_buffered"', turns)

    def test_process_audio_dump_rescues_short_confirmation_after_noise_backchannel_422(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-short-validation-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=6000)
            self._write_test_wav(dump_two, duration_frames=12000)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time - 1, old_time - 1))
            os.utime(dump_two, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-short-validation-rescue",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {"processed_files": ["rtp-0001-decode.wav"], "turn_index": 0, "pending_first_turn_inputs": ["rtp-0001-decode.wav"]},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientValidationRescue
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(artifact.transcript, "Так.")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "transcribed"', journal)
            self.assertNotIn('"status": "transcribe_failed"', journal)

    def test_process_audio_dump_rescues_short_confirmation_after_meaningless_tokens_422(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-short-meaningless-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=6000)
            self._write_test_wav(dump_two, duration_frames=12000)
            old_time = time.time() - 5
            import os

            os.utime(dump_one, (old_time - 1, old_time - 1))
            os.utime(dump_two, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-short-meaningless-rescue",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {"processed_files": ["rtp-0001-decode.wav"], "turn_index": 0, "pending_first_turn_inputs": ["rtp-0001-decode.wav"]},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientMeaninglessTranscribeRescue,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            assert artifact is not None
            self.assertEqual(artifact.transcript, "Так.")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "transcribed"', journal)
            self.assertNotIn('"status": "transcribe_failed"', journal)

    def test_process_audio_dump_rescues_delivery_capture_after_delivery_details_422(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-transcribe-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0003-decode.wav"
            self._write_test_wav(dump_path, duration_frames=12000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-transcribe-rescue",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            bridge_session = {
                "conversation_state": {
                    "stage": "delivery",
                    "order_confirmed": True,
                    "delivery_confirmed": False,
                    "delivery_confirmation_pending": False,
                    "delivery_method": "nova_poshta",
                    "delivery_city": None,
                    "delivery_branch": None,
                    "delivery_address": None,
                }
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientDeliveryTranscribeRescue,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            assert artifact is not None
            self.assertIn("відділення 3", artifact.transcript.lower())
            self.assertEqual(
                _FakeBackendAudioWorkerClientDeliveryTranscribeRescue.last_session_reply_user_message,
                artifact.transcript,
            )
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)
            self.assertIn('"status": "transcribed"', journal)
            self.assertNotIn('"status": "transcribe_failed"', journal)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"fallback": true', turns)

    def test_process_audio_dump_buffers_delivery_capture_digits_after_speech_not_recognized(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-digit-buffer"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=6000)
            self._write_test_wav(dump_two, duration_frames=6000)
            old_time = time.time() - 7
            import os

            os.utime(dump_one, (old_time, old_time))
            now_time = time.time()
            os.utime(dump_two, (now_time, now_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-digit-buffer",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            bridge_session = {
                "conversation_state": {
                    "stage": "delivery",
                    "order_confirmed": True,
                    "delivery_confirmed": False,
                    "delivery_confirmation_pending": False,
                    "delivery_method": "nova_poshta",
                    "delivery_point_type": "pickup_machine",
                    "delivery_city": None,
                    "delivery_branch": None,
                    "delivery_address": None,
                    "delivery_details_uncertain": True,
                }
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientDeliveryDigitBuffer,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact_one = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )
                self.assertIsNone(artifact_one)
                state_after_first = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
                self.assertEqual(state_after_first.get("pending_delivery_capture_inputs"), ["rtp-0001-decode.wav"])

                artifact_two = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact_two)
            assert artifact_two is not None
            self.assertEqual(
                _FakeBackendAudioWorkerClientDeliveryDigitBuffer.last_session_reply_user_message,
                "64268",
            )
            self.assertEqual(artifact_two.transcript, "64268")
            state_after_second = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertNotIn("pending_delivery_capture_inputs", state_after_second)

    def test_process_audio_dump_uses_best_first_turn_transcript_over_call_system_surface(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-first-turn-best-of"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            dump_three = dumps_dir / "rtp-0003-decode.wav"
            self._write_test_wav(dump_one, duration_frames=11200)
            self._write_test_wav(dump_two, duration_frames=11200)
            self._write_test_wav(dump_three, duration_frames=11200)
            base_time = time.time() - 9
            import os

            os.utime(dump_one, (base_time, base_time))
            os.utime(dump_two, (base_time + 1, base_time + 1))
            os.utime(dump_three, (base_time + 2, base_time + 2))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-first-turn-best-of",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "provider": "binotel-sip-bridge",
                            "metadata": {
                                "source": "baresip-media-bridge",
                                "runtime_channel": "sip_live",
                                "stt_provider": "deepgram",
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                        "hold_audio_source_path": "fake-hold.wav",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 0}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}
            _FakeBackendAudioWorkerClientFirstTurnBestOfBuffer.transcribe_call_index = 0

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientFirstTurnBestOfBuffer,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact_one = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )
                self.assertIsNone(artifact_one)
                artifact_two = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )
                self.assertIsNone(artifact_two)
                artifact_three = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact_three)
            assert artifact_three is not None
            self.assertEqual(artifact_three.transcript, "Добрий день!")
            self.assertEqual(
                _FakeBackendAudioWorkerClientFirstTurnBestOfBuffer.last_session_reply_user_message,
                "Добрий день!",
            )
            state_after = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertNotIn("first_turn_best_transcript", state_after)

    def test_process_audio_dump_rescues_short_upsell_confirmation_after_noise_422(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-upsell-short-confirmation-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0007-decode.wav"
            self._write_test_wav(dump_path, duration_frames=8000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-upsell-short-confirmation-rescue",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 5}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            bridge_session = {
                "conversation_state": {
                    "stage": "upsell",
                    "order_confirmed": True,
                    "delivery_confirmed": True,
                    "delivery_method": "nova_poshta",
                    "delivery_city": "Одеса",
                    "delivery_branch": "7",
                    "upsell_offered": True,
                }
            }

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientUpsellShortYesRescue,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            assert artifact is not None
            self.assertEqual(artifact.transcript, "Так.")
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"suggested_action": "accept_upsell"', turns)
            self.assertNotIn('"stage": "input_failure_deferred"', turns)
            self.assertNotIn('"fallback": true', turns)

    def test_process_audio_dump_rescues_actuality_after_reanchor_noise_backchannel_422(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-reanchor-actuality-rescue"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_path, duration_frames=12000)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-reanchor-actuality-rescue",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {"processed_files": ["rtp-0001-decode.wav"], "turn_index": 1},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientValidationRescueActuality,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(artifact.transcript, "Так, актуально.")
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "transcribed"', journal)
            self.assertNotIn('"status": "transcribe_failed"', journal)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"suggested_action": "confirm_order"', turns)

    def test_process_audio_dump_skips_opening_echo_on_first_turn(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-009"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-009",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "conversation_start": {
                                "reply": "Доброго дня, це інтернет-магазин щодо вашого замовлення на Fan AirStyle Basic. Вам зараз зручно коротко підтвердити?"
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientOpeningEcho
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "assistant_echo"', turns)

    def test_process_audio_dump_prefers_decode_direction_over_tx_enc_for_first_turn(self):
        class _DirectionalTranscribeClient(_FakeBackendAudioWorkerClient):
            def __init__(self, api_client) -> None:
                super().__init__(api_client)
                self.transcribe_calls: list[str] = []

            def transcribe(self, **kwargs):
                audio_path = kwargs["audio_path"]
                self.transcribe_calls.append(audio_path.name)
                if "enc" in audio_path.name:
                    return {
                        "transcript": "Доброго дня, це інтернет-магазин щодо вашого замовлення на Fan AirStyle Basic. Вам зараз зручно коротко підтвердити?",
                        "detected_language": kwargs["language"],
                    }
                return {"transcript": "Так.", "detected_language": kwargs["language"]}

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-direction-001"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            enc_dump = dumps_dir / "rtp-0001-enc.wav"
            decode_dump = dumps_dir / "rtp-0001-decode.wav"
            self._write_test_wav(enc_dump, duration_frames=800)
            self._write_test_wav(decode_dump, duration_frames=800)
            old_time = time.time() - 5
            import os

            os.utime(enc_dump, (old_time, old_time))
            os.utime(decode_dump, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-direction-001",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "conversation_start": {
                                "reply": "Доброго дня, це інтернет-магазин щодо вашого замовлення на Fan AirStyle Basic. Вам зараз зручно коротко підтвердити?"
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            bridge_session = {"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}}
            fake_client = _DirectionalTranscribeClient(None)

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload", return_value=bridge_session
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNotNone(artifact)
            self.assertEqual(artifact.processed_file, "rtp-0001-decode.wav")
            self.assertEqual(fake_client.transcribe_calls, ["rtp-0001-decode.wav"])
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertNotIn('"reason": "opening_echo"', journal)

    def test_run_worker_loop_discards_repeated_opening_echo_without_retranscribe_cycle(self):
        class _CountingOpeningEchoClient(_FakeBackendAudioWorkerClientOpeningEcho):
            def __init__(self, api_client) -> None:
                super().__init__(api_client)
                self.transcribe_calls = 0

            def transcribe(self, **kwargs):
                self.transcribe_calls += 1
                return super().transcribe(**kwargs)

        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-009-loop"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_1 = dumps_dir / "rtp-0001-decode.wav"
            dump_2 = dumps_dir / "rtp-0002-decode.wav"
            dump_1.write_bytes(b"R" * 2048)
            dump_2.write_bytes(b"R" * 2048)
            now = time.time()
            import os

            os.utime(dump_1, (now - 6.0, now - 6.0))
            os.utime(dump_2, (now - 5.0, now - 5.0))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-009-loop",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                            "conversation_start": {
                                "reply": "Доброго дня, це інтернет-магазин щодо вашого замовлення на Fan AirStyle Basic. Вам зараз зручно коротко підтвердити?"
                            },
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            fake_client = _CountingOpeningEchoClient(None)

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", lambda api_client: fake_client
            ), patch("scripts.binotel_baresip_audio_worker.time.sleep", lambda _: None):
                results = run_worker_loop(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                    poll_interval=0.01,
                    max_iterations=4,
                )

            self.assertEqual(results, [])
            self.assertEqual(fake_client.transcribe_calls, 2)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            self.assertIn("rtp-0002-decode.wav", state["processed_files"])
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertEqual(journal.count('"reason": "opening_echo"'), 2)

    def test_process_audio_dump_normalizes_delivery_capture_before_validation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-delivery-capture"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0004-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-delivery-capture",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            _FakeBackendAudioWorkerClientDeliveryCapture.last_session_reply_user_message = None

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                wav_path.write_bytes(b"RIFFreply")

            def _fake_append_silence_tail(
                source_wav_path: Path,
                output_wav_path: Path,
                *,
                tail_seconds: float,
                sample_rate: int = 8000,
                channels: int = 1,
            ) -> None:
                output_wav_path.write_bytes(b"RIFFreply-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient",
                _FakeBackendAudioWorkerClientDeliveryCapture,
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={
                    "conversation_state": {
                        "stage": "delivery",
                        "order_confirmed": True,
                        "delivery_confirmed": False,
                        "delivery_confirmation_pending": False,
                        "delivery_method": "ukrposhta",
                        "delivery_city": None,
                        "delivery_branch": None,
                        "delivery_address": None,
                    }
                },
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", _fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", _fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            assert artifact is not None
            self.assertEqual(artifact.transcript, "Кривий ріг п'ятнадцята.")
            self.assertEqual(
                _FakeBackendAudioWorkerClientDeliveryCapture.last_session_reply_user_message,
                "Кривий ріг п'ятнадцята.",
            )
            journal = (session_dir / "segment-journal.jsonl").read_text(encoding="utf-8")
            self.assertIn('"status": "accepted"', journal)
            self.assertNotIn('"status": "validation_failed"', journal)

    def test_process_audio_dump_marks_422_segment_processed_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-004"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-004",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"skipped": true', turns)

    def test_process_audio_dump_publishes_delivery_fallback_after_transcribe_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-005"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-005",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 1, "consecutive_input_failure_count": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 0, "first_turn_failure_count": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                wav_path.write_bytes(b"RIFFfallback")

            def _fake_append_silence_tail(
                source_wav_path: Path,
                output_wav_path: Path,
                *,
                tail_seconds: float,
                sample_rate: int = 8000,
                channels: int = 1,
            ) -> None:
                output_wav_path.write_bytes(b"RIFFfallback-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={
                    "conversation_state": {
                        "order_confirmed": True,
                        "delivery_confirmed": False,
                        "delivery_confirmation_pending": False,
                        "delivery_method": "",
                        "delivery_city": None,
                        "delivery_branch": None,
                        "delivery_address": None,
                    }
                },
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", _fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", _fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            self.assertEqual(latest_assistant_wav.read_bytes(), b"RIFFfallback-tail")
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"fallback": true', turns)
            self.assertIn("Нова пошта чи Укрпошта?", turns)
            self.assertTrue((media_dir / "assistant-turn-01.wav").exists())

    def test_process_audio_dump_publishes_delivery_fallback_after_first_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-005a"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-005a",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={
                    "conversation_state": {
                        "stage": "delivery",
                        "order_confirmed": True,
                        "delivery_confirmed": False,
                        "delivery_method": "nova_poshta",
                    }
                },
            ), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav",
                self._fake_convert,
            ), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail",
                self._fake_append_silence_tail,
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 2)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"fallback": true', turns)
            self.assertNotIn('"stage": "input_failure_deferred"', turns)
            self.assertIn("місто та номер відділення Нової пошти", turns)

    def test_process_audio_dump_publishes_order_confirmation_fallback_after_transcribe_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-006"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-006",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps({"processed_files": [], "turn_index": 0, "first_turn_failure_count": 1}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            def _fake_convert(mp3_path: Path, wav_path: Path, *, sample_rate: int = 8000, channels: int = 1) -> None:
                wav_path.write_bytes(b"RIFFfallback")

            def _fake_append_silence_tail(
                source_wav_path: Path,
                output_wav_path: Path,
                *,
                tail_seconds: float,
                sample_rate: int = 8000,
                channels: int = 1,
            ) -> None:
                output_wav_path.write_bytes(b"RIFFfallback-tail")

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={
                    "conversation_state": {
                        "stage": "order_confirmation",
                        "order_confirmed": False,
                        "delivery_confirmed": False,
                    }
                },
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", _fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", _fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            self.assertEqual(latest_assistant_wav.read_bytes(), b"RIFFfallback-tail")
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"fallback": true', turns)
            self.assertIn("замовлення ще актуальне, так чи ні", turns)

    def test_process_audio_dump_defers_first_turn_fallback_after_first_transcribe_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-010"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            old_time = time.time() - 5
            import os

            os.utime(dump_path, (old_time, old_time))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-010",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}},
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=1.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 0)
            self.assertEqual(state["pending_first_turn_inputs"], ["rtp-0001-decode.wav"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_buffered"', turns)
            self.assertNotIn('"fallback": true', turns)

    def test_process_audio_dump_skips_first_turn_failure_inside_grace_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-011"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_path = dumps_dir / "rtp-0001-decode.wav"
            dump_path.write_bytes(b"R" * 2048)
            now = time.time()
            import os

            os.utime(dump_path, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-011",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": now - 1.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 0)
            self.assertEqual(state["first_turn_failure_count"], 1)
            self.assertEqual(state["pending_first_turn_inputs"], ["rtp-0001-decode.wav"])
            self.assertIn("rtp-0001-decode.wav", state["processed_files"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_grace_buffered"', turns)
            self.assertNotIn('"fallback": true', turns)

    def test_process_audio_dump_publishes_fallback_after_short_buffer_dead_end(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008c-fallback"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=800)
            self._write_test_wav(dump_two, duration_frames=16000)
            now = time.time()
            import os

            os.utime(dump_one, (now - 2, now - 2))
            os.utime(dump_two, (now - 1, now - 1))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008c-fallback",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0001-decode.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0001-decode.wav"],
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientBackchannel
            ), patch(
                "scripts.binotel_baresip_audio_worker.load_bridge_session_payload",
                return_value={"conversation_state": {"stage": "order_confirmation", "order_confirmed": False}},
            ), patch("scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert), patch(
                "scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            self.assertNotIn("pending_first_turn_inputs", state)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"fallback": true', turns)

    def test_process_audio_dump_publishes_fallback_using_real_bridge_session_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-008c-real-fallback"
            dumps_dir = session_dir / "baresip-dumps"
            media_dir = session_dir / "media"
            playback_spool_dir = media_dir / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=800)
            self._write_test_wav(dump_two, duration_frames=16000)
            now = time.time()
            import os

            os.utime(dump_one, (now - 2, now - 2))
            os.utime(dump_two, (now - 1, now - 1))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-008c-real-fallback",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0001-decode.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0001-decode.wav"],
                        "observed_segments": ["rtp-0001-decode.wav"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            project_root = Path(tmp_dir) / "project-root"
            session_store = project_root / "data" / "binotel_sip_bridge_sessions"
            session_store.mkdir(parents=True, exist_ok=True)
            (session_store / "sip-gc-media-008c-real-fallback.json").write_text(
                json.dumps(
                    {
                        "conversation_state": {
                            "stage": "order_confirmation",
                            "order_confirmed": False,
                        }
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClientBackchannel
            ), patch.object(audio_worker_module, "PROJECT_ROOT", project_root), patch(
                "scripts.binotel_baresip_audio_worker.convert_mp3_to_wav", self._fake_convert
            ), patch("scripts.binotel_baresip_audio_worker.append_silence_tail", self._fake_append_silence_tail):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 1)
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"fallback": true', turns)

    def test_process_audio_dump_extends_pending_first_turn_buffer_after_second_grace_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            session_dir = Path(tmp_dir) / "sip-gc-media-011a"
            dumps_dir = session_dir / "baresip-dumps"
            playback_spool_dir = session_dir / "media" / "playback-spool"
            dumps_dir.mkdir(parents=True, exist_ok=True)
            playback_spool_dir.mkdir(parents=True, exist_ok=True)
            latest_assistant_wav = playback_spool_dir / "latest-assistant.wav"
            latest_assistant_wav.write_bytes(b"RIFFopening")
            dump_one = dumps_dir / "rtp-0001-decode.wav"
            dump_two = dumps_dir / "rtp-0002-decode.wav"
            self._write_test_wav(dump_one, duration_frames=16000)
            self._write_test_wav(dump_two, duration_frames=16000)
            now = time.time()
            import os

            os.utime(dump_one, (now - 1, now - 1))
            os.utime(dump_two, (now, now))
            (session_dir / "session-bootstrap.json").write_text(
                json.dumps(
                    {
                        "bootstrap": {
                            "session_id": "sip-gc-media-011a",
                            "language": "uk",
                            "speech_config": {"tts_default_voice_id": "voice-001"},
                        },
                        "accept_audio_after_ts": now - 2.0,
                        "playback_spool_dir": str(playback_spool_dir),
                        "latest_assistant_wav": str(latest_assistant_wav),
                        "baresip_dumps_dir": str(dumps_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (session_dir / "worker-state.json").write_text(
                json.dumps(
                    {
                        "processed_files": ["rtp-0001-decode.wav"],
                        "turn_index": 0,
                        "pending_first_turn_inputs": ["rtp-0001-decode.wav"],
                        "first_turn_failure_count": 1,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch("scripts.binotel_baresip_audio_worker.httpx.Client", _FakeHttpClient), patch(
                "scripts.binotel_baresip_audio_worker.BackendAudioWorkerClient", _FakeBackendAudioWorkerClient422
            ):
                artifact = process_audio_dump(
                    base_url="http://127.0.0.1:8014",
                    session_dir=session_dir,
                    settle_seconds=0.0,
                    preferred_direction="decode",
                )

            self.assertIsNone(artifact)
            state = json.loads((session_dir / "worker-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["turn_index"], 0)
            self.assertEqual(state["first_turn_failure_count"], 2)
            self.assertEqual(state["pending_first_turn_inputs"], ["rtp-0001-decode.wav", "rtp-0002-decode.wav"])
            turns = (session_dir / "worker-turns.jsonl").read_text(encoding="utf-8")
            self.assertIn('"stage": "first_turn_grace_buffered"', turns)
            self.assertNotIn('"fallback": true', turns)

    def test_resolve_stage_hint_returns_delivery_capture_after_method_selected(self):
        self.assertEqual(
            resolve_stage_hint(
                {
                    "conversation_state": {
                        "stage": "delivery",
                        "delivery_method": "nova_poshta",
                        "delivery_confirmation_pending": False,
                    }
                }
            ),
            "delivery_capture",
        )

    def test_resolve_primary_stt_provider_uses_fast_voice_realtime_for_simple_late_stages(self):
        bootstrap = {
            "speech_config": {
                "stt_provider": "deepgram",
                "stt_first_turn_provider": "elevenlabs_realtime",
            },
            "metadata": {
                "runtime_channel": "sip_live",
                "fast_voice_policy": "true",
            },
        }

        self.assertEqual(
            audio_worker_module.resolve_primary_stt_provider(
                bootstrap=bootstrap,
                state={"turn_index": 1},
                bridge_session={"conversation_state": {"stage": "delivery", "order_confirmed": True}},
                stage_hint="delivery",
                default_provider="deepgram",
            ),
            "elevenlabs_realtime",
        )
        self.assertEqual(
            audio_worker_module.resolve_primary_stt_provider(
                bootstrap=bootstrap,
                state={"turn_index": 2},
                bridge_session={"conversation_state": {"stage": "upsell", "delivery_confirmed": True}},
                stage_hint="upsell",
                default_provider="deepgram",
            ),
            "elevenlabs_realtime",
        )
        self.assertEqual(
            audio_worker_module.resolve_primary_stt_provider(
                bootstrap=bootstrap,
                state={"turn_index": 2},
                bridge_session={"conversation_state": {"stage": "delivery", "delivery_method": "nova_poshta"}},
                stage_hint="delivery_capture",
                default_provider="deepgram",
            ),
            "elevenlabs_realtime",
        )


if __name__ == "__main__":
    unittest.main()
