from __future__ import annotations

import re


UK_UNITS_MASC = (
    "нуль",
    "один",
    "два",
    "три",
    "чотири",
    "п'ять",
    "шість",
    "сім",
    "вісім",
    "дев'ять",
)
UK_UNITS_FEM = (
    "нуль",
    "одна",
    "дві",
    "три",
    "чотири",
    "п'ять",
    "шість",
    "сім",
    "вісім",
    "дев'ять",
)
UK_TEENS = (
    "десять",
    "одинадцять",
    "дванадцять",
    "тринадцять",
    "чотирнадцять",
    "п'ятнадцять",
    "шістнадцять",
    "сімнадцять",
    "вісімнадцять",
    "дев'ятнадцять",
)
UK_TENS = (
    "",
    "",
    "двадцять",
    "тридцять",
    "сорок",
    "п'ятдесят",
    "шістдесят",
    "сімдесят",
    "вісімдесят",
    "дев'яносто",
)
UK_HUNDREDS = (
    "",
    "сто",
    "двісті",
    "триста",
    "чотириста",
    "п'ятсот",
    "шістсот",
    "сімсот",
    "вісімсот",
    "дев'ятсот",
)

RU_UNITS_MASC = (
    "ноль",
    "один",
    "два",
    "три",
    "четыре",
    "пять",
    "шесть",
    "семь",
    "восемь",
    "девять",
)
RU_UNITS_FEM = (
    "ноль",
    "одна",
    "две",
    "три",
    "четыре",
    "пять",
    "шесть",
    "семь",
    "восемь",
    "девять",
)
RU_TEENS = (
    "десять",
    "одиннадцать",
    "двенадцать",
    "тринадцать",
    "четырнадцать",
    "пятнадцать",
    "шестнадцать",
    "семнадцать",
    "восемнадцать",
    "девятнадцать",
)
RU_TENS = (
    "",
    "",
    "двадцать",
    "тридцать",
    "сорок",
    "пятьдесят",
    "шестьдесят",
    "семьдесят",
    "восемьдесят",
    "девяносто",
)
RU_HUNDREDS = (
    "",
    "сто",
    "двести",
    "триста",
    "четыреста",
    "пятьсот",
    "шестьсот",
    "семьсот",
    "восемьсот",
    "девятьсот",
)

DISTORTED_ORDER_CONFIRMATION_MARKERS = (
    "атонно",
    "атольно",
    "актонно",
    "актонна",
    "атулно",
    "атульно",
    "атульна",
    "акутально",
    "акутальна",
)


def normalize_tts_text(text: str, language: str = "uk") -> str:
    normalized = text.strip()
    if not normalized:
        return normalized

    replacements = [
        (r"\bAI\b", "ей-ай" if language == "ru" else "ей-ай"),
        (r"\bAirStyle\b", "ЕйрСтайл"),
        (r"\bBasic\b", "Бейсік"),
        (r"\bPro\b", "Про"),
        (r"\bУкрпочта\b", "Укрпочта"),
        (r"\bУкрпошта\b", "Укрпошта"),
        (r"\bНовая почта\b", "Новая почта"),
        (r"\bНова пошта\b", "Нова пошта"),
    ]
    for pattern, repl in replacements:
        normalized = re.sub(pattern, repl, normalized, flags=re.IGNORECASE)

    normalized = re.sub(
        r"(?<!\w)(\d[\d\s]{0,11})\s*(грн\.?|гривень|гривни|гривня|гривні)(?!\w)",
        lambda match: _expand_currency(match.group(1), language),
        normalized,
        flags=re.IGNORECASE,
    )
    normalized = re.sub(
        r"(?<![\w/])(\d{1,6})(?![\w/])",
        lambda match: _expand_number(match.group(1), language),
        normalized,
    )
    normalized = re.sub(r"\s{2,}", " ", normalized)
    return normalized


def normalize_transcript_text(text: str, language: str = "uk") -> str:
    normalized = text.strip()
    if not normalized:
        return normalized

    normalized = normalized.replace("’", "'").replace("`", "'")
    normalized = re.sub(r"[ \t]{2,}", " ", normalized)
    normalized = re.sub(r"\s+([,.;:!?])", r"\1", normalized)

    replacements = [
        (r"\b(?:nova|nava)\s+(?:poshta|posta|postha|postma|pochta)\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bukr\s*(?:poshta|posta|postha|pochta)\b", "укрпошта" if language != "ru" else "укрпочта"),
        (r"\bкривий\s+р[іи]к\b", "кривий ріг"),
        (r"\bкривой\s+ро[кг]\b", "кривой рог"),
        (r"\bнова\s*пошта\b", "нова пошта"),
        (r"\bнова\s*почта\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bновой\s*пошти\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bновой\s*поште\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bну\s+[ая]\s+пошта\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bну\s+[ая]\s+почта\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bну+\s*,?\s*пошт[ао]+(?:[ао]+)?\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bну+\s*,?\s*почт[ао]+(?:[ао]+)?\b", "нова пошта" if language != "ru" else "новая почта"),
        (r"\bновая\s*почта\b", "новая почта"),
        (r"\bукр\s*пошта\b", "укрпошта"),
        (r"\bукр\s*почта\b", "укрпочта"),
        (r"\bвідєлення\b", "відділення"),
        (r"\bотдєление\b", "отделение"),
        (r"\bотдиление\b", "отделение"),
        (r"\bвідділення\s+номер\s+(\d+)\b", r"відділення \1"),
        (r"\bвідєлення\s+номер\s+(\d+)\b", r"відділення \1"),
        (r"\bномер\s+відділення\s+(\d+)\b", r"відділення \1"),
        (r"\bотделение\s+номер\s+(\d+)\b", r"отделение \1"),
        (r"\bотдєление\s+номер\s+(\d+)\b", r"отделение \1"),
        (r"\bотдиление\s+номер\s+(\d+)\b", r"отделение \1"),
        (r"\bномер\s+отделения\s+(\d+)\b", r"отделение \1"),
        (r"\bпоштомат\s+номер\s+(\d+)\b", r"поштомат \1"),
    ]
    for pattern, repl in replacements:
        normalized = re.sub(pattern, repl, normalized, flags=re.IGNORECASE)

    normalized = _normalize_short_phone_reply_text(normalized, language)
    normalized = re.sub(r"\s{2,}", " ", normalized).strip(" ,")
    if normalized:
        normalized = normalized[0].upper() + normalized[1:]
    return normalized


def _normalize_stage_hint(stage_hint: str | None) -> str | None:
    normalized = str(stage_hint or "").strip().lower()
    return normalized or None


def _looks_like_short_explicit_confirmation_yes(tokens: list[str], *, stage_hint: str | None) -> bool:
    normalized_stage = _normalize_stage_hint(stage_hint)
    if normalized_stage not in {"order_confirmation", "delivery_confirmation", "upsell"}:
        return False
    return len(tokens) == 1 and tokens[0] in {"так", "да"}


def validate_transcript_text(text: str, language: str = "uk", stage_hint: str | None = None) -> str | None:
    normalized = (text or "").strip()
    if not normalized:
        return "Empty transcript after normalization."

    lowered = normalized.lower()
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", lowered)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return "Transcript contains no meaningful tokens."

    tokens = cleaned.split()
    if not tokens:
        return "Transcript contains no tokens."

    noise_tokens = {
        "а",
        "ага",
        "алло",
        "аллоу",
        "да",
        "добре",
        "угу",
        "ок",
        "окей",
        "слухаю",
        "слушаю",
        "так",
    }
    meaningful_tokens = [token for token in tokens if token not in noise_tokens and len(token) >= 2]
    has_digits = any(any(char.isdigit() for char in token) for token in tokens)
    if _looks_like_short_explicit_confirmation_yes(tokens, stage_hint=stage_hint):
        return None
    if not meaningful_tokens and not has_digits:
        return "Transcript looks like noise or backchannel speech."
    if language in {"uk", "ru"}:
        cyrillic_letters = re.findall(r"[А-Яа-яІіЇїЄєҐґ]", normalized)
        latin_letters = re.findall(r"[A-Za-z]", normalized)
        if not cyrillic_letters and latin_letters and not has_digits:
            return "Transcript language does not match the expected phone channel."
    normalized_stage = _normalize_stage_hint(stage_hint)
    if normalized_stage == "delivery_capture":
        currency_markers = (
            "грн",
            "грив",
            "uah",
            "₴",
            "руб",
            "₽",
            "usd",
            "eur",
            "$",
            "€",
        )
        if any(marker in lowered for marker in currency_markers) and re.search(r"\b\d{1,3}[.,]\d{3}\b", lowered):
            return "Transcript looks like a price amount, not a delivery detail."

        def _has_long_char_run(token: str) -> bool:
            return bool(re.search(r"(.)\1{2,}", token))

        delivery_markers = (
            "нова пошта",
            "новая почта",
            "укрпошта",
            "укрпочта",
            "поштомат",
            "поштома",
            "постомат",
            "почтомат",
            "відділення",
            "отделение",
            "вулиц",
            "улиц",
            "просп",
            "бульвар",
            "буд",
            "дом",
        )
        has_delivery_marker = any(marker in lowered for marker in delivery_markers) or bool(
            re.search(
                r"\b(?:нов\w*\s+(?:пошт|почт)\w*|(?:укр|укрп)\w*(?:пошт|почт)\w*|(?:nova|nava)\s+posht\w*)\b",
                lowered,
            )
        )
        looks_like_short_city_reply = 1 <= len(meaningful_tokens) <= 2
        city_prefix_markers = {"місто", "город", "м.", "село", "селище", "смт", "пгт"}
        looks_like_city_prefixed_reply = (
            len(meaningful_tokens) <= 4
            and tokens
            and tokens[0] in city_prefix_markers
            and len(meaningful_tokens) >= 2
        )
        ordinal_branch_pattern = re.compile(
            r"^(?:"
            r"перш(?:е|ий|а)|друг(?:е|ий|а)|трет(?:є|ій|я)|четверт(?:е|ий|а)|"
            r"п'ят(?:е|ий|а)|шост(?:е|ий|а)|сьом(?:е|ий|а)|восьм(?:е|ий|а)|"
            r"дев'ят(?:е|ий|а)|десят(?:е|ий|а)|одинадцят(?:е|ий|а)|"
            r"дванадцят(?:е|ий|а)|тринадцят(?:е|ий|а)|чотирнадцят(?:е|ий|а)|"
            r"п'ятнадцят(?:е|ий|а)|шістнадцят(?:е|ий|а)|сімнадцят(?:е|ий|а)|"
            r"вісімнадцят(?:е|ий|а)|дев'ятнадцят(?:е|ий|а)|"
            r"перв(?:ое|ый|ая)|втор(?:ое|ой|ая)|треть(?:е|ий|я)|четверт(?:ое|ый|ая)|"
            r"пят(?:ое|ый|ая)|шест(?:ое|ой|ая)|седьм(?:ое|ой|ая)|восьм(?:ое|ой|ая)|"
            r"девят(?:ое|ый|ая)|десят(?:ое|ый|ая)|одиннадцат(?:ое|ый|ая)|"
            r"двенадцат(?:ое|ый|ая)|тринадцат(?:ое|ый|ая)|четырнадцат(?:ое|ый|ая)|"
            r"пятнадцат(?:ое|ый|ая)|шестнадцат(?:ое|ый|ая)|семнадцат(?:ое|ый|ая)|"
            r"восемнадцат(?:ое|ый|ая)|девятнадцат(?:ое|ый|ая)"
            r")$",
            flags=re.IGNORECASE,
        )
        looks_like_city_with_ordinal_branch = (
            2 <= len(meaningful_tokens) <= 4
            and any(ordinal_branch_pattern.fullmatch(token) for token in meaningful_tokens)
        )
        if (
            not has_digits
            and not has_delivery_marker
            and len(meaningful_tokens) == 1
            and _has_long_char_run(meaningful_tokens[0])
        ):
            return "Transcript looks like stretched filler speech, not a delivery detail."
        if (
            not has_digits
            and not has_delivery_marker
            and not looks_like_short_city_reply
            and not looks_like_city_prefixed_reply
            and not looks_like_city_with_ordinal_branch
        ):
            return "Transcript does not contain enough delivery details."
    return None


def _normalize_short_phone_reply_text(text: str, language: str) -> str:
    stripped = text.strip()
    cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", stripped.lower())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return stripped

    tokens = cleaned.split()
    if len(tokens) > 6:
        return stripped

    if "губи тут" in cleaned or "вы тут" in cleaned or "ви тут" in cleaned:
        return "Вы тут?" if language == "ru" else "Ви тут?"

    if "как я вас" in cleaned or "я вас уха" in cleaned:
        return "Да, я вас слушаю." if language == "ru" else "Так, я вас слухаю."

    if "я вам плохо" in cleaned:
        return "Я вас плохо слышу." if language == "ru" else "Я вас погано чую."

    if "звучно" in cleaned:
        return "Да, удобно." if language == "ru" else "Так, зручно."

    if re.search(
        r"\b(?:нова|ново|мова|два|ну(?:\s+[ая])?)\s+(?:пош[кутуйл]\w*|пост\w*)\b|\bновоп(?:ост|ошт)\w*\b",
        cleaned,
    ):
        has_digits = any(char.isdigit() for char in cleaned)
        has_delivery_marker = any(marker in cleaned for marker in ("відділен", "отдел", "поштомат", "постомат"))
        filler_tokens = {"нова", "новая", "ново", "мова", "два", "ну", "а"}
        looks_like_bare_method = all(
            token in filler_tokens
            or token.startswith(("пошт", "почт", "пош", "пост", "новоп", "новап", "новаяп"))
            for token in tokens
        )
        if not has_digits and not has_delivery_marker and looks_like_bare_method:
            return "Нова пошта." if language == "ru" else "Нова пошта."

    if any(marker in cleaned for marker in DISTORTED_ORDER_CONFIRMATION_MARKERS):
        return "Да, актуально." if language == "ru" else "Так, актуально."

    if re.search(r"\bкак\s+актуал\w*\b", cleaned) or re.search(r"\bтак\s+актуал\w*\b", cleaned):
        return "Да, актуально." if language == "ru" else "Так, актуально."

    if re.search(r"\b(?:как|так)\s+я\s+ва[мс]\s+(?:слушаю|слухаю|уха)\b", cleaned):
        return "Да, я вас слушаю." if language == "ru" else "Так, я вас слухаю."

    return stripped


def parse_spoken_number(text: str, language: str = "uk") -> int | None:
    normalized = text.strip().lower()
    if not normalized:
        return None

    normalized = normalized.replace("’", "'").replace("`", "'")
    tokens = [token for token in re.split(r"[\s,.-]+", normalized) if token]
    if not tokens:
        return None

    if language == "ru":
        skip_tokens = {"и"}
        units = {
            "ноль": 0,
            "один": 1,
            "одна": 1,
            "два": 2,
            "две": 2,
            "три": 3,
            "четыре": 4,
            "пять": 5,
            "шесть": 6,
            "семь": 7,
            "восемь": 8,
            "девять": 9,
        }
        teens = {
            "десять": 10,
            "одиннадцать": 11,
            "двенадцать": 12,
            "тринадцать": 13,
            "четырнадцать": 14,
            "пятнадцать": 15,
            "шестнадцать": 16,
            "семнадцать": 17,
            "восемнадцать": 18,
            "девятнадцать": 19,
        }
        tens = {
            "двадцать": 20,
            "тридцать": 30,
            "сорок": 40,
            "пятьдесят": 50,
            "шестьдесят": 60,
            "семьдесят": 70,
            "восемьдесят": 80,
            "девяносто": 90,
        }
        hundreds = {
            "сто": 100,
            "двести": 200,
            "триста": 300,
            "четыреста": 400,
            "пятьсот": 500,
            "шестьсот": 600,
            "семьсот": 700,
            "восемьсот": 800,
            "девятьсот": 900,
        }
        thousand_tokens = {"тысяча", "тысячи", "тысяч"}
    else:
        skip_tokens = {"і", "й", "та"}
        units = {
            "нуль": 0,
            "один": 1,
            "одна": 1,
            "два": 2,
            "дві": 2,
            "три": 3,
            "чотири": 4,
            "п'ять": 5,
            "шість": 6,
            "сім": 7,
            "вісім": 8,
            "дев'ять": 9,
        }
        teens = {
            "десять": 10,
            "одинадцять": 11,
            "дванадцять": 12,
            "тринадцять": 13,
            "чотирнадцять": 14,
            "п'ятнадцять": 15,
            "шістнадцять": 16,
            "сімнадцять": 17,
            "вісімнадцять": 18,
            "дев'ятнадцять": 19,
        }
        tens = {
            "двадцять": 20,
            "тридцять": 30,
            "сорок": 40,
            "п'ятдесят": 50,
            "шістдесят": 60,
            "сімдесят": 70,
            "вісімдесят": 80,
            "дев'яносто": 90,
        }
        hundreds = {
            "сто": 100,
            "двісті": 200,
            "триста": 300,
            "чотириста": 400,
            "п'ятсот": 500,
            "шістсот": 600,
            "сімсот": 700,
            "вісімсот": 800,
            "дев'ятсот": 900,
        }
        thousand_tokens = {"тисяча", "тисячі", "тисяч"}

    total = 0
    current = 0
    seen_number_token = False

    for token in tokens:
        if token in skip_tokens:
            continue
        if token in units:
            current += units[token]
            seen_number_token = True
        elif token in teens:
            current += teens[token]
            seen_number_token = True
        elif token in tens:
            current += tens[token]
            seen_number_token = True
        elif token in hundreds:
            current += hundreds[token]
            seen_number_token = True
        elif token in thousand_tokens:
            if current == 0:
                current = 1
            total += current * 1000
            current = 0
            seen_number_token = True
        else:
            return None

    if not seen_number_token:
        return None

    return total + current


def parse_spoken_digit_sequence(text: str, language: str = "uk") -> int | None:
    normalized = text.strip().lower()
    if not normalized:
        return None

    normalized = normalized.replace("’", "'").replace("`", "'")
    tokens = [token for token in re.split(r"[\s,.-]+", normalized) if token]
    if not tokens:
        return None

    if language == "ru":
        skip_tokens = {"и"}
        units = {
            "ноль": 0,
            "один": 1,
            "одна": 1,
            "два": 2,
            "две": 2,
            "три": 3,
            "четыре": 4,
            "пять": 5,
            "шесть": 6,
            "семь": 7,
            "восемь": 8,
            "девять": 9,
        }
        teens = {
            "десять": 10,
            "одиннадцать": 11,
            "двенадцать": 12,
            "тринадцать": 13,
            "четырнадцать": 14,
            "пятнадцать": 15,
            "шестнадцать": 16,
            "семнадцать": 17,
            "восемнадцать": 18,
            "девятнадцать": 19,
        }
        tens = {
            "двадцать": 20,
            "тридцать": 30,
            "сорок": 40,
            "пятьдесят": 50,
            "шестьдесят": 60,
            "семьдесят": 70,
            "восемьдесят": 80,
            "девяносто": 90,
        }
    else:
        skip_tokens = {"і", "й", "та"}
        units = {
            "нуль": 0,
            "один": 1,
            "одна": 1,
            "два": 2,
            "дві": 2,
            "три": 3,
            "чотири": 4,
            "п'ять": 5,
            "шість": 6,
            "сім": 7,
            "вісім": 8,
            "дев'ять": 9,
        }
        teens = {
            "десять": 10,
            "одинадцять": 11,
            "дванадцять": 12,
            "тринадцять": 13,
            "чотирнадцять": 14,
            "п'ятнадцять": 15,
            "шістнадцять": 16,
            "сімнадцять": 17,
            "вісімнадцять": 18,
            "дев'ятнадцять": 19,
        }
        tens = {
            "двадцять": 20,
            "тридцять": 30,
            "сорок": 40,
            "п'ятдесят": 50,
            "шістдесят": 60,
            "сімдесят": 70,
            "вісімдесят": 80,
            "дев'яносто": 90,
        }

    filtered_tokens = [token for token in tokens if token not in skip_tokens]
    if not filtered_tokens:
        return None

    def parse_chunks(index: int) -> list[str] | None:
        if index >= len(filtered_tokens):
            return []

        token = filtered_tokens[index]
        options: list[tuple[int, str]] = []

        if token.isdigit():
            numeric_token = token.lstrip("0") or "0"
            if 0 <= int(numeric_token) <= 99:
                options.append((1, numeric_token))

        if index + 1 < len(filtered_tokens) and token in tens and filtered_tokens[index + 1] in units:
            combined = tens[token] + units[filtered_tokens[index + 1]]
            if 20 <= combined <= 99:
                options.append((2, str(combined)))

        if token in teens:
            options.append((1, str(teens[token])))
        if token in tens:
            options.append((1, str(tens[token])))
        if token in units:
            options.append((1, str(units[token])))

        for width, value in options:
            suffix = parse_chunks(index + width)
            if suffix is None:
                continue
            return [value, *suffix]

        return None

    parts = parse_chunks(0)
    if not parts or len(parts) < 2:
        return None

    candidate = "".join(parts)
    if not candidate.isdigit() or not (2 <= len(candidate) <= 5):
        return None

    return int(candidate)


def _expand_currency(raw_number: str, language: str) -> str:
    value = _safe_int(raw_number)
    if value is None:
        return raw_number

    words = _number_to_words(value, language)
    if language == "ru":
        return f"{words} {_plural_form(value, ('гривна', 'гривны', 'гривен'))}"
    return f"{words} {_plural_form(value, ('гривня', 'гривні', 'гривень'))}"


def _expand_number(raw_number: str, language: str) -> str:
    value = _safe_int(raw_number)
    if value is None:
        return raw_number
    return _number_to_words(value, language)


def _safe_int(raw_value: str) -> int | None:
    digits = re.sub(r"\s+", "", raw_value)
    if not digits.isdigit():
        return None
    return int(digits)


def _number_to_words(value: int, language: str) -> str:
    if value == 0:
        return "ноль" if language == "ru" else "нуль"

    if value < 0:
        prefix = "минус" if language == "ru" else "мінус"
        return f"{prefix} {_number_to_words(abs(value), language)}"

    thousands = value // 1000
    remainder = value % 1000
    parts: list[str] = []

    if thousands:
        parts.extend(_triplet_to_words(thousands, language, feminine=True))
        if language == "ru":
            parts.append(_plural_form(thousands, ("тысяча", "тысячи", "тысяч")))
        else:
            parts.append(_plural_form(thousands, ("тисяча", "тисячі", "тисяч")))

    if remainder:
        parts.extend(_triplet_to_words(remainder, language, feminine=False))

    return " ".join(part for part in parts if part).strip()


def _triplet_to_words(value: int, language: str, feminine: bool) -> list[str]:
    hundreds = value // 100
    tens_units = value % 100
    tens = tens_units // 10
    units = tens_units % 10
    parts: list[str] = []

    if language == "ru":
        units_words = RU_UNITS_FEM if feminine else RU_UNITS_MASC
        teens_words = RU_TEENS
        tens_words = RU_TENS
        hundreds_words = RU_HUNDREDS
    else:
        units_words = UK_UNITS_FEM if feminine else UK_UNITS_MASC
        teens_words = UK_TEENS
        tens_words = UK_TENS
        hundreds_words = UK_HUNDREDS

    if hundreds:
        parts.append(hundreds_words[hundreds])

    if 10 <= tens_units <= 19:
        parts.append(teens_words[tens_units - 10])
        return parts

    if tens:
        parts.append(tens_words[tens])
    if units:
        parts.append(units_words[units])
    return parts


def _plural_form(value: int, forms: tuple[str, str, str]) -> str:
    last_two = value % 100
    last = value % 10
    if 11 <= last_two <= 14:
        return forms[2]
    if last == 1:
        return forms[0]
    if 2 <= last <= 4:
        return forms[1]
    return forms[2]
