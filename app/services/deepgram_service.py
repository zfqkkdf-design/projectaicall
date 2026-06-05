from __future__ import annotations

import difflib
import io
import re
from urllib.parse import urlencode
import wave

from fastapi import HTTPException

from app.config import Settings
from app.infra.http_clients import get_shared_async_client
from app.infra.http_policy import async_request_with_retries
from app.text_normalizer import normalize_transcript_text, validate_transcript_text


DELIVERY_CITY_KEYTERMS = (
    "Київ",
    "Киев",
    "Львів",
    "Львов",
    "Одеса",
    "Одесса",
    "Харків",
    "Харьков",
    "Дніпро",
    "Днепр",
    "Запоріжжя",
    "Запорожье",
    "Полтава",
    "Вінниця",
    "Винница",
    "Тернопіль",
    "Тернополь",
    "Луцьк",
    "Чернігів",
    "Чернигов",
    "Черкаси",
    "Хмельницький",
    "Хмельницкий",
    "Івано-Франківськ",
    "Ивано-Франковск",
    "Житомир",
    "Ужгород",
    "Рівне",
    "Ровно",
    "Миколаїв",
    "Николаев",
    "Кривий Ріг",
    "Кривой Рог",
)


class DeepgramService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def transcribe(
        self,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "uk",
        stage_hint: str | None = None,
    ) -> tuple[str, str | None]:
        transcript, detected_language, confidence, normalized_stage_hint = await self._select_best_transcript(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            language=language,
            stage_hint=stage_hint,
        )

        if not transcript:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Speech was not recognized. Please speak louder, closer to the microphone, "
                    "and mention city / branch in one short phrase."
                ),
            )

        if self._should_soft_retry_first_turn_greeting_like_transcript(
            transcript=transcript,
            stage_hint=normalized_stage_hint,
            audio_bytes=audio_bytes,
            mime_type=mime_type,
        ):
            raise HTTPException(
                status_code=422,
                detail="Speech was not recognized. Please repeat shortly.",
            )

        if self._should_reject_low_confidence(
            transcript=transcript,
            confidence=confidence,
            requested_language=language,
            detected_language=detected_language,
            stage_hint=normalized_stage_hint,
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    "Recognition confidence is too low. Please repeat the delivery details "
                    "more clearly, for example: 'Нова пошта, Львів, відділення 12'."
                ),
            )

        return transcript, detected_language

    async def transcribe_best_effort(
        self,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "uk",
        stage_hint: str | None = None,
    ) -> tuple[str, str | None]:
        transcript, detected_language, _, _ = await self._select_best_transcript(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            language=language,
            stage_hint=stage_hint,
        )
        return transcript, detected_language

    async def _select_best_transcript(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str,
        stage_hint: str | None,
    ) -> tuple[str, str | None, float | None, str]:
        if not self.settings.deepgram_api_key:
            raise HTTPException(status_code=400, detail="DEEPGRAM_API_KEY is not configured")
        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Audio file is empty")
        if len(audio_bytes) < 256:
            raise HTTPException(
                status_code=422,
                detail="Recording is too short or empty. Please speak for 1-2 seconds and try again.",
            )
        normalized_stage_hint = self._normalize_stage_hint(stage_hint)
        if len(audio_bytes) < 1024 and not self._is_early_short_stage(normalized_stage_hint):
            raise HTTPException(
                status_code=422,
                detail="Recording is too short or empty. Please speak for 1-2 seconds and try again.",
            )

        normalized_mime_type = self._normalize_mime_type(mime_type)
        fast_stage_transcript = await self._maybe_fast_stage_tail_transcript(
            audio_bytes=audio_bytes,
            mime_type=normalized_mime_type,
            language=language,
            stage_hint=normalized_stage_hint,
        )
        if fast_stage_transcript is not None:
            return (*fast_stage_transcript, normalized_stage_hint)
        attempts = []
        for params in self._build_transcription_attempts(language):
            candidate_alternatives = await self._transcribe_once(
                audio_bytes=audio_bytes,
                mime_type=normalized_mime_type,
                params=params,
            )
            for candidate in candidate_alternatives:
                transcript = str(candidate.get("transcript") or "").strip()
                detected_language = candidate.get("detected_language")
                confidence = candidate.get("confidence")
                attempts.append(
                    {
                        "params": params,
                        "transcript": transcript,
                        "detected_language": detected_language,
                        "confidence": confidence,
                        "score": self._score_transcription_attempt(
                            transcript=transcript,
                            detected_language=detected_language,
                            confidence=confidence,
                            requested_language=language,
                            stage_hint=normalized_stage_hint,
                        ),
                    }
                )
                fast_confirmation = self._maybe_fast_accept_order_confirmation_candidate(
                    transcript=transcript,
                    requested_language=language,
                    attempt_language=str(params.get("language") or ""),
                    stage_hint=normalized_stage_hint,
                )
                if fast_confirmation is not None:
                    return fast_confirmation, detected_language, confidence, normalized_stage_hint

        merged_postomat_attempt = self._maybe_merge_delivery_postomat_number_attempt(attempts, language, normalized_stage_hint)
        if merged_postomat_attempt is not None:
            attempts.append(merged_postomat_attempt)

        attempts = self._reevaluate_top_candidates(attempts, normalized_stage_hint)
        best_attempt = max(attempts, key=lambda item: item["score"]) if attempts else None
        transcript = str((best_attempt or {}).get("transcript") or "").strip()
        detected_language = (best_attempt or {}).get("detected_language")
        confidence = (best_attempt or {}).get("confidence")
        transcript, detected_language, confidence = await self._maybe_rescue_order_confirmation_transcript(
            audio_bytes=audio_bytes,
            mime_type=normalized_mime_type,
            language=language,
            stage_hint=normalized_stage_hint,
            transcript=transcript,
            detected_language=detected_language,
            confidence=confidence,
        )
        transcript = self._normalize_order_confirmation_greeting_ack_prefix(
            transcript,
            language=language,
            stage_hint=normalized_stage_hint,
        )
        transcript, detected_language, confidence = await self._maybe_rescue_delivery_city_transcript(
            audio_bytes=audio_bytes,
            mime_type=normalized_mime_type,
            language=language,
            stage_hint=normalized_stage_hint,
            transcript=transcript,
            detected_language=detected_language,
            confidence=confidence,
        )
        transcript = self._normalize_kryvyi_rih_city_surface(
            transcript,
            language=language,
            stage_hint=normalized_stage_hint,
            confidence=confidence,
        )
        transcript = self._normalize_delivery_postomat_number_transcript(
            transcript,
            language=language,
            stage_hint=normalized_stage_hint,
            confidence=confidence,
        )
        return transcript, detected_language, confidence, normalized_stage_hint

    def _maybe_merge_delivery_postomat_number_attempt(
        self,
        attempts: list[dict[str, str | float | None]],
        language: str,
        stage_hint: str | None,
    ) -> dict[str, str | float | None] | None:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if normalized_stage not in {"delivery", "delivery_capture", "delivery_review", "delivery_confirmation"}:
            return None

        ranked = sorted(attempts, key=lambda item: float(item.get("score") or 0.0), reverse=True)
        candidates = ranked[:5]
        if not candidates:
            return None

        keyword_attempts: list[dict[str, str | float | None]] = []
        digit_only_attempts: list[dict[str, str | float | None]] = []
        for item in candidates:
            transcript = str(item.get("transcript") or "").strip()
            lowered = transcript.lower()
            if self._looks_like_money_amount(lowered):
                continue
            cleaned_kw = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered)
            cleaned_kw = re.sub(r"\s{2,}", " ", cleaned_kw).strip()
            if re.search(r"\b(?:поштомат|поштомарт|постамат|постомат|почтомат)\b", cleaned_kw):
                keyword_attempts.append(item)
                continue
            cleaned = re.sub(r"[^\d\s]+", " ", lowered)
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
            if cleaned and re.fullmatch(r"(?:\d{1,3})(?:\s+\d{1,3}){0,4}", cleaned):
                digit_only_attempts.append(item)

        if not keyword_attempts:
            return None

        primary = keyword_attempts[0]
        primary_transcript = str(primary.get("transcript") or "")
        primary_digits = self._postomat_digit_fragments(primary_transcript, prefer_after_keyword=True)
        fragments: list[str] = ["".join(primary_digits)] if primary_digits else []
        for item in keyword_attempts[1:] + digit_only_attempts:
            transcript = str(item.get("transcript") or "")
            parts = self._postomat_digit_fragments(transcript, prefer_after_keyword=False)
            if not parts:
                continue
            joined = "".join(parts)
            if not joined:
                continue
            if any(joined in existing or existing in joined for existing in fragments):
                fragments = [existing for existing in fragments if existing not in joined]
                fragments.append(joined)
                continue
            fragments.append(joined)

        if not fragments:
            return None

        merged = self._merge_digit_fragments_to_five(fragments)
        if not merged:
            return None

        canonical_kw = "Постамат" if (language or "").strip().lower() == "ru" else "Поштомат"
        merged_transcript = f"{canonical_kw} {merged}"
        merged_confidence = max(
            (float(item.get("confidence") or 0.0) for item in candidates if isinstance(item.get("confidence"), (int, float))),
            default=0.0,
        )
        return {
            "params": {"merged": "delivery_postomat_number"},
            "transcript": merged_transcript,
            "detected_language": (language or "").strip().lower() or None,
            "confidence": merged_confidence,
            "score": self._score_transcription_attempt(
                transcript=merged_transcript,
                detected_language=(language or "").strip().lower() or None,
                confidence=merged_confidence,
                requested_language=(language or "").strip().lower() or "uk",
                stage_hint=normalized_stage,
            ),
        }

    def _postomat_digit_fragments(self, transcript: str, *, prefer_after_keyword: bool) -> list[str]:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return []
        keyword_match = re.search(r"\b(?:поштомат|поштомарт|постамат|постомат|почтомат)\b", cleaned)
        target = cleaned
        if prefer_after_keyword and keyword_match:
            target = cleaned[keyword_match.end() :]
        digits = re.findall(r"\d+", target)
        fragments: list[str] = []
        for value in digits:
            value = value.strip()
            if not value or len(value) > 5:
                continue
            fragments.append(value)
        if fragments:
            return fragments
        return self._extract_spoken_digit_fragments(target)

    def _extract_spoken_digit_fragments(self, cleaned_text: str) -> list[str]:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(cleaned_text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return []
        tokens = cleaned.split()
        if not tokens:
            return []

        fragments: list[str] = []
        started = False
        idx = 0
        while idx < len(tokens):
            token = self._normalize_number_token(tokens[idx])
            digit = self._digit_word(token)
            if digit is not None:
                started = True
                fragments.append(digit)
                idx += 1
                continue
            tens = self._tens_word_value(token)
            if tens is not None:
                unit = None
                if idx + 1 < len(tokens):
                    unit = self._digit_word(self._normalize_number_token(tokens[idx + 1]))
                if unit is None:
                    if started:
                        break
                    idx += 1
                    continue
                started = True
                fragments.append(str(tens + int(unit)))
                idx += 2
                continue
            if started:
                break
            idx += 1

        digits = "".join(fragments)
        if not digits or len(digits) > 5:
            return []
        return fragments

    def _looks_like_money_amount(self, lowered_text: str) -> bool:
        cleaned = re.sub(r"[^\w\s.,₴$€]+", " ", str(lowered_text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        currency_markers = (
            "грн",
            "грив",
            "uah",
            "₴",
            "руб",
            "₽",
            "$",
            "usd",
            "eur",
            "€",
        )
        if not any(marker in cleaned for marker in currency_markers):
            return False
        if re.search(r"\b\d{1,3}[.,]\d{3}\b", cleaned):
            return True
        if re.search(r"\b\d{3,6}\b", cleaned):
            return True
        return False

    def _normalize_number_token(self, token: str) -> str:
        return re.sub(r"[’'`]+", "", str(token or "").strip().lower())

    def _digit_word(self, token: str) -> str | None:
        token = self._normalize_number_token(token)
        mapping = {
            "0": "0",
            "нуль": "0",
            "ноль": "0",
            "один": "1",
            "одна": "1",
            "одну": "1",
            "раз": "1",
            "1": "1",
            "два": "2",
            "дві": "2",
            "2": "2",
            "три": "3",
            "3": "3",
            "чотири": "4",
            "четыре": "4",
            "4": "4",
            "пять": "5",
            "5": "5",
            "шість": "6",
            "шесть": "6",
            "6": "6",
            "сім": "7",
            "семь": "7",
            "7": "7",
            "вісім": "8",
            "восемь": "8",
            "8": "8",
            "девять": "9",
            "9": "9",
        }
        return mapping.get(token)

    def _tens_word_value(self, token: str) -> int | None:
        token = self._normalize_number_token(token)
        mapping = {
            "двадцать": 20,
            "двадцять": 20,
            "тридцать": 30,
            "тридцять": 30,
            "сорок": 40,
            "пятдесят": 50,
            "пятьдесят": 50,
            "шестьдесят": 60,
            "шістдесят": 60,
            "семьдесят": 70,
            "сімдесят": 70,
            "восемьдесят": 80,
            "вісімдесят": 80,
            "девяносто": 90,
        }
        return mapping.get(token)

    def _merge_digit_fragments_to_five(self, fragments: list[str]) -> str | None:
        normalized = []
        for fragment in fragments:
            cleaned = re.sub(r"\D+", "", str(fragment or ""))
            if not cleaned or len(cleaned) > 5:
                continue
            normalized.append(cleaned)
        if not normalized:
            return None

        ordered: list[str] = []
        seen: set[str] = set()
        for value in normalized:
            if value in seen:
                continue
            ordered.append(value)
            seen.add(value)

        result = ordered[0]
        if len(result) == 5:
            return result

        for fragment in ordered[1:]:
            if fragment in result:
                continue
            if result in fragment:
                result = fragment
                if len(result) == 5:
                    return result
                if len(result) > 5:
                    return None
                continue

            overlap = 0
            max_overlap = min(len(result), len(fragment))
            for size in range(max_overlap, 0, -1):
                if result.endswith(fragment[:size]):
                    overlap = size
                    break
            merged = result + (fragment[overlap:] if overlap else fragment)
            if len(merged) > 5:
                continue
            result = merged
            if len(result) == 5:
                return result

        return result if len(result) == 5 else None

    def _normalize_kryvyi_rih_city_surface(
        self,
        transcript: str,
        *,
        language: str,
        stage_hint: str | None,
        confidence: float | None,
    ) -> str:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if normalized_stage not in {"delivery", "delivery_capture", "delivery_review", "delivery_confirmation"}:
            return transcript
        raw = str(transcript or "").strip()
        if not raw:
            return transcript
        if isinstance(confidence, (int, float)) and float(confidence) < 0.25:
            return transcript

        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", raw.lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned or len(cleaned.split()) > 5 or re.search(r"\d", cleaned):
            return transcript

        compact = cleaned.replace(" ", "")
        pattern = re.compile(
            r"\b(?:місто|город)?\s*(?:кривий|криви|кривый|кривой|крывый|ревий)\s+(?:ріг|риг|рік|рих|рик|рог)\b",
            flags=re.IGNORECASE,
        )
        if not pattern.search(cleaned) and not re.search(
            r"(?:місто|город)?(?:кривий|криви|кривый|кривой|крывый|ревий)(?:ріг|риг|рік|рих|рик|рог)",
            compact,
        ):
            if re.search(r"\bтвер[іїйи]{0,3}х\b", cleaned) and (
                not isinstance(confidence, (int, float)) or float(confidence) >= 0.35
            ):
                suffix = "." if raw.endswith(".") else ""
                return f"Кривий Ріг{suffix}"
            target_uk = "кривий ріг"
            target_ru = "кривой рог"
            similarity = max(
                difflib.SequenceMatcher(None, cleaned, target_uk).ratio(),
                difflib.SequenceMatcher(None, cleaned, target_ru).ratio(),
            )
            if similarity < 0.8:
                return transcript

        suffix = "." if raw.endswith(".") else ""
        return f"Кривий Ріг{suffix}"

    async def _maybe_fast_stage_tail_transcript(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str,
        stage_hint: str | None,
    ) -> tuple[str, str | None, float | None] | None:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if normalized_stage not in {"order_confirmation", "delivery", "delivery_confirmation", "delivery_review"}:
            return None
        if mime_type != "audio/wav":
            return None
        params = self._build_transcription_params(language)
        attempt_language = str(params.get("language") or "").strip().lower()
        for tail_seconds in (1.2, 1.8):
            tail_audio_bytes = self._extract_wav_tail(audio_bytes, tail_seconds)
            if not tail_audio_bytes:
                continue
            candidate_alternatives = await self._transcribe_once(
                audio_bytes=tail_audio_bytes,
                mime_type=mime_type,
                params=params,
            )
            for candidate in candidate_alternatives:
                transcript = str(candidate.get("transcript") or "").strip()
                detected_language = candidate.get("detected_language")
                confidence = candidate.get("confidence")
                normalized_transcript = self._maybe_fast_accept_short_stage_candidate(
                    transcript=transcript,
                    requested_language=language,
                    attempt_language=attempt_language,
                    stage_hint=normalized_stage,
                    confidence=confidence,
                )
                if normalized_transcript is not None:
                    return normalized_transcript, detected_language, confidence
        return None

    async def _transcribe_once(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        params: dict[str, str],
        extra_query_params: list[tuple[str, str]] | None = None,
    ) -> list[dict[str, str | float | None]]:
        headers = {
            "Authorization": f"Token {self.settings.deepgram_api_key}",
            "Content-Type": mime_type,
        }
        query_params: list[tuple[str, str]] = list(params.items())
        if extra_query_params:
            query_params.extend(extra_query_params)
        url = f"{self.settings.deepgram_base_url}?{urlencode(query_params, doseq=True)}"
        client = get_shared_async_client(self.settings)
        response = await async_request_with_retries(
            client=client,
            method="POST",
            url=url,
            headers=headers,
            content=audio_bytes,
            timeout=90.0,
            max_attempts=self.settings.external_http_max_attempts,
            backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
            jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
            label="deepgram.transcribe",
        )

        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)

        data = response.json()
        results = data.get("results") or {}
        channels = results.get("channels") or []
        alternatives = channels[0].get("alternatives") if channels else []
        candidates: list[dict[str, str | float | None]] = []
        for alternative in (alternatives or [])[:3]:
            transcript = (alternative.get("transcript") or "").strip()
            detected_language = self._resolve_detected_language(alternative.get("detected_language"), params)
            confidence = alternative.get("confidence")
            candidates.append(
                {
                    "transcript": transcript,
                    "detected_language": detected_language,
                    "confidence": confidence,
                }
            )
        if not candidates:
            candidates.append(
                {
                    "transcript": "",
                    "detected_language": self._resolve_detected_language(None, params),
                    "confidence": None,
                }
            )
        return candidates

    def _resolve_detected_language(
        self,
        detected_language: str | None,
        params: dict[str, str],
    ) -> str | None:
        normalized_detected = str(detected_language or "").strip().lower()
        if normalized_detected:
            return normalized_detected
        fallback_language = str(params.get("language") or "").strip().lower()
        return fallback_language or None

    def _build_transcription_attempts(self, language: str) -> list[dict[str, str]]:
        normalized_language = (language or "").strip().lower()
        attempts: list[dict[str, str]] = []
        seen: set[tuple[tuple[str, str], ...]] = set()
        for candidate_language in self._candidate_languages(normalized_language):
            params = self._build_transcription_params(candidate_language)
            marker = tuple(sorted(params.items()))
            if marker in seen:
                continue
            seen.add(marker)
            attempts.append(params)
        return attempts

    def _candidate_languages(self, requested_language: str) -> list[str]:
        if requested_language == "ru":
            return ["ru", "uk"]
        return ["uk", "ru"]

    def _build_transcription_params(self, language: str) -> dict[str, str]:
        normalized_language = (language or "").strip().lower()
        params = {
            "model": self.settings.deepgram_model,
            "smart_format": "true",
            "punctuate": "true",
            "numerals": "true",
        }
        if normalized_language == "ru":
            params["detect_language"] = "false"
            params["language"] = "ru"
            return params
        params["detect_language"] = "false"
        params["language"] = "uk"
        return params

    def _score_transcription_attempt(
        self,
        *,
        transcript: str,
        detected_language: str | None,
        confidence: float | None,
        requested_language: str,
        stage_hint: str | None = None,
    ) -> float:
        normalized = (transcript or "").strip()
        if not normalized:
            return -100.0
        lowered = normalized.lower()
        if self._looks_like_noise_only(lowered):
            return -40.0
        cyrillic_letters = re.findall(r"[А-Яа-яІіЇїЄєҐґ]", normalized)
        latin_letters = re.findall(r"[A-Za-z]", normalized)
        score = 0.0
        if isinstance(confidence, (int, float)):
            score += float(confidence) * 10.0
        if cyrillic_letters:
            score += 4.0
        if latin_letters and not cyrillic_letters:
            score -= 6.0
        if detected_language in {"uk", "ru"}:
            score += 2.0
        if requested_language in {"uk", "ru"} and detected_language == requested_language:
            score += 2.0
        if self._looks_like_short_phone_reply(lowered):
            score += 4.0
        if any(token in lowered for token in ("nova", "nava", "poshta", "ukrposhta")):
            if self._normalize_stage_hint(stage_hint) in {
                "delivery",
                "delivery_capture",
                "delivery_confirmation",
                "delivery_review",
            }:
                score += 1.0
            else:
                score -= 3.0
        score += self._stage_score_bonus(lowered, stage_hint)
        return score

    async def _maybe_rescue_order_confirmation_transcript(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str,
        stage_hint: str | None,
        transcript: str,
        detected_language: str | None,
        confidence: float | None,
    ) -> tuple[str, str | None, float | None]:
        if self._normalize_stage_hint(stage_hint) != "order_confirmation":
            return transcript, detected_language, confidence
        if mime_type != "audio/wav":
            return transcript, detected_language, confidence
        if not self._looks_like_order_confirmation_ack_surface(transcript):
            return transcript, detected_language, confidence
        normalized_current = self._normalize_order_confirmation_rescue_transcript(
            transcript,
            language=language,
        )
        if normalized_current:
            return normalized_current, detected_language, confidence

        best_rescue: tuple[str, str | None, float | None] | None = None
        best_confidence = -1.0
        for tail_seconds in (1.2, 2.0):
            tail_audio_bytes = self._extract_wav_tail(audio_bytes, tail_seconds)
            if not tail_audio_bytes:
                continue
            for params in self._build_transcription_attempts(language):
                candidate_alternatives = await self._transcribe_once(
                    audio_bytes=tail_audio_bytes,
                    mime_type=mime_type,
                    params=params,
                )
                for candidate in candidate_alternatives:
                    candidate_transcript = str(candidate.get("transcript") or "").strip()
                    normalized_candidate = self._normalize_order_confirmation_rescue_transcript(
                        candidate_transcript,
                        language=language,
                    )
                    if not normalized_candidate:
                        continue
                    candidate_confidence = candidate.get("confidence")
                    confidence_value = float(candidate_confidence or 0.0)
                    if confidence_value < 0.72:
                        continue
                    if confidence_value <= best_confidence:
                        continue
                    best_confidence = confidence_value
                    best_rescue = (
                        normalized_candidate,
                        candidate.get("detected_language"),
                        candidate_confidence,
                    )
        if best_rescue is not None:
            return best_rescue
        return transcript, detected_language, confidence

    async def _maybe_rescue_delivery_city_transcript(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str,
        stage_hint: str | None,
        transcript: str,
        detected_language: str | None,
        confidence: float | None,
    ) -> tuple[str, str | None, float | None]:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if normalized_stage not in {"delivery", "delivery_capture"}:
            return transcript, detected_language, confidence
        if "nova-3" not in str(self.settings.deepgram_model or "").strip().lower():
            return transcript, detected_language, confidence
        if not self._should_try_delivery_city_keyterm_rescue(transcript):
            return transcript, detected_language, confidence

        candidate_alternatives = await self._transcribe_once(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            params=self._build_transcription_params(language),
            extra_query_params=[("keyterm", keyterm) for keyterm in DELIVERY_CITY_KEYTERMS],
        )
        best_candidate: tuple[str, str | None, float | None] | None = None
        best_confidence = float(confidence or 0.0) + 0.05
        for candidate in candidate_alternatives:
            candidate_transcript = str(candidate.get("transcript") or "").strip()
            candidate_confidence = candidate.get("confidence")
            confidence_value = float(candidate_confidence or 0.0)
            if confidence_value < 0.72 or confidence_value <= best_confidence:
                continue
            if not self._looks_like_delivery_city_candidate(candidate_transcript, language=language):
                continue
            best_confidence = confidence_value
            best_candidate = (
                candidate_transcript,
                candidate.get("detected_language"),
                candidate_confidence,
            )
        if best_candidate is not None:
            return best_candidate
        return transcript, detected_language, confidence

    def _stage_score_bonus(self, lowered_text: str, stage_hint: str | None) -> float:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if not normalized_stage:
            return 0.0
        if normalized_stage in {"order_confirmation", "greeting"}:
            if self._looks_like_explicit_order_yes(lowered_text):
                return 8.0
            if self._looks_like_short_phone_reply(lowered_text):
                return 5.0
            if self._looks_like_greeting_ack(lowered_text):
                return 7.0
            if self._looks_like_presence_check(lowered_text):
                return 6.0
            return 0.0
        if normalized_stage in {"delivery", "delivery_capture"}:
            return float(self._delivery_entity_score(lowered_text)) * 3.0
        if normalized_stage in {"delivery_confirmation", "delivery_review"}:
            if self._looks_like_explicit_delivery_yes(lowered_text):
                return 8.0
            if self._looks_like_weak_yes(lowered_text):
                return 2.0
            return float(self._delivery_entity_score(lowered_text))
        return 0.0

    def _reevaluate_top_candidates(
        self,
        attempts: list[dict[str, str | float | None]],
        stage_hint: str | None,
    ) -> list[dict[str, str | float | None]]:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if normalized_stage not in {
            "order_confirmation",
            "greeting",
            "delivery",
            "delivery_capture",
            "delivery_confirmation",
            "delivery_review",
        }:
            return sorted(attempts, key=lambda item: float(item.get("score") or 0.0), reverse=True)
        ranked = sorted(attempts, key=lambda item: float(item.get("score") or 0.0), reverse=True)
        top_k = 5 if self._is_early_short_stage(normalized_stage) else 3
        for item in ranked[:top_k]:
            transcript = str(item.get("transcript") or "").lower()
            reevaluation_bonus = 0.0
            if normalized_stage in {"order_confirmation", "greeting"}:
                if self._looks_like_explicit_order_yes(transcript):
                    reevaluation_bonus += 8.0
                if self._looks_like_greeting_ack(transcript):
                    reevaluation_bonus += 7.0
                if self._looks_like_presence_check(transcript):
                    reevaluation_bonus += 6.0
                if self._looks_like_short_phone_reply(transcript):
                    reevaluation_bonus += 3.0
            if normalized_stage in {"delivery", "delivery_capture"}:
                reevaluation_bonus += float(self._delivery_entity_score(transcript)) * 4.0
            if normalized_stage in {"delivery_confirmation", "delivery_review"}:
                if self._looks_like_explicit_delivery_yes(transcript):
                    reevaluation_bonus += 8.0
                elif self._looks_like_weak_yes(transcript):
                    reevaluation_bonus += 2.0
            item["score"] = float(item.get("score") or 0.0) + reevaluation_bonus
        return ranked

    def _delivery_entity_score(self, lowered_text: str) -> int:
        score = 0
        if any(
            token in lowered_text
            for token in (
                "нова пошта",
                "новая почта",
                "укрпошта",
                "укрпочта",
                "укорпошта",
                "поштомат",
                "поштома",
                "поштомарт",
                "постомат",
                "постамат",
                "почтомат",
            )
        ):
            score += 1
        if re.search(r"\b(?:відділення|отделение|поштомат|поштомарт|постамат|постомат|почтомат)\b", lowered_text):
            score += 1
        if re.search(r"\b\d{1,5}\b", lowered_text):
            score += 1
        if re.search(r"\b\d{5}\b", lowered_text):
            score += 1
        if any(token in lowered_text for token in ("вулиц", "улиц", "просп", "бульвар", "район", "біля", "возле")):
            score += 1
        return score

    def _looks_like_explicit_order_yes(self, lowered_text: str) -> bool:
        return any(token in lowered_text for token in ("актуаль", "акуталь", "атонно", "підтвердж", "подтверж"))

    def _looks_like_explicit_delivery_yes(self, lowered_text: str) -> bool:
        return any(token in lowered_text for token in ("все вірно", "все верно", "так вірно", "да верно", "підтверджую", "подтверждаю"))

    def _looks_like_weak_yes(self, lowered_text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered_text)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        tokens = cleaned.split()
        weak_yes_tokens = {"так", "да", "угу", "ага", "добре", "хорошо", "ок", "окей"}
        if len(tokens) <= 3 and all(token in weak_yes_tokens for token in tokens):
            return True
        if len(tokens) == 1 and tokens[0] in {"та", "таа", "тааа", "таааа"}:
            return True
        return False

    def _should_reject_low_confidence(
        self,
        *,
        transcript: str,
        confidence: float | None,
        requested_language: str,
        detected_language: str | None,
        stage_hint: str | None = None,
    ) -> bool:
        if not isinstance(confidence, (int, float)) or confidence >= 0.35:
            return False
        lowered = (transcript or "").strip().lower()
        if self._looks_like_noise_only(lowered):
            return True
        if self._looks_like_short_phone_reply(lowered):
            return False
        if self._normalize_stage_hint(stage_hint) in {
            "delivery",
            "delivery_capture",
            "delivery_confirmation",
            "delivery_review",
        } and self._looks_like_delivery_method_surface(lowered):
            return False
        if self._normalize_stage_hint(stage_hint) in {
            "delivery",
            "delivery_capture",
            "delivery_confirmation",
            "delivery_review",
        } and self._looks_like_delivery_postomat_surface(lowered):
            return False
        if self._is_early_short_stage(stage_hint) and (
            self._looks_like_greeting_ack(lowered)
            or self._looks_like_presence_check(lowered)
            or self._looks_like_weak_yes(lowered)
        ):
            return False
        if requested_language in {"uk", "ru"} and detected_language in {"uk", "ru"}:
            cyrillic_letters = re.findall(r"[А-Яа-яІіЇїЄєҐґ]", transcript)
            if cyrillic_letters:
                return False
        return True

    def _looks_like_short_phone_reply(self, lowered_text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered_text)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        tokens = cleaned.split()
        if len(tokens) > 6:
            return False
        short_reply_markers = {
            "так",
            "да",
            "угу",
            "ага",
            "слухаю",
            "слушаю",
            "алло",
            "аллоу",
            "зручно",
            "удобно",
            "актуально",
            "актуальне",
            "актуален",
            "вы",
            "ви",
            "тут",
            "слышно",
            "чути",
        }
        greeting_ack_markers = {
            "алло",
            "аллоу",
            "слухаю",
            "слушаю",
            "чути",
            "слышно",
        }
        distorted_markers = {
            "атонно",
            "атольно",
            "актонно",
            "актонна",
            "атулно",
            "атульно",
            "атульна",
            "акутально",
            "акутальна",
            "звучно",
            "уха",
        }
        phrase_markers = (
            "вы тут",
            "ви тут",
            "меня слышно",
            "мене чути",
            "как актуал",
            "как я вас",
            "губи тут",
            "я вас уха",
        )
        if any(phrase in cleaned for phrase in phrase_markers):
            return True
        fuzzy_targets = (
            "актуально",
            "актуальне",
            "актуален",
            "слушаю",
            "слухаю",
            "зручно",
            "удобно",
        )
        fuzzy_stems = (
            "актуал",
            "слуш",
            "слух",
            "зруч",
            "удоб",
            "слыш",
            "чут",
            "атон",
            "атоль",
            "акутал",
        )
        for token in tokens:
            if token in short_reply_markers or token in distorted_markers:
                return True
            if token in greeting_ack_markers:
                return True
            if any(token.startswith(stem) for stem in fuzzy_stems):
                return True
            if len(token) < 4:
                continue
            if any(difflib.SequenceMatcher(None, token, target).ratio() >= 0.72 for target in fuzzy_targets):
                return True
        return False

    def _normalize_stage_hint(self, stage_hint: str | None) -> str:
        return str(stage_hint or "").strip().lower()

    def _is_early_short_stage(self, stage_hint: str | None) -> bool:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        return normalized_stage in {"order_confirmation", "greeting"}

    def _wav_duration_seconds(self, audio_bytes: bytes) -> float | None:
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as wav_reader:
                frame_rate = wav_reader.getframerate()
                frames = wav_reader.getnframes()
                if frame_rate <= 0 or frames <= 0:
                    return None
                return float(frames) / float(frame_rate)
        except (wave.Error, EOFError):
            return None

    def _should_soft_retry_first_turn_greeting_like_transcript(
        self,
        *,
        transcript: str,
        stage_hint: str | None,
        audio_bytes: bytes,
        mime_type: str,
    ) -> bool:
        if self._normalize_stage_hint(stage_hint) != "order_confirmation":
            return False
        if self._normalize_mime_type(mime_type) != "audio/wav":
            return False
        lowered = str(transcript or "").strip().lower()
        if not lowered or not self._looks_like_greeting_ack(lowered):
            return False
        if re.search(r"\d", lowered):
            return False
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        tokens = cleaned.split()
        if len(tokens) > 8:
            return False
        duration_seconds = self._wav_duration_seconds(audio_bytes)
        if duration_seconds is None:
            return False
        return duration_seconds <= 2.2

    def _looks_like_greeting_ack(self, lowered_text: str) -> bool:
        return any(
            marker in lowered_text
            for marker in (
                "алло",
                "аллоу",
                "добрий день",
                "доброго дня",
                "добрый день",
                "здравствуйте",
                "здраст",
                "слухаю",
                "слушаю",
                "я вас слухаю",
                "я вас слушаю",
                "слыхно",
                "слышно",
                "чути",
            )
        )

    def _looks_like_order_confirmation_ack_surface(self, transcript: str) -> bool:
        lowered = str(transcript or "").strip().lower()
        if not lowered:
            return False
        if self._looks_like_greeting_ack(lowered):
            return True
        suspicious_patterns = (
            r"\bкак я вас\b",
            r"\bяк я вас\b",
            r"\bкратце\b",
            r"\bслухав\b",
            r"\bслушал\b",
            r"\bвасуха\b",
            r"\bвасух\b",
        )
        if any(re.search(pattern, lowered) for pattern in suspicious_patterns):
            return True
        return lowered.endswith("?") and any(token in lowered for token in ("слухаю", "слушаю"))

    def _maybe_fast_accept_order_confirmation_candidate(
        self,
        *,
        transcript: str,
        requested_language: str,
        attempt_language: str,
        stage_hint: str | None,
    ) -> str | None:
        if self._normalize_stage_hint(stage_hint) != "order_confirmation":
            return None
        if attempt_language != requested_language:
            return None
        lowered = str(transcript or "").strip().lower()
        if lowered and self._looks_like_greeting_ack(lowered):
            return None
        return self._normalize_order_confirmation_head_transcript(transcript, language=requested_language)

    def _maybe_fast_accept_short_stage_candidate(
        self,
        *,
        transcript: str,
        requested_language: str,
        attempt_language: str,
        stage_hint: str | None,
        confidence: float | None = None,
    ) -> str | None:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if attempt_language != requested_language:
            return None
        if normalized_stage == "order_confirmation":
            return self._maybe_fast_accept_order_confirmation_candidate(
                transcript=transcript,
                requested_language=requested_language,
                attempt_language=attempt_language,
                stage_hint=normalized_stage,
            )
        if normalized_stage in {"delivery", "delivery_capture"}:
            return self._normalize_delivery_method_short_transcript(
                transcript,
                language=requested_language,
                confidence=confidence,
            )
        if normalized_stage in {"delivery_confirmation", "delivery_review"}:
            return self._normalize_delivery_confirmation_short_transcript(transcript, language=requested_language)
        return None

    def _looks_like_delivery_method_surface(self, lowered_text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(lowered_text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        has_poshta = any(token in cleaned for token in ("пошт", "почт", "poshta", "posht"))
        has_nova = any(token in cleaned for token in ("нова", "новая", "nova", "nava"))
        has_ukr = any(token in cleaned for token in ("укр", "ukr"))
        return has_poshta and (has_nova or has_ukr)

    def _looks_like_delivery_postomat_surface(self, lowered_text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(lowered_text or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        if self._looks_like_money_amount(cleaned):
            return False
        if not re.search(r"\b(?:поштомат|поштомарт|постамат|постомат|почтомат)\b", cleaned):
            return False
        if re.search(r"\b\d{1,3}\b", cleaned):
            return True
        spoken = self._extract_spoken_digit_fragments(cleaned)
        return bool(spoken and len("".join(spoken)) >= 3)

    def _normalize_delivery_postomat_number_transcript(
        self,
        transcript: str,
        *,
        language: str,
        stage_hint: str | None,
        confidence: float | None,
    ) -> str:
        normalized_stage = self._normalize_stage_hint(stage_hint)
        if normalized_stage not in {"delivery", "delivery_capture", "delivery_review", "delivery_confirmation"}:
            return transcript
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return transcript
        if not re.search(r"\b(?:поштомат|поштомарт|постамат|постомат|почтомат)\b", cleaned):
            return transcript
        if self._looks_like_money_amount(cleaned):
            return transcript
        confidence_value = float(confidence) if isinstance(confidence, (int, float)) else None
        if confidence_value is not None and confidence_value < 0.35:
            return transcript

        def replacer(match: re.Match[str]) -> str:
            chunk = match.group("digits") or ""
            parts = [part for part in chunk.split() if part.isdigit()]
            joined = "".join(parts) if parts else re.sub(r"\D+", "", chunk)
            if len(joined) != 5:
                return match.group(0)
            canonical_kw = "Постамат" if language == "ru" else "Поштомат"
            return f"{canonical_kw} {joined}"

        pattern = re.compile(
            r"\b(?P<kw>поштомат|поштомарт|постамат|постомат|почтомат)\b\s+(?P<digits>(?:\d{1,5}\b|(?:\d{1,3}\s+){1,3}\d{1,3}))\b",
            flags=re.IGNORECASE,
        )
        raw_text = str(transcript or "").strip()
        substituted = pattern.sub(replacer, raw_text)
        if substituted != raw_text:
            return substituted

        fragments = self._postomat_digit_fragments(raw_text, prefer_after_keyword=True)
        merged = self._merge_digit_fragments_to_five(fragments)
        if not merged:
            return substituted
        canonical_kw = "Постамат" if language == "ru" else "Поштомат"
        kw_match = re.search(r"\b(?:поштомат|поштомарт|постамат|постомат|почтомат)\b", raw_text, flags=re.IGNORECASE)
        if not kw_match:
            return substituted
        suffix = "." if raw_text.endswith(".") else ""
        return f"{canonical_kw} {merged}{suffix}"

    def _normalize_delivery_method_short_transcript(
        self,
        transcript: str,
        *,
        language: str,
        confidence: float | None,
    ) -> str | None:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return None
        tokens = cleaned.split()
        if len(tokens) > 4:
            return None

        has_poshta = any(token in cleaned for token in ("пошт", "почт", "poshta", "posht"))
        has_nova = any(
            token in cleaned for token in ("нова", "новая", "nova", "nava", "новою", "новой", "нову")
        ) or any(re.search(r"\bнов\w+", token) for token in tokens)
        has_ukr = any(token in cleaned for token in ("укр", "ukr"))

        nova_phrase = any(token in cleaned for token in ("нова пошта", "новая почта", "nova poshta", "nava poshta"))
        ukr_phrase = any(token in cleaned for token in ("укрпошта", "укрпочта", "укорпошта", "ukrposhta"))

        if (has_nova and has_ukr) or not has_poshta:
            return None

        extra_tokens = {
            "у",
            "в",
            "на",
            "мені",
            "мне",
            "будь",
            "ласка",
            "пожалуйста",
            "угу",
            "ага",
            "так",
            "да",
            "мабуть",
            "можливо",
            "напевно",
            "наверно",
            "типу",
            "начебто",
        }
        has_noise_tail = len(tokens) >= 3 and any(token in extra_tokens for token in tokens[2:])
        confidence_value = float(confidence) if isinstance(confidence, (int, float)) else None
        allow_noisy_commit = confidence_value is None or confidence_value >= 0.55

        if (nova_phrase or (has_nova and has_poshta)) and (not has_noise_tail or allow_noisy_commit):
            return "Новая почта." if language == "ru" else "Нова пошта."
        if (ukr_phrase or (has_ukr and has_poshta)) and (not has_noise_tail or allow_noisy_commit):
            return "Укрпочта." if language == "ru" else "Укрпошта."
        return None

    def _normalize_delivery_confirmation_short_transcript(self, transcript: str, *, language: str) -> str | None:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return None
        if self._looks_like_explicit_delivery_yes(cleaned):
            return "Да, всё верно." if language == "ru" else "Так, все вірно."
        if self._looks_like_weak_yes(cleaned) or cleaned in {"угу", "ага"}:
            return "Да." if language == "ru" else "Так."
        return None

    def _normalize_order_confirmation_rescue_transcript(self, transcript: str, *, language: str) -> str | None:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return None
        explicit_actuality = self._normalize_short_order_actuality_transcript(cleaned, language=language)
        if explicit_actuality:
            return explicit_actuality
        yes_token = "Да." if language == "ru" else "Так."
        if re.search(r"^(?:так|да|угу|ага)\s+я\s+(?:ва[мс]\s+)?(?:ось\s+|вот\s+)?(?:слухав|слушал)\b", cleaned):
            return yes_token
        if re.search(r"^(?:так|да|угу|ага)\s+я\s+ва[мс]\s+куплю\b", cleaned):
            return yes_token
        if cleaned in {"угу", "ага"}:
            return yes_token
        return None

    def _normalize_order_confirmation_head_transcript(self, transcript: str, *, language: str) -> str | None:
        raw = str(transcript or "").strip()
        if not raw:
            return None
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return None

        def ensure_sentence(value: str) -> str:
            trimmed = value.strip()
            if not trimmed:
                return trimmed
            if trimmed[-1] in ".!?":
                return trimmed
            return f"{trimmed}."

        explicit_actuality = self._normalize_short_order_actuality_transcript(cleaned, language=language)
        if explicit_actuality:
            return explicit_actuality
        if re.search(
            r"^(?:так|да|угу|ага)\b.*\b(?:можу|могу|можна)\s+(?:говорити|говорить|розмовляти|разговаривать)\b",
            cleaned,
        ):
            return ensure_sentence(raw)
        if (
            re.search(r"\bзамовлен\w*\b", cleaned)
            and re.search(r"\bактуаль\w*\b", cleaned)
            and not re.search(r"\bне\s*актуаль\w*\b", cleaned)
            and not re.search(r"\bнеактуаль\w*\b", cleaned)
        ):
            return ensure_sentence(raw)
        if self._looks_like_greeting_ack(cleaned):
            return None
        yes_token = "Да." if language == "ru" else "Так."
        tokens = cleaned.split()
        if tokens[:1] not in (["так"], ["да"]):
            return None
        if len(tokens) == 1:
            return yes_token
        if len(tokens) == 2 and tokens[1] == "я":
            return yes_token
        return None

    def _normalize_order_confirmation_greeting_ack_prefix(
        self,
        transcript: str,
        *,
        language: str,
        stage_hint: str | None,
    ) -> str:
        if self._normalize_stage_hint(stage_hint) != "order_confirmation":
            return transcript
        raw = str(transcript or "").strip()
        if not raw:
            return transcript
        lowered = raw.lower()
        if not self._looks_like_greeting_ack(lowered):
            return transcript
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return transcript
        if not re.match(r"^(?:так|да|угу|ага)\b", cleaned):
            return transcript
        stripped = re.sub(r"^(?:так|да|угу|ага)\b[\s,.:;!?-]*", "", raw, flags=re.IGNORECASE).strip()
        if not stripped:
            return transcript
        if stripped[0].islower():
            stripped = stripped[0].upper() + stripped[1:]
        if stripped[-1] not in ".!?":
            stripped += "."
        return stripped

    def _normalize_short_order_actuality_transcript(self, cleaned: str, *, language: str) -> str | None:
        actuality_patterns = (
            r"^(?:так|да|угу|ага)\s+актуаль\w*$",
            r"^(?:так|да|угу|ага)\s+акуталь\w*$",
            r"^актуаль\w*$",
            r"^акуталь\w*$",
        )
        if any(re.search(pattern, cleaned) for pattern in actuality_patterns):
            return "Да, актуально." if language == "ru" else "Так, актуально."
        return None

    def resolve_order_confirmation_ambiguity(
        self,
        *,
        primary_transcript: str,
        head_transcripts: list[str],
        language: str,
    ) -> str | None:
        if not self._looks_like_order_confirmation_ack_surface(primary_transcript):
            return None
        for transcript in head_transcripts:
            normalized = self._normalize_order_confirmation_head_transcript(transcript, language=language)
            if normalized:
                return normalized
        return None

    def resolve_short_confirmation_from_head_transcripts(
        self,
        *,
        head_transcripts: list[str],
        language: str,
    ) -> str | None:
        for transcript in head_transcripts:
            normalized = self._normalize_order_confirmation_head_transcript(transcript, language=language)
            if normalized:
                return normalized
        return None

    def _looks_like_presence_check(self, lowered_text: str) -> bool:
        return any(
            marker in lowered_text
            for marker in (
                "ви тут",
                "вы тут",
                "мене чути",
                "меня слышно",
                "тут",
            )
        )

    def _looks_like_noise_only(self, lowered_text: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered_text)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return True
        tokens = cleaned.split()
        if len(tokens) > 3:
            return False
        noise_tokens = {"шум", "ээ", "ее", "мм", "м", "а", "э"}
        return all(token in noise_tokens for token in tokens)

    def _should_try_delivery_city_keyterm_rescue(self, transcript: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", str(transcript or "").lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned or len(cleaned.split()) > 4 or re.search(r"\d", cleaned):
            return False
        if any(
            marker in cleaned
            for marker in (
                "нова пошта",
                "новая почта",
                "укрпошта",
                "укрпочта",
                "відділення",
                "отделение",
                "поштомат",
                "поштома",
                "вулиц",
                "улиц",
                "просп",
                "бульвар",
            )
        ):
            return False
        if any(marker in cleaned for marker in ("дома", "вдома", "вы дома", "ви дома", "вы тут", "ви тут")):
            return True
        return cleaned.endswith("?") or self._looks_like_short_phone_reply(cleaned)

    def _looks_like_delivery_city_candidate(self, transcript: str, *, language: str) -> bool:
        normalized_transcript = normalize_transcript_text(transcript, language)
        validation_error = validate_transcript_text(
            normalized_transcript,
            language,
            stage_hint="delivery_capture",
        )
        if validation_error is not None:
            return False
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_transcript.lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned or len(cleaned.split()) > 4 or re.search(r"\d", cleaned):
            return False
        if any(
            marker in cleaned
            for marker in (
                "нова пошта",
                "новая почта",
                "укрпошта",
                "укрпочта",
                "відділення",
                "отделение",
                "поштомат",
                "поштома",
                "вулиц",
                "улиц",
                "просп",
                "бульвар",
                "дома",
                "вдома",
            )
        ):
            return False
        return True

    def _extract_wav_tail(self, audio_bytes: bytes, tail_seconds: float) -> bytes | None:
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as wav_reader:
                frame_rate = wav_reader.getframerate()
                total_frames = wav_reader.getnframes()
                if frame_rate <= 0 or total_frames <= 0:
                    return None
                tail_frames = min(total_frames, max(1, int(frame_rate * tail_seconds)))
                if tail_frames >= total_frames:
                    return audio_bytes
                wav_reader.setpos(max(0, total_frames - tail_frames))
                frames = wav_reader.readframes(tail_frames)
                output = io.BytesIO()
                with wave.open(output, "wb") as wav_writer:
                    wav_writer.setparams(wav_reader.getparams())
                    wav_writer.writeframes(frames)
        except (wave.Error, EOFError):
            return None
        return output.getvalue()

    def _normalize_mime_type(self, mime_type: str | None) -> str:
        value = (mime_type or "").split(";")[0].strip().lower()
        if not value:
            return "audio/webm"
        if value in {"audio/webm", "audio/mp4", "audio/mpeg", "audio/wav", "audio/ogg"}:
            return value
        if value.startswith("audio/"):
            return value
        return "audio/webm"
