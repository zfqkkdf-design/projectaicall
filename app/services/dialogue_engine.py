from __future__ import annotations

import difflib
import json
import logging
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.config import Settings
from app.models import (
    ConversationReplyRequest,
    ConversationReplyResponse,
    ConversationStartRequest,
    ConversationStartResponse,
    ConversationState,
    DialogueStage,
)
from app.services.llm_adapter import RuntimeLLMAdapter
from app.services.nova_poshta_service import NovaPoshtaService
from app.prompts import SYSTEM_PROMPT_TEMPLATE, get_language_name
from app.sales_style import (
    get_product_benefit_text,
    get_product_detail_summary,
    get_product_price_reassurance,
    get_style_notes,
    pick_phrase,
)
from app.text_normalizer import normalize_transcript_text, parse_spoken_digit_sequence, parse_spoken_number

logger = logging.getLogger(__name__)

OBJECTION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "price": ("дорого", "дорожче", "ціна", "дороговато", "дороговато"),
    "need_time": ("подумаю", "пізніше", "не зараз", "треба подумати"),
    "need_details": (
        "в чому різниця",
        "яка різниця",
        "какая разница",
        "в чем разница",
        "в чем отличие",
        "поясніть",
        "поясните",
        "детальніше",
        "подробнее",
    ),
    "not_needed": ("мені вистачить", "не потрібно", "не надо", "не нужно"),
}

CANCEL_ORDER_KEYWORDS = (
    "скасовуйте",
    "скасуйте",
    "скасувати",
    "отменяйте",
    "отмените",
    "отмена",
    "не актуально",
    "неактуально",
    "не актуальне",
    "неактуальне",
    "замовлення не потрібне",
    "заказ не нужен",
    "не потрібно замовлення",
    "не треба замовлення",
    "я вже замовив в іншому магазині",
    "я вже замовила в іншому магазині",
    "я уже заказал в другом магазине",
    "я уже заказала в другом магазине",
    "в другом магазине заказал",
    "в іншому магазині замовив",
)

UPSLL_DECLINE_KEEP_BASE_KEYWORDS = (
    "залишимо basic",
    "оставим basic",
    "залишимо базову",
    "оставим базовую",
    "залишимо звичайну",
    "оставим обычную",
    "не хочу pro",
    "не хочу про",
    "без pro",
    "без про",
    "basic залишаємо",
    "basic оставляем",
    "достатньо basic",
    "хватит basic",
    "як є",
    "не цікаво",
    "не интересно",
    "нецікаво",
)

UPSELL_ACCEPT_KEYWORDS = (
    "додавайте pro",
    "добавляйте pro",
    "беру pro",
    "візьму pro",
    "давайте pro",
    "давайте спробую",
    "давайте попробую",
    "додайте pro",
    "додайте airstyle pro",
    "добавьте airstyle pro",
    "оформлюйте pro",
    "хочу pro",
    "беремо pro",
    "замість базової",
    "замість базової версії",
    "замініть базову версію на про",
    "замените базовую версию на про",
    "фіксуємо про версію",
    "фиксируем pro версию",
    "фиксируем про версию",
)

DELIVERY_BRANCH_PATTERN = r"відділення|відєлення|отделение|отдєление|отдиление"
PICKUP_MACHINE_PATTERN = (
    r"поштомат[a-zа-яіїєґё]*|пошомат[a-zа-яіїєґё]*|поштома[a-zа-яіїєґё]*|почтомат[a-zа-яіїєґё]*|"
    r"постомат[a-zа-яіїєґё]*|поштомак[a-zа-яіїєґё]*|поштамат[a-zа-яіїєґё]*|"
    r"штомат[a-zа-яіїєґё]*|штамат[a-zа-яіїєґё]*|"
    r"пошта\s*мат[a-zа-яіїєґё]*|почта\s*мат[a-zа-яіїєґё]*|post\s*omat[a-zа-яіїєґё]*|postomat[a-zа-яіїєґё]*"
)

DELIVERY_QUESTION_KEYWORDS = (
    "які є варіанти",
    "какие есть варианты",
    "які варіанти",
    "какие варианты",
    "чим краще достав",
    "чем лучше достав",
    "як краще достав",
    "как лучше достав",
    "коли достав",
    "когда достав",
    "термін достав",
    "термин достав",
    "срок достав",
    "по доставці",
    "по доставке",
    "як відправляєте",
    "как отправляете",
    "доставка",
    "доставки",
    "доставку",
    "відправка",
    "отправка",
)

DETAIL_INTEREST_KEYWORDS = (
    "ну давайте",
    "розкажіть",
    "расскажите",
    "цікаво",
    "интересно",
    "а яка",
    "а какая",
)

PRODUCT_QUESTION_KEYWORDS = (
    "що він вміє",
    "что он умеет",
    "що вміє",
    "что умеет",
    "що по функціях",
    "что по функциям",
    "характеристики",
    "характеристик",
    "функції",
    "функции",
    "чим кращ",
    "чем лучше",
    "яка різниця",
    "какая разница",
    "в чому різниця",
    "в чем разница",
    "що ще є",
    "что еще есть",
    "потужність",
    "мощность",
    "скільки ват",
    "сколько ват",
    "яка потужність",
    "какая мощность",
    "як він працює",
    "как он работает",
    "добре працює",
    "хорошо работает",
    "нормально працює",
    "нормально работает",
    "про фен",
    "про товар",
    "про нього",
    "про него",
)

PRODUCT_REFERENCE_KEYWORDS = (
    "фен",
    "товар",
    "модель",
    "версія",
    "версия",
    "він",
    "он",
    "його",
    "его",
)

PRODUCT_QUALITY_KEYWORDS = (
    "працює",
    "работает",
    "добре",
    "хорошо",
    "нормально",
    "надій",
    "надеж",
    "якіс",
    "качеств",
)

COMMON_CITY_TOKENS = {
    "київ",
    "киев",
    "львів",
    "львові",
    "львов",
    "одеса",
    "одесса",
    "харків",
    "харьков",
    "дніпро",
    "днепр",
    "запоріжжя",
    "запорожье",
    "полтава",
    "вінниця",
    "винница",
    "тернопіль",
    "тернополь",
    "луцьк",
    "чернігів",
    "чернигов",
    "черкаси",
    "хмельницький",
    "хмельницкий",
    "івано-франківськ",
    "ивано-франковск",
    "житомир",
    "ужгород",
    "ужгорода",
    "ужгороді",
    "ужгороде",
    "рівне",
    "ровно",
    "миколаїв",
    "николаев",
    "кривий ріг",
    "кривой рог",
}

CITY_NAME_ALIASES = {
    "киев": "Київ",
    "києві": "Київ",
    "львов": "Львів",
    "львові": "Львів",
    "одесса": "Одеса",
    "одесі": "Одеса",
    "харьков": "Харків",
    "харкові": "Харків",
    "днепр": "Дніпро",
    "дніпрі": "Дніпро",
    "суми": "Суми",
    "сума": "Суми",
    "сумах": "Суми",
    "сумы": "Суми",
    "полтаві": "Полтава",
    "винница": "Вінниця",
    "тернополь": "Тернопіль",
    "чернигов": "Чернігів",
    "хмельницкий": "Хмельницький",
    "ивано-франковск": "Івано-Франківськ",
    "луцьку": "Луцьк",
    "чернігові": "Чернігів",
    "черкасах": "Черкаси",
    "ужгород": "Ужгород",
    "ужгорода": "Ужгород",
    "ужгороді": "Ужгород",
    "ужгороде": "Ужгород",
    "ужгороду": "Ужгород",
    "ровно": "Рівне",
    "николаев": "Миколаїв",
    "рівному": "Рівне",
    "миколаєві": "Миколаїв",
    "кривой рог": "Кривий Ріг",
    "кривий рог": "Кривий Ріг",
    "кривий рік": "Кривий Ріг",
    "кривий риг": "Кривий Ріг",
    "кривой рик": "Кривий Ріг",
    "кривой рок": "Кривий Ріг",
    "кривой рогг": "Кривий Ріг",
}

ORDER_CLARIFICATION_KEYWORDS = (
    "яке замовлення",
    "какое заказ",
    "какое замовлення",
    "что за заказ",
    "що це за",
    "что это за",
    "що за",
    "что за",
    "про яке замовлення",
    "про какое замовлення",
    "про какой заказ",
    "який товар",
    "какой товар",
    "не пам'ятаю",
    "не помню",
    "не знаю",
    "не розумію",
    "не понимаю",
    "про що",
    "о чем",
    "коли я його замовляв",
    "коли я замовляв",
    "когда я его заказывал",
    "когда я заказывал",
)

NEGATIVE_KEYWORDS = (
    "ні",
    "нет",
    "не хочу",
    "не потрібно",
    "не нужно",
    "не треба",
    "залишаємо",
    "оставляем",
)

DELIVERY_UNCERTAINTY_MARKERS = (
    "здається",
    "кажется",
    "начебто",
    "ніби",
    "вроде",
    "мабуть",
    "може",
    "может",
    "напевно",
    "наверное",
    "десь",
    "примерно",
    "чи то",
    "или",
    "або",
    "не пам'ятаю",
    "не помню",
    "не впевнен",
    "не уверен",
)

RU_LANGUAGE_MARKERS = (
    "подскажите",
    "скажите",
    "привет",
    "что за",
    "какая",
    "какой",
    "сколько",
    "заказ",
    "оставим",
    "отделение",
    "город",
    "новая почта",
    "укрпочта",
    "наложенный платеж",
    "послеплата",
    "это",
    "вроде",
    "сынок",
    "оформлял",
    "нужен",
    "новой",
    "почтой",
    "наверное",
    "возле",
    "рынка",
    "чем лучше достав",
)

UK_LANGUAGE_MARKERS = (
    "підкажіть",
    "скажіть",
    "привіт",
    "що за",
    "яка",
    "який",
    "скільки",
    "замовлення",
    "залишимо",
    "відділення",
    "місто",
    "нова пошта",
    "укрпошта",
    "накладений платіж",
    "післяплата",
    "це",
    "ніби",
    "синок",
    "оформляв",
    "потрібен",
    "новою",
    "поштою",
    "мабуть",
    "біля",
    "ринку",
    "чим краще достав",
)

UNKNOWN_BRANCH_MARKERS = (
    "не знаю номер",
    "не знаю відділення",
    "не знаю отделение",
    "не пам'ятаю номер",
    "не пам'ятаю відділення",
    "не помню номер",
    "не помню отделение",
    "уточню пізніше",
    "уточню позже",
    "не пам'ятаю точний номер",
    "не помню точный номер",
)

PARTIAL_ADDRESS_MARKERS = (
    "вулиц",
    "улиц",
    "просп",
    "бульвар",
    "район",
    "ориентир",
    "орієнтир",
    "біля",
    "возле",
)

GREETING_KEYWORDS = (
    "добрий день",
    "доброго дня",
    "добрий вечір",
    "доброе утро",
    "добрый день",
    "добрый вечер",
    "здравствуйте",
    "вітаю",
    "привіт",
    "привет",
    "алло",
    "слухаю",
)

EXPLICIT_ORDER_CONFIRMATION_MARKERS = (
    "актуаль",
    "актуално",
    "підтвердж",
    "подтверж",
    "замовлен",
    "заказ",
    "беру",
    "залишаємо",
    "оставляем",
)

FUZZY_ORDER_CONFIRMATION_TARGETS = (
    "актуально",
    "актуальне",
    "актуален",
    "актуальна",
)

PHONE_DISTORTED_ORDER_CONFIRMATION_MARKERS = (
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

EXPLICIT_DELIVERY_CONFIRMATION_MARKERS = (
    "все вірно",
    "все верно",
    "всё верно",
    "все правильно",
    "всё правильно",
    "усе правильно",
    "так усе правильно",
    "так все правильно",
    "так вірно",
    "да верно",
    "да всё верно",
    "так правильно",
    "да правильно",
    "підтверджую",
    "подтверждаю",
    "підтверджую доставку",
    "подтверждаю доставку",
)

WEAK_YES_MARKERS = (
    "так",
    "да",
    "угу",
    "ага",
    "добре",
    "хорошо",
    "ок",
    "окей",
)

ADDRESS_MARKERS = (
    "вулиц",
    "улиц",
    "вул",
    "ул",
    "просп",
    "бульвар",
    "провул",
    "переул",
    "будинок",
    "дом",
    "район",
    "орієнтир",
    "ориентир",
    "біля",
    "возле",
)

ORDINAL_BRANCH_MAP = {
    "перше": 1,
    "перший": 1,
    "перша": 1,
    "первая": 1,
    "первое": 1,
    "друге": 2,
    "другий": 2,
    "друга": 2,
    "второе": 2,
    "второй": 2,
    "вторая": 2,
    "третє": 3,
    "третій": 3,
    "третя": 3,
    "третье": 3,
    "третий": 3,
    "третья": 3,
    "четверте": 4,
    "четвертий": 4,
    "четверта": 4,
    "четвертое": 4,
    "четвертый": 4,
    "четвертая": 4,
    "п'яте": 5,
    "п'ятий": 5,
    "п'ята": 5,
    "пятое": 5,
    "пятый": 5,
    "пятая": 5,
    "шосте": 6,
    "шостий": 6,
    "шоста": 6,
    "шестое": 6,
    "шестой": 6,
    "шестая": 6,
    "сьоме": 7,
    "сьомий": 7,
    "сьома": 7,
    "седьмое": 7,
    "седьмой": 7,
    "седьмая": 7,
    "восьме": 8,
    "восьмий": 8,
    "восьма": 8,
    "восьмое": 8,
    "восьмой": 8,
    "восьмая": 8,
    "дев'яте": 9,
    "дев'ятий": 9,
    "дев'ята": 9,
    "девятое": 9,
    "девятый": 9,
    "девятая": 9,
    "десяте": 10,
    "десятий": 10,
    "десята": 10,
    "десятое": 10,
    "десятый": 10,
    "десятая": 10,
    "одинадцяте": 11,
    "одинадцятий": 11,
    "одинадцята": 11,
    "одиннадцатое": 11,
    "одиннадцатый": 11,
    "одиннадцатая": 11,
    "дванадцяте": 12,
    "дванадцятий": 12,
    "дванадцята": 12,
    "двенадцатое": 12,
    "двенадцатый": 12,
    "двенадцатая": 12,
    "тринадцяте": 13,
    "тринадцятий": 13,
    "тринадцята": 13,
    "тринадцатое": 13,
    "тринадцатый": 13,
    "тринадцатая": 13,
    "чотирнадцяте": 14,
    "чотирнадцятий": 14,
    "чотирнадцята": 14,
    "четырнадцатое": 14,
    "четырнадцатый": 14,
    "четырнадцатая": 14,
    "п'ятнадцяте": 15,
    "п'ятнадцятий": 15,
    "п'ятнадцята": 15,
    "пятнадцатое": 15,
    "пятнадцатый": 15,
    "пятнадцатая": 15,
}


@dataclass
class DialogueTurn:
    reply: str
    suggested_action: str
    state_update: dict[str, Any] | None = None


@dataclass
class DeliveryInfo:
    method: str | None = None
    method_candidate: str | None = None
    city: str | None = None
    city_candidate: str | None = None
    branch: str | None = None
    branch_preference: str | None = None
    point_type: str | None = None
    address: str | None = None
    is_question: bool = False
    uncertain: bool = False

    def has_any_details(self) -> bool:
        return any((self.method, self.city, self.branch, self.address))


@dataclass
class InterpretedTurn:
    raw_message: str
    normalized_message: str
    greeting: bool
    positive: bool
    negative: bool
    asks_order_clarification: bool
    asks_delivery: bool
    asks_price: bool
    asks_payment: bool
    asks_product_question: bool
    asks_service_wrap_up: bool
    wants_details: bool
    cancel_intent: bool
    objection_type: str | None
    delivery_info: DeliveryInfo
    intent: str
    order_signal: str | None = None
    confirmation_outcome: str | None = None
    order_confirmation_class: str | None = None
    stale_delivery_turn: bool = False
    delivery_semantic_dedupe: bool = False
    delivery_confirmation_noop: bool = False


@dataclass
class PolicyDecision:
    action: str
    reason: str
    use_llm: bool = False


@dataclass
class LanguageDetection:
    input_mode: str
    render_language: str | None = None
    explicit_language: str | None = None
    ru_score: int = 0
    uk_score: int = 0


class DialogueEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = self._build_llm_client()
        self.nova_poshta_service = NovaPoshtaService(settings)

    def _fast_voice_policy_enabled(self, request: ConversationReplyRequest) -> bool:
        raw_marker = request.metadata.get("fast_voice_policy")
        if raw_marker is not None and str(raw_marker).strip() != "":
            marker = str(raw_marker).strip().lower()
            if marker in {"0", "false", "no", "off"}:
                return False
            if marker in {"1", "true", "yes", "on"}:
                return True
        return bool(self.settings.fast_voice_policy)

    def _bounded_llm_fallback_enabled(self, request: ConversationReplyRequest) -> bool:
        raw_marker = request.metadata.get("bounded_llm_fallback_enabled")
        if raw_marker is not None and str(raw_marker).strip() != "":
            marker = str(raw_marker).strip().lower()
            if marker in {"0", "false", "no", "off"}:
                return False
            if marker in {"1", "true", "yes", "on"}:
                return True
        return bool(self.settings.bounded_llm_fallback_enabled)

    def _bounded_llm_bucket(self, state: ConversationState) -> str | None:
        if state.stage == DialogueStage.ORDER_CONFIRMATION:
            return "order_confirmation"
        if state.stage == DialogueStage.UPSELL:
            return "upsell"
        if state.stage == DialogueStage.DELIVERY:
            return "delivery_confirmation" if state.delivery_confirmation_pending else "delivery_capture"
        return None

    def _bounded_llm_allowed_routes(self, bucket: str) -> tuple[str, ...]:
        if bucket == "order_confirmation":
            return (
                "confirm_order_candidate",
                "decline_order_candidate",
                "clarify_order",
                "repeat_last_question_short",
                "unclear_keep_stage",
            )
        if bucket in {"delivery_capture", "delivery_confirmation"}:
            return (
                "clarify_delivery_city",
                "clarify_pickup_machine",
                "confirm_delivery_city",
                "confirm_pickup_machine",
                "repeat_last_question_short",
                "unclear_keep_stage",
            )
        if bucket == "upsell":
            return (
                "show_upsell_details",
                "decline_upsell",
                "accept_upsell_candidate",
                "clarify_upsell_intent",
                "repeat_last_question_short",
                "unclear_keep_stage",
            )
        return ("unclear_keep_stage",)

    def _parse_bounded_llm_route(self, raw_value: str | None, allowed: tuple[str, ...]) -> str | None:
        value = str(raw_value or "").strip().strip('"').strip("'")
        if not value:
            return None
        value = value.splitlines()[0].strip()
        value = value.split(" ", maxsplit=1)[0].strip()
        if value in allowed:
            return value
        return None

    def _last_assistant_message(self, transcript: list[str]) -> str | None:
        for item in reversed(transcript or []):
            if item.startswith("assistant:"):
                return item.split("assistant:", maxsplit=1)[1].strip()
        return None

    def _is_live_runtime(self, request: ConversationReplyRequest) -> bool:
        return str(request.metadata.get("runtime_channel") or "").strip().lower() == "sip_live"

    def _shorten_upsell_fragment_for_live(self, value: str, *, max_words: int = 14) -> str:
        cleaned = re.sub(r"\s{2,}", " ", str(value or "").replace("\n", " ")).strip()
        if not cleaned:
            return ""
        words = cleaned.split()
        if len(words) <= max_words:
            return cleaned
        shortened = " ".join(words[:max_words]).rstrip(" ,;:-")
        return shortened

    def _bounded_llm_call(self, prompt: str) -> str | None:
        if not self.client or not self.client.available:
            return None
        return self.client.generate_text(
            system_prompt="Return exactly one value from the allowed list and nothing else.",
            user_prompt=prompt,
            max_output_tokens=32,
        )

    @staticmethod
    @lru_cache(maxsize=64)
    def _load_spoken_script(script_id: str) -> dict[str, Any] | None:
        safe_id = str(script_id or "").strip()
        if not safe_id:
            return None
        project_root = Path(__file__).resolve().parents[2]
        path = project_root / "quality" / "spoken_scripts" / f"{safe_id}.json"
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    def _spoken_script_fallback_step_allowed(self, request: ConversationReplyRequest, *, bucket: str) -> bool:
        spoken_script_id = str(request.metadata.get("spoken_script_id") or "").strip()
        if not re.match(r"^S\d+-", spoken_script_id):
            return True
        script = self._load_spoken_script(spoken_script_id) or {}
        step_raw = script.get("fallback_turn_step")
        backup_raw = script.get("fallback_backup_turn_step")
        allowed_steps: set[int] = set()
        if isinstance(step_raw, int) and step_raw > 0:
            allowed_steps.add(step_raw)
        if isinstance(backup_raw, int) and backup_raw > 0:
            allowed_steps.add(backup_raw)
        if not allowed_steps:
            return True
        current_step = sum(1 for line in request.state.transcript if str(line or "").startswith("user:")) + 1
        return current_step in allowed_steps

    def _should_call_bounded_llm_fallback(
        self,
        *,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        decision: PolicyDecision,
    ) -> bool:
        if not self._bounded_llm_fallback_enabled(request):
            return False
        if self._fast_voice_policy_enabled(request):
            return False
        if not self.client or not self.client.available:
            return False
        state = request.state
        bucket = self._bounded_llm_bucket(state)
        if bucket is None:
            return False
        if not self._spoken_script_fallback_step_allowed(request, bucket=bucket):
            return False
        if interpreted.confirmation_outcome == "explicit_yes":
            return False
        if interpreted.negative or interpreted.cancel_intent:
            return False
        if interpreted.delivery_info.method or interpreted.delivery_info.method_candidate:
            return False
        if interpreted.delivery_info.city:
            return False
        if interpreted.delivery_info.branch and re.fullmatch(r"\d{5}", interpreted.delivery_info.branch.strip() or ""):
            return False
        if bucket == "upsell":
            if self._explicitly_declines_upsell(interpreted.normalized_message) or self._explicitly_accepts_upsell(
                interpreted.normalized_message
            ):
                return False
        if bucket == "order_confirmation":
            if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"} or interpreted.order_confirmation_class == "confirmed_order_relevant":
                return False
        if state.bounded_llm_fallback_last_used_transcript_len >= 0:
            if len(state.transcript) - state.bounded_llm_fallback_last_used_transcript_len < 4:
                return False
        last_assistant = (self._last_assistant_message(state.transcript) or "").lower()
        if decision.action == "ask_delivery":
            if not any(token in last_assistant for token in ("достав", "нова пошта", "укрпошт", "відділен", "поштомат", "місто", "город")):
                return False
        elif decision.action == "clarify_order":
            if not any(token in last_assistant for token in ("замовлен", "заказ", "актуальн", "підтвер", "подтверд")):
                return False
        elif decision.action in {"explain_upsell", "explain_upsell_short"}:
            if not any(token in last_assistant for token in ("покращ", "улучш", "версі", "модел", "доплат", "грн")):
                return False
        else:
            return False
        return True

    def _bounded_llm_prompt(
        self,
        *,
        bucket: str,
        allowed: tuple[str, ...],
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
    ) -> str:
        state = request.state
        last_assistant = self._last_assistant_message(state.transcript) or ""
        state_summary = {
            "stage": str(state.stage.value),
            "order_confirmed": state.order_confirmed,
            "delivery_method": state.delivery_method,
            "delivery_city": state.delivery_city,
            "delivery_branch": state.delivery_branch,
            "delivery_point_type": state.delivery_point_type,
            "delivery_confirmation_pending": state.delivery_confirmation_pending,
            "delivery_details_uncertain": state.delivery_details_uncertain,
            "delivery_lookup_failed": state.delivery_lookup_failed,
            "upsell_offered": state.upsell_offered,
            "upsell_accepted": state.upsell_accepted,
            "upsell_declined": state.upsell_declined,
            "selected_variant": state.selected_variant,
        }
        return (
            "You are a routing helper for a voice sales bot. "
            "Return exactly one value from the allowed list and nothing else.\n\n"
            f"bucket: {bucket}\n"
            f"stage: {state.stage.value}\n"
            f"user_message: {request.user_message.strip()}\n"
            f"last_assistant: {last_assistant}\n"
            f"interpreted_intent: {interpreted.intent}\n"
            f"state_summary: {json.dumps(state_summary, ensure_ascii=False)}\n"
            f"allowed: {', '.join(allowed)}\n"
        )

    def _map_bounded_llm_route_to_action(
        self,
        *,
        bucket: str,
        route: str,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
    ) -> str:
        state = request.state
        if bucket == "order_confirmation":
            if route == "confirm_order_candidate":
                if interpreted.confirmation_outcome == "explicit_yes" or interpreted.order_confirmation_class == "confirmed_order_relevant":
                    return "confirm_order"
                return "clarify_order"
            if route == "decline_order_candidate":
                return "cancel_order" if interpreted.negative or interpreted.cancel_intent else "clarify_order"
            return "clarify_order"

        if bucket in {"delivery_capture", "delivery_confirmation"}:
            if route == "confirm_delivery_city":
                candidate = interpreted.delivery_info.city_candidate
                if candidate:
                    return f"confirm_delivery_city:{candidate}"
                return "ask_delivery"
            if route == "confirm_pickup_machine":
                candidate = None
                if isinstance(interpreted.delivery_info.branch, str) and interpreted.delivery_info.branch.strip().isdigit():
                    candidate = interpreted.delivery_info.branch.strip()
                elif (
                    isinstance(state.delivery_branch, str)
                    and state.delivery_point_type == "pickup_machine"
                    and state.delivery_branch.strip().isdigit()
                ):
                    candidate = state.delivery_branch.strip()
                if candidate:
                    if len(candidate) < 5:
                        return f"ask_pickup_machine_number_full:{candidate}"
                    return f"confirm_pickup_machine_number:{candidate}"
                return "ask_delivery"
            return "ask_delivery"

        if bucket == "upsell":
            if route == "decline_upsell":
                return "close_without_upsell"
            if route == "accept_upsell_candidate":
                return "explain_upsell_short"
            if route == "show_upsell_details":
                return "explain_upsell"
            return "explain_upsell_short"

        return "unclear"

    def _is_bounded_llm_fallback_turn(self, state: ConversationState) -> bool:
        if not state.bounded_llm_fallback_last_bucket:
            return False
        if state.bounded_llm_fallback_last_used_transcript_len < 0:
            return False
        return state.bounded_llm_fallback_last_used_transcript_len == len(state.transcript) - 1

    def _should_skip_delivery_llm_for_fast_voice(self, request: ConversationReplyRequest) -> bool:
        return self._fast_voice_policy_enabled(request)

    def _should_skip_main_llm_for_fast_voice(
        self,
        request: ConversationReplyRequest,
        decision: PolicyDecision,
    ) -> bool:
        return self._fast_voice_policy_enabled(request) and decision.use_llm

    def start_conversation(self, request: ConversationStartRequest) -> ConversationStartResponse:
        initial_language = request.language.lower() if request.language.lower() in {"uk", "ru"} else "uk"
        state = ConversationState(
            order_id=request.order_id,
            language=initial_language,
            language_mode=initial_language,
            last_explicit_language=initial_language,
            stage=DialogueStage.ORDER_CONFIRMATION,
            payment_method=request.customer.payment_method,
        )
        reply = self._generate_opening(request.customer.name, request.product.name, initial_language)
        state.transcript.append(f"assistant: {reply}")
        return ConversationStartResponse(reply=reply, state=state)

    def continue_conversation(self, request: ConversationReplyRequest) -> ConversationReplyResponse:
        state = request.state.model_copy(deep=True)
        state_before_delivery_capture = state.model_copy(deep=True)
        user_message = request.user_message.strip()
        pre_meaningful_waiting_user = (
            state.stage == DialogueStage.ORDER_CONFIRMATION
            and not state.order_confirmed
            and not state.meaningful_user_turn_confirmed
        )
        state.stage_mode = "order_confirmation_waiting_user" if pre_meaningful_waiting_user else None
        language_detection = self._resolve_language_behavior(state, user_message)
        state.language_mode = language_detection.input_mode
        if language_detection.explicit_language:
            state.last_explicit_language = language_detection.explicit_language
        if language_detection.render_language:
            state.language = language_detection.render_language
        interpreted = self._interpret_user_turn(state, user_message)
        request = request.model_copy(update={"state": state})
        stale_delivery_turn = self._is_stale_delivery_turn(
            previous_state=state_before_delivery_capture,
            current_state=state,
            interpreted=interpreted,
        )
        if stale_delivery_turn:
            if (
                state.delivery_confirmation_pending
                and state.delivery_point_type == "pickup_machine"
                and isinstance(state.delivery_branch, str)
                and re.fullmatch(r"\d{5}", state.delivery_branch.strip() or "")
                and isinstance(interpreted.delivery_info.branch, str)
                and re.fullmatch(r"\d{2,5}", interpreted.delivery_info.branch.strip() or "")
                and interpreted.confirmation_outcome in {None, "unclear"}
                and len(interpreted.normalized_message.split()) <= 4
                and not self._message_mentions_pickup_machine_fuzzy(interpreted.normalized_message)
            ):
                interpreted.delivery_confirmation_noop = True
            interpreted.stale_delivery_turn = True
            interpreted.delivery_info = DeliveryInfo()
        if (
            not stale_delivery_turn
            and state.order_confirmed
            and not state.delivery_confirmed
            and state.delivery_city
            and interpreted.delivery_info.city
            and interpreted.delivery_info.city.strip().lower() == state.delivery_city.strip().lower()
            and not interpreted.delivery_info.method_candidate
            and not interpreted.delivery_info.city_candidate
            and not interpreted.delivery_info.branch
            and not interpreted.delivery_info.address
            and (
                not interpreted.delivery_info.method
                or (
                    state.delivery_method
                    and interpreted.delivery_info.method.strip().lower() == state.delivery_method.strip().lower()
                )
            )
            and (
                not interpreted.delivery_info.point_type
                or interpreted.delivery_info.point_type == state.delivery_point_type
            )
        ):
            interpreted.delivery_semantic_dedupe = True
            interpreted.delivery_info.city = None
            if interpreted.delivery_info.method and state.delivery_method and interpreted.delivery_info.method.strip().lower() == state.delivery_method.strip().lower():
                interpreted.delivery_info.method = None
            if interpreted.delivery_info.point_type == state.delivery_point_type:
                interpreted.delivery_info.point_type = None

        if (
            not stale_delivery_turn
            and state.order_confirmed
            and not state.delivery_confirmed
            and interpreted.delivery_info.has_any_details()
        ):
            rule_delivery_update = self._delivery_info_to_state_update(interpreted.delivery_info)
            if (
                interpreted.negative
                and state.delivery_confirmation_pending
                and isinstance(rule_delivery_update.get("delivery_city"), str)
                and "delivery_branch" not in rule_delivery_update
            ):
                candidate_city = str(rule_delivery_update.get("delivery_city") or "").strip().lower()
                existing_city = str(state.delivery_city or "").strip().lower()
                if (candidate_city and candidate_city != existing_city) or state.delivery_branch or state.delivery_address:
                    rule_delivery_update["__clear_delivery_location"] = True
            state = self._apply_delivery_state_update(state, rule_delivery_update)
            if self._delivery_update_has_meaningful_details(rule_delivery_update):
                state.delivery_details_uncertain = interpreted.delivery_info.uncertain
            request = request.model_copy(update={"state": state})
        if (
            self.client
            and self.settings.llm_provider != "none"
            and state.order_confirmed
            and not state.delivery_confirmed
            and not stale_delivery_turn
            and not self._should_skip_delivery_llm_for_fast_voice(request)
        ):
            delivery_state_update = self._extract_delivery_state_update_with_llm(request)
            if delivery_state_update:
                state = self._apply_delivery_state_update(state, delivery_state_update)
                if self._delivery_update_has_meaningful_details(delivery_state_update):
                    state.delivery_details_uncertain = self._delivery_update_is_uncertain(user_message, delivery_state_update)
                request = request.model_copy(update={"state": state})
        if (
            not stale_delivery_turn
            and state.order_confirmed
            and state.delivery_confirmed
            and interpreted.negative
            and interpreted.delivery_info.has_any_details()
        ):
            state.delivery_confirmed = False
            state.delivery_confirmation_pending = False
            state.delivery_details_uncertain = True
            state.stage = DialogueStage.DELIVERY
            rule_delivery_update = self._delivery_info_to_state_update(interpreted.delivery_info)
            state = self._apply_delivery_state_update(state, rule_delivery_update)
            request = request.model_copy(update={"state": state})
        if not stale_delivery_turn:
            state = self._apply_pickup_machine_source_of_truth(
                previous_state=state_before_delivery_capture,
                request=request,
                interpreted=interpreted,
                state=state,
            )
            state = self._apply_delivery_lookup_suggestion_selection(
                previous_state=state_before_delivery_capture,
                interpreted=interpreted,
                state=state,
            )
            state = self._apply_nova_poshta_branch_source_of_truth(
                previous_state=state_before_delivery_capture,
                request=request,
                interpreted=interpreted,
                state=state,
            )
            if (
                state.order_confirmed
                and not state.delivery_confirmed
                and state.delivery_point_type == "pickup_machine"
                and isinstance(state.delivery_branch, str)
                and state.delivery_branch.isdigit()
                and len(state.delivery_branch) < 5
                and self._is_live_runtime(request)
            ):
                state.delivery_details_uncertain = True
            if (
                state.order_confirmed
                and not state.delivery_confirmed
                and state.delivery_point_type == "pickup_machine"
                and not state.delivery_branch
                and not state.delivery_address
                and self._is_live_runtime(request)
            ):
                state.delivery_details_uncertain = True
        request = request.model_copy(update={"state": state})
        if not stale_delivery_turn and self._should_mark_branch_retry_uncertain(
            previous_state=state_before_delivery_capture,
            current_state=state,
            normalized_message=interpreted.normalized_message,
        ):
            state.delivery_details_uncertain = True
            request = request.model_copy(update={"state": state})
        bounded_llm_fallback_audit: dict[str, object] = {
            "fallback_called": False,
            "bucket": None,
            "allowed_routes": [],
            "raw_route": None,
            "parsed_route": None,
            "mapped_action": None,
            "fallback_applied": False,
            "error": None,
        }
        state.bounded_llm_fallback_invoked_last_turn = False
        state.bounded_llm_fallback_invoked_bucket = None
        state.bounded_llm_fallback_returned_raw_route = None
        state.bounded_llm_fallback_returned_route = None
        state.bounded_llm_fallback_mapped_action = None
        decision = self._decide_policy(request, interpreted)
        if self._should_call_bounded_llm_fallback(request=request, interpreted=interpreted, decision=decision):
            bucket = self._bounded_llm_bucket(state)
            bounded_llm_fallback_audit["fallback_called"] = True
            bounded_llm_fallback_audit["bucket"] = bucket
            state.bounded_llm_fallback_invoked_last_turn = True
            state.bounded_llm_fallback_invoked_bucket = bucket
            if bucket:
                allowed = self._bounded_llm_allowed_routes(bucket)
                bounded_llm_fallback_audit["allowed_routes"] = allowed
                prompt = self._bounded_llm_prompt(bucket=bucket, allowed=allowed, request=request, interpreted=interpreted)
                raw_route = None
                try:
                    raw_route = self._bounded_llm_call(prompt)
                except Exception as exc:
                    bounded_llm_fallback_audit["error"] = str(exc)
                route = self._parse_bounded_llm_route(raw_route, allowed)
                bounded_llm_fallback_audit["raw_route"] = raw_route
                bounded_llm_fallback_audit["parsed_route"] = route
                state.bounded_llm_fallback_returned_raw_route = raw_route
                state.bounded_llm_fallback_returned_route = route
                if route:
                    mapped_action = self._map_bounded_llm_route_to_action(
                        bucket=bucket,
                        route=route,
                        request=request,
                        interpreted=interpreted,
                    )
                    bounded_llm_fallback_audit["mapped_action"] = mapped_action
                    state.bounded_llm_fallback_mapped_action = mapped_action
                    if mapped_action and mapped_action != "unclear":
                        state.bounded_llm_fallback_last_used_transcript_len = len(state.transcript)
                        state.bounded_llm_fallback_last_bucket = bucket
                        request = request.model_copy(update={"state": state})
                        if mapped_action != decision.action:
                            bounded_llm_fallback_audit["fallback_applied"] = True
                            use_llm = False
                            if (
                                bucket == "upsell"
                                and mapped_action == "explain_upsell"
                                and self.settings.llm_provider != "none"
                                and self.client
                                and self.client.available
                            ):
                                use_llm = True
                            decision = PolicyDecision(
                                mapped_action,
                                f"bounded_llm_fallback:{bucket}:{route}",
                                use_llm=use_llm,
                            )
        turn = self._build_turn_from_policy(request, interpreted, decision)
        turn.reply = self._sanitize_rendered_reply(state.language.lower(), turn.reply)

        is_meaningful_action = turn.suggested_action == "confirm_order"

        if pre_meaningful_waiting_user and not is_meaningful_action:
            if state.pre_meaningful_retry_count <= 0:
                state.pre_meaningful_retry_count = 1
                self._append_transcript_line(state, f"assistant: {turn.reply}")
            state = self._advance_state(state, user_message, turn.suggested_action, turn.state_update)
            return ConversationReplyResponse(
                reply=turn.reply,
                state=state,
                suggested_action=turn.suggested_action,
                bounded_llm_fallback_audit=bounded_llm_fallback_audit,
            )

        if is_meaningful_action and not state.meaningful_user_turn_confirmed:
            state.meaningful_user_turn_confirmed = True
            state.meaningful_user_turn_confirmed_at = time.time()
            state.stage_mode = None
        self._append_transcript_line(state, f"user: {user_message}")
        self._append_transcript_line(state, f"assistant: {turn.reply}")
        state = self._advance_state(state, user_message, turn.suggested_action, turn.state_update)
        return ConversationReplyResponse(
            reply=turn.reply,
            state=state,
            suggested_action=turn.suggested_action,
            bounded_llm_fallback_audit=bounded_llm_fallback_audit,
        )

    @staticmethod
    def _append_transcript_line(state: ConversationState, line: str) -> None:
        normalized = str(line or "").strip()
        if not normalized:
            return
        if state.transcript and state.transcript[-1] == normalized:
            return
        state.transcript.append(normalized)

    def _interpret_user_turn(self, state: ConversationState, user_message: str) -> InterpretedTurn:
        language = state.language.lower() if state.language.lower() in {"uk", "ru"} else "uk"
        raw_message = user_message.strip().lower()
        normalized_message = normalize_transcript_text(user_message.strip(), language).lower()
        detection_source = f"{raw_message} {normalized_message}".strip()
        delivery_info = self._extract_delivery_info(state, user_message, normalized_message)
        objection_type = self._detect_objection(normalized_message)
        cancel_intent = self._wants_to_cancel_order(normalized_message)
        asks_order_clarification = self._asks_order_clarification(detection_source)
        asks_delivery = self._asks_about_delivery(detection_source)
        asks_price = self._asks_price_question(detection_source)
        asks_payment = self._asks_payment_question(detection_source)
        asks_product_question = self._asks_product_question(detection_source)
        asks_service_wrap_up = self._asks_service_wrap_up(detection_source)
        wants_details = self._wants_more_details(detection_source)
        greeting = state.stage == DialogueStage.ORDER_CONFIRMATION and self._is_greeting(normalized_message)
        positive = self._is_positive(normalized_message)
        negative = self._is_negative(normalized_message)
        confirmation_outcome = self._classify_confirmation_outcome(state, normalized_message, positive)

        intent = "unknown"
        if greeting:
            intent = "greeting"
        elif cancel_intent:
            intent = "cancel_order"
        elif asks_order_clarification:
            intent = "order_clarification"
        elif asks_delivery:
            intent = "delivery_question"
        elif asks_price:
            intent = "price_question"
        elif asks_payment:
            intent = "payment_question"
        elif asks_product_question:
            intent = "product_question"
        elif asks_service_wrap_up:
            intent = "service_wrap_up"
        elif objection_type:
            intent = f"objection:{objection_type}"
        elif wants_details:
            intent = "needs_details"
        elif confirmation_outcome in {"explicit_yes", "weak_yes"}:
            intent = "positive_confirmation"
        elif negative:
            intent = "negative_response"

        interpreted = InterpretedTurn(
            raw_message=user_message,
            normalized_message=normalized_message,
            greeting=greeting,
            positive=positive,
            negative=negative,
            asks_order_clarification=asks_order_clarification,
            asks_delivery=asks_delivery,
            asks_price=asks_price,
            asks_payment=asks_payment,
            asks_product_question=asks_product_question,
            asks_service_wrap_up=asks_service_wrap_up,
            wants_details=wants_details,
            cancel_intent=cancel_intent,
            objection_type=objection_type,
            delivery_info=delivery_info,
            intent=intent,
            confirmation_outcome=confirmation_outcome,
        )
        interpreted.order_signal = self._classify_order_signal(state, interpreted)
        interpreted.order_confirmation_class = self._classify_order_confirmation_business_class(state, interpreted)
        if intent == "unknown" and interpreted.order_signal:
            interpreted.intent = f"order_signal:{interpreted.order_signal}"
        return interpreted

    def _decide_policy(self, request: ConversationReplyRequest, interpreted: InterpretedTurn) -> PolicyDecision:
        state = request.state

        if state.order_cancelled:
            return PolicyDecision("cancel_order", "order was already cancelled earlier, keep conversation closed", use_llm=False)

        if interpreted.cancel_intent:
            return PolicyDecision("cancel_order", "customer explicitly cancelled or said order is no longer актуальне", use_llm=False)

        if not state.order_confirmed:
            if not state.meaningful_user_turn_confirmed and (
                interpreted.asks_price
                or interpreted.asks_payment
                or interpreted.asks_product_question
                or interpreted.asks_delivery
                or interpreted.asks_service_wrap_up
            ):
                if interpreted.confirmation_outcome not in {"explicit_yes", "weak_yes"} and interpreted.order_confirmation_class != "confirmed_order_relevant":
                    return PolicyDecision(
                        "clarify_order",
                        "turn0 waiting-user mode: require order confirmation before answering questions",
                        use_llm=False,
                    )
            if interpreted.order_confirmation_class == "doubtful_asr_greeting":
                return PolicyDecision(
                    "clarify_order",
                    "doubtful asr greeting should re-anchor to explicit order relevance",
                    use_llm=False,
                )
            if interpreted.order_confirmation_class == "listening_ack_only":
                return PolicyDecision(
                    "clarify_order",
                    "contact established but order confirmation still missing",
                    use_llm=False,
                )
            if interpreted.order_signal in {"presence_check", "availability_ack", "generic_reanchor"}:
                return PolicyDecision("clarify_order", "short off-topic greeting or noise, re-anchor to order", use_llm=False)
            if interpreted.greeting:
                return PolicyDecision("acknowledge_greeting", "mirror greeting and return to order", use_llm=False)
            if interpreted.asks_order_clarification:
                return PolicyDecision("clarify_order", "customer is confused about the order", use_llm=False)
            if interpreted.asks_price or interpreted.asks_payment or interpreted.asks_product_question or interpreted.asks_delivery:
                if interpreted.confirmation_outcome == "explicit_yes":
                    return PolicyDecision("confirm_order", "answer direct question first and then move to delivery", use_llm=False)
                if (
                    interpreted.confirmation_outcome == "weak_yes"
                    and self._should_confirm_with_mixed_question(interpreted)
                    and not self._looks_like_ambiguous_order_confirmation(interpreted)
                ):
                    return PolicyDecision("confirm_order", "weak yes plus meaningful mixed intent is enough to move to delivery", use_llm=False)
                return PolicyDecision("answer_order_question", "answer direct question before order confirmation", use_llm=False)
            if interpreted.wants_details:
                return PolicyDecision("explain_product", "customer agreed to hear a short product reminder", use_llm=False)
            if interpreted.confirmation_outcome == "unclear" or interpreted.order_signal == "ambiguous_ack":
                return PolicyDecision("clarify_order", "short ambiguous acknowledgement should not confirm order", use_llm=False)
            if (
                interpreted.confirmation_outcome == "weak_yes"
                and interpreted.order_confirmation_class != "confirmed_order_relevant"
                and self._should_use_short_order_reanchor(state)
            ):
                return PolicyDecision("clarify_order", "weak yes after re-anchor still needs explicit actuality", use_llm=False)
            if interpreted.order_confirmation_class == "confirmed_order_relevant":
                return PolicyDecision("confirm_order", "order is confirmed with business-relevant signal", use_llm=False)
            if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"} or interpreted.order_signal == "explicit_confirmation":
                return PolicyDecision("confirm_order", "order is confirmed, move to delivery", use_llm=False)
            return PolicyDecision("clarify_order", "keep order confirmation explicit before moving on", use_llm=False)

        if state.order_confirmed and not state.delivery_confirmed:
            if state.delivery_lookup_failed:
                if (
                    state.delivery_point_type == "pickup_machine"
                    and state.delivery_lookup_suggestions
                    and state.delivery_lookup_requested_branch
                ):
                    return PolicyDecision(
                        "ask_delivery",
                        "nova poshta pickup machine lookup needs disambiguation by city",
                        use_llm=False,
                    )
                return PolicyDecision(
                    "ask_delivery_branch_criteria",
                    "nova poshta branch number has no exact match for the captured settlement",
                    use_llm=False,
                )
            if interpreted.stale_delivery_turn:
                if interpreted.delivery_confirmation_noop and state.delivery_confirmation_pending:
                    return PolicyDecision(
                        "await_delivery_confirmation",
                        "ignore duplicate numeric chunk while waiting for explicit delivery confirmation",
                        use_llm=False,
                    )
                if state.delivery_confirmation_pending or self._has_sufficient_delivery_details(state):
                    return PolicyDecision(
                        "review_delivery_details",
                        "ignore stale delivery turn and keep the latest delivery context",
                        use_llm=False,
                    )
                return PolicyDecision(
                    "ask_delivery",
                    "ignore stale delivery turn and ask for delivery details again",
                    use_llm=False,
                )
            has_prior_assistant_prompt = any(
                isinstance(entry, str) and entry.startswith("assistant:") for entry in request.state.transcript
            )
            if (
                state.delivery_method == "nova_poshta"
                and state.delivery_point_type == "pickup_machine"
                and state.delivery_city
                and state.delivery_branch
                and state.delivery_branch.isdigit()
                and len(state.delivery_branch) <= 3
                and not has_prior_assistant_prompt
                and re.search(r"(?<!\\w)(?:смт|село|селище|пгт)(?!\\w)", interpreted.normalized_message, flags=re.IGNORECASE)
            ):
                return PolicyDecision(
                    f"ask_pickup_machine_number_full:{state.delivery_branch}",
                    "pickup machine number is short and city looks like an unknown settlement mention, request full number",
                    use_llm=False,
                )
            if (
                state.delivery_method == "nova_poshta"
                and state.delivery_point_type == "pickup_machine"
                and state.delivery_details_uncertain
                and not state.delivery_branch
            ):
                parsed_candidates = self._pickup_machine_numeric_candidates_from_segment(interpreted.normalized_message)
                best_candidate = None
                for candidate in sorted(parsed_candidates, key=len, reverse=True):
                    if candidate.isdigit():
                        best_candidate = candidate
                        break
                if best_candidate:
                    explicit_pickup_machine_word = bool(
                        re.search(
                            r"\b(?:поштом|постом|штом|штам|postomat|почтомат)\w*\b",
                            interpreted.normalized_message,
                            flags=re.IGNORECASE,
                        )
                    )
                    if best_candidate.isdigit() and len(best_candidate) == 4 and not explicit_pickup_machine_word:
                        best_candidate = None
                if best_candidate:
                    if self._is_partial_pickup_machine_number_candidate(best_candidate):
                        return PolicyDecision(
                            f"ask_pickup_machine_number_full:{best_candidate}",
                            "pickup machine number capture started with a short digit chunk, request full number",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        f"confirm_pickup_machine_number:{best_candidate}",
                        "customer provided pickup machine number after capture prompt",
                        use_llm=False,
                    )
            pending_pickup_prefix = self._pending_pickup_machine_number_full_prompt(state)
            if (
                not pending_pickup_prefix
                and state.delivery_point_type == "pickup_machine"
                and state.delivery_details_uncertain
                and state.delivery_branch
                and state.delivery_branch.isdigit()
                and self._is_partial_pickup_machine_number_candidate(state.delivery_branch)
            ):
                pending_pickup_prefix = state.delivery_branch
            if pending_pickup_prefix:
                if (
                    state.delivery_method
                    and state.delivery_city
                    and self._has_sufficient_delivery_details(state)
                    and not self._pending_pickup_machine_number_full_prompt(state)
                    and not state.delivery_confirmation_pending
                    and self._raw_message_mentions_delivery_method(request.user_message)
                ):
                    return PolicyDecision(
                        "review_delivery_details",
                        "combined delivery utterance should be reviewed before asking for more pickup machine digits",
                        use_llm=False,
                    )
                if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"} and len(pending_pickup_prefix) <= 3:
                    if state.delivery_method and self._has_sufficient_delivery_details(state):
                        return PolicyDecision(
                            f"confirm_delivery:{state.delivery_method}",
                            "customer confirmed short pickup machine number without providing more digits",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        f"set_pickup_machine_number:{pending_pickup_prefix}",
                        "customer confirmed short pickup machine number without providing more digits",
                        use_llm=False,
                    )
                if interpreted.negative:
                    return PolicyDecision(
                        "ask_delivery",
                        "customer rejected pickup machine number completion prompt",
                        use_llm=False,
                    )
                parsed_candidates = self._pickup_machine_numeric_candidates_from_segment(interpreted.normalized_message)
                merged_candidate: str | None = None
                best_candidate: str | None = None
                for candidate in sorted(parsed_candidates, key=len, reverse=True):
                    if not candidate.isdigit():
                        continue
                    if candidate.startswith(pending_pickup_prefix):
                        best_candidate = candidate
                        break
                if best_candidate:
                    if self._is_partial_pickup_machine_number_candidate(best_candidate):
                        return PolicyDecision(
                            f"ask_pickup_machine_number_full:{best_candidate}",
                            "pickup machine number still incomplete after partial prompt, keep accumulating",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        f"confirm_pickup_machine_number:{best_candidate}",
                        "customer provided pickup machine number after partial prompt",
                        use_llm=False,
                    )
                for candidate in sorted(parsed_candidates, key=len, reverse=True):
                    if not candidate.isdigit():
                        continue
                    if 1 <= len(candidate) <= 3 and len(pending_pickup_prefix) < 5:
                        missing_digits = 5 - len(pending_pickup_prefix)
                        suffix = candidate[-missing_digits:] if missing_digits > 0 and len(candidate) >= missing_digits else candidate
                        merged = f"{pending_pickup_prefix}{suffix}"
                        if merged.isdigit() and merged.startswith(pending_pickup_prefix) and len(merged) > len(pending_pickup_prefix):
                            merged_candidate = merged
                            break
                if merged_candidate:
                    if self._is_partial_pickup_machine_number_candidate(merged_candidate):
                        return PolicyDecision(
                            f"ask_pickup_machine_number_full:{merged_candidate}",
                            "pickup machine number suffix added after partial prompt, still incomplete",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        f"confirm_pickup_machine_number:{merged_candidate}",
                        "pickup machine number assembled from prefix and suffix after partial prompt",
                        use_llm=False,
                    )
                return PolicyDecision(
                    f"ask_pickup_machine_number_full:{pending_pickup_prefix}",
                    "pickup machine number still incomplete after partial prompt",
                    use_llm=False,
                )
            pending_pickup_number = self._pending_pickup_machine_number_confirmation(state)
            if pending_pickup_number:
                if self._is_partial_pickup_machine_number_candidate(pending_pickup_number):
                    return PolicyDecision(
                        f"ask_pickup_machine_number_full:{pending_pickup_number}",
                        "pickup machine number prefix is too short to confirm, request full number",
                        use_llm=False,
                    )
                if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"}:
                    return PolicyDecision(
                        f"set_pickup_machine_number:{pending_pickup_number}",
                        "customer confirmed pickup machine number before proceeding",
                        use_llm=False,
                    )
                if interpreted.negative:
                    return PolicyDecision(
                        "ask_delivery",
                        "customer rejected pickup machine number confirmation",
                        use_llm=False,
                    )
                return PolicyDecision(
                    f"confirm_pickup_machine_number:{pending_pickup_number}",
                    "repeat pickup machine number confirmation because response was not clear",
                    use_llm=False,
                )
            recovered_pickup_machine_candidate = None
            if (
                not interpreted.negative
                and state.delivery_method == "nova_poshta"
                and not state.delivery_confirmation_pending
                and not state.delivery_branch
                and not state.delivery_address
            ):
                recovered_pickup_machine_candidate = self._recover_pickup_machine_candidate_from_transcript(
                    state=state,
                    transcript=request.state.transcript,
                )
            if recovered_pickup_machine_candidate:
                return PolicyDecision(
                    f"confirm_pickup_machine_number:{recovered_pickup_machine_candidate}",
                    "pickup machine candidate is present in transcript, keep numeric progression",
                    use_llm=False,
                )
            if not state.delivery_method:
                pending_method = self._pending_delivery_method_confirmation(state)
                if pending_method:
                    if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"}:
                        return PolicyDecision(
                            f"set_delivery_method:{pending_method}",
                            "customer confirmed delivery method before committing it to state",
                            use_llm=False,
                        )
                    if interpreted.negative:
                        return PolicyDecision(
                            "ask_delivery",
                            "customer rejected the suggested delivery method, ask again",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        f"confirm_delivery_method:{pending_method}",
                        "repeat delivery method confirmation because response was not clear",
                        use_llm=False,
                    )
                if interpreted.delivery_info.method_candidate:
                    return PolicyDecision(
                        f"confirm_delivery_method:{interpreted.delivery_info.method_candidate}",
                        "weak delivery method mention requires confirmation before commit",
                        use_llm=False,
                    )
            if not state.delivery_city:
                pending_city = self._pending_delivery_city_confirmation(state)
                if pending_city:
                    if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"}:
                        return PolicyDecision(
                            f"set_delivery_city:{pending_city}",
                            "customer confirmed delivery city before committing it to state",
                            use_llm=False,
                        )
                    if interpreted.negative:
                        return PolicyDecision(
                            "ask_delivery",
                            "customer rejected the suggested delivery city, ask again",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        f"confirm_delivery_city:{pending_city}",
                        "repeat delivery city confirmation because response was not clear",
                        use_llm=False,
                    )
                if interpreted.delivery_info.city_candidate:
                    return PolicyDecision(
                        f"confirm_delivery_city:{interpreted.delivery_info.city_candidate}",
                        "fuzzy or unknown city mention requires confirmation before commit",
                        use_llm=False,
                    )
            if (
                self._message_mentions_pickup_machine_fuzzy(interpreted.normalized_message)
                and state.delivery_method == "nova_poshta"
                and not state.delivery_confirmation_pending
                and not (state.delivery_city or interpreted.delivery_info.city)
                and not state.delivery_branch
            ):
                if self._is_live_runtime(request):
                    return PolicyDecision(
                        "ask_pickup_machine_number_full:",
                        "pickup machine mentioned on live call without a number, start digit capture",
                        use_llm=False,
                    )
                return PolicyDecision(
                    "ask_delivery",
                    "pickup machine mentioned without a number, keep delivery prompt but focus on pickup machine slot",
                    use_llm=False,
                )
            pickup_machine_candidate = None
            if self._message_mentions_pickup_machine_fuzzy(interpreted.normalized_message):
                parsed_candidates = self._pickup_machine_numeric_candidates_from_segment(interpreted.normalized_message)
                if parsed_candidates:
                    pickup_machine_candidate = max(parsed_candidates, key=len)
            runtime_channel = str(request.metadata.get("runtime_channel") or "").strip().lower()
            if (
                pickup_machine_candidate
                and state.delivery_method == "nova_poshta"
                and not state.delivery_confirmation_pending
                and runtime_channel != "sip_live"
                and not state.delivery_city
                and len(pickup_machine_candidate) == 5
                and (
                    re.search(r"\d\s+\d", request.user_message)
                    or bool(re.match(r"^[A-ZА-ЯІЇЄҐ]", str(request.user_message or "").strip()))
                )
            ):
                return PolicyDecision(
                    f"confirm_pickup_machine_number:{pickup_machine_candidate}",
                    "pickup machine number parsed from spaced digits should be confirmed before city follow-up",
                    use_llm=False,
                )
            if state.delivery_confirmation_pending:
                if interpreted.asks_price or interpreted.asks_payment or interpreted.asks_product_question or interpreted.asks_delivery:
                    return PolicyDecision(
                        "review_delivery_details",
                        "answer direct question first and then return to delivery confirmation",
                        use_llm=False,
                    )
                if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"} and state.delivery_method:
                    if interpreted.confirmation_outcome == "explicit_yes" and self._has_explicit_delivery_confirmation(interpreted):
                        return PolicyDecision(
                            f"confirm_delivery:{state.delivery_method}",
                            "customer explicitly confirmed reviewed delivery details",
                            use_llm=False,
                        )
                    if (
                        interpreted.confirmation_outcome == "weak_yes"
                        and not state.delivery_details_uncertain
                        and (
                            re.sub(r"[^\w\s'’іїєґ]+", " ", interpreted.normalized_message.replace("-", " "))
                            .strip()
                            .lower()
                            .startswith("так")
                        )
                        and len(
                            re.sub(r"[^\w\s'’іїєґ]+", " ", interpreted.normalized_message.replace("-", " "))
                            .split()
                        )
                        <= 3
                    ):
                        return PolicyDecision(
                            f"confirm_delivery:{state.delivery_method}",
                            "short 'так' is enough after a confident delivery review",
                            use_llm=False,
                        )
                    if (
                        interpreted.confirmation_outcome == "weak_yes"
                        and state.language.lower() == "uk"
                        and not re.search(r"(?<!\w)да(?!\w)", interpreted.normalized_message, flags=re.IGNORECASE)
                        and not state.delivery_details_uncertain
                    ):
                        return PolicyDecision(
                            f"confirm_delivery:{state.delivery_method}",
                            "ukrainian short delivery acknowledgement is enough after a confident review",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        "review_delivery_details",
                        "short positive acknowledgement is not enough to confirm delivery details",
                        use_llm=False,
                    )
                if interpreted.negative:
                    if state.delivery_method == "nova_poshta" and self._message_mentions_pickup_machine_fuzzy(
                        interpreted.normalized_message
                    ):
                        parsed_candidates = self._pickup_machine_numeric_candidates_from_segment(interpreted.normalized_message)
                        if parsed_candidates:
                            best_candidate = max(parsed_candidates, key=len)
                            if len(best_candidate) < 5:
                                return PolicyDecision(
                                    f"ask_pickup_machine_number_full:{best_candidate}",
                                    "pickup machine mentioned in correction with incomplete number",
                                    use_llm=False,
                                )
                            return PolicyDecision(
                                f"confirm_pickup_machine_number:{best_candidate}",
                                "pickup machine number mentioned in correction after rejecting a branch path",
                                use_llm=False,
                            )
                        return PolicyDecision(
                            "ask_pickup_machine_number_full:",
                            "pickup machine requested in correction without a number",
                            use_llm=False,
                        )
                    if interpreted.delivery_info.has_any_details() and state.delivery_method and self._has_sufficient_delivery_details(state):
                        return PolicyDecision(
                            "review_delivery_details",
                            "customer corrected delivery details in the rejection turn",
                            use_llm=False,
                        )
                    return PolicyDecision(
                        "ask_delivery_correction",
                        "customer rejected reviewed delivery details",
                        use_llm=False,
                    )

            if interpreted.asks_delivery:
                return PolicyDecision("explain_delivery_options", "customer asks about shipping options", use_llm=False)

            if state.delivery_method:
                if not self._has_sufficient_delivery_details(state):
                    return PolicyDecision("ask_delivery", "collect missing delivery fields from llm-updated state", use_llm=False)
                return PolicyDecision("review_delivery_details", "review llm-extracted delivery details before confirming", use_llm=False)

            if state.delivery_city or state.delivery_branch or state.delivery_address:
                return PolicyDecision("ask_delivery", "delivery details were extracted but method is still missing", use_llm=False)

            return PolicyDecision("ask_delivery", "delivery is still missing", use_llm=False)

        if interpreted.objection_type:
            if interpreted.objection_type == "not_needed":
                return PolicyDecision(
                    "close_without_upsell",
                    "customer explicitly keeps base model, soft-close without repeating upsell",
                    use_llm=False,
                )
            return PolicyDecision(
                f"handle_objection:{interpreted.objection_type}",
                "handle objection while staying on the same sales goal",
                use_llm=False,
            )

        if state.upsell_declined:
            if self._explicitly_accepts_upsell(interpreted.normalized_message):
                return PolicyDecision("accept_upsell", "customer explicitly re-opened and accepted upsell", use_llm=False)
            return PolicyDecision(
                "close_without_upsell",
                "upsell was explicitly declined earlier, keep base variant locked until explicit acceptance",
                use_llm=False,
            )

        if not state.upsell_offered:
            return PolicyDecision("explain_upsell", "offer improved model after delivery is fixed", use_llm=True)

        if interpreted.asks_service_wrap_up:
            return PolicyDecision(
                "close_without_upsell",
                "customer asks whether anything else is needed instead of engaging with upsell",
                use_llm=False,
            )

        if self._explicitly_accepts_upsell(interpreted.normalized_message):
            return PolicyDecision("accept_upsell", "customer accepted upsell", use_llm=False)

        if self._pending_upsell_short_details_prompt(state):
            if interpreted.negative or self._explicitly_declines_upsell(interpreted.normalized_message):
                return PolicyDecision("close_without_upsell", "customer declined upsell after short-details prompt", use_llm=False)
            if self._explicitly_accepts_upsell(interpreted.normalized_message):
                return PolicyDecision("accept_upsell", "customer explicitly accepted upsell after short-details prompt", use_llm=False)
            if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"}:
                return PolicyDecision("explain_upsell_short", "customer agreed to hear short upsell details", use_llm=False)

        if interpreted.wants_details:
            return PolicyDecision("explain_upsell", "customer asks for more upsell detail", use_llm=True)

        if interpreted.confirmation_outcome in {"explicit_yes", "weak_yes"}:
            return PolicyDecision(
                "explain_upsell_short",
                "short positive acknowledgement should not accept upsell, show details instead",
                use_llm=False,
            )

        if interpreted.negative:
            return PolicyDecision("close_without_upsell", "customer rejected upsell", use_llm=False)

        return PolicyDecision("explain_upsell", "default to clarify upsell value", use_llm=True)

    def _build_turn_from_policy(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        decision: PolicyDecision,
    ) -> DialogueTurn:
        if self._should_skip_main_llm_for_fast_voice(request, decision):
            logger.info("Fast voice policy bypassed main LLM for %s", decision.action)
            return self._render_policy_turn(request, interpreted, decision)
        if not decision.use_llm or not self.client:
            return self._render_policy_turn(request, interpreted, decision)

        try:
            turn = self._generate_with_llm(
                request,
                preferred_action=decision.action,
                policy_reason=decision.reason,
                interpreted_intent=interpreted.intent,
            )
        except Exception as exc:
            logger.warning("Main reply fallback to template path for %s: %s", decision.action, exc)
            return self._render_policy_turn(request, interpreted, decision)

        if turn.suggested_action == decision.action:
            return turn
        if decision.action == "ask_delivery" and turn.suggested_action in {
            "ask_delivery",
            "review_delivery_details",
            "confirm_delivery",
            "explain_delivery_options",
        }:
            return turn

        logger.warning(
            "Main reply fallback to template path for %s because model returned %s",
            decision.action,
            turn.suggested_action,
        )
        return self._render_policy_turn(request, interpreted, decision)

    def _render_policy_turn(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        decision: PolicyDecision,
    ) -> DialogueTurn:
        state = request.state
        language = state.language.lower()
        improved_name, improved_desc, detail_summary, price_reassurance = self._upsell_copy_parts(request, language)
        price_delta_phrase = self._upsell_price_delta_phrase(
            language,
            request.product.price_uah,
            request.product.improved_model_price_uah,
        )
        phrase_seed = f"{state.order_id}:{state.stage}:{interpreted.raw_message}"
        delivery_city = state.delivery_city
        delivery_suffix = self._delivery_suffix(delivery_city, language)

        if decision.action == "acknowledge_greeting":
            return DialogueTurn(
                reply=self._acknowledge_greeting(
                    language,
                    request.product.name,
                    short=self._should_use_short_order_reanchor(state),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "clarify_order":
            reanchor_mode = interpreted.order_signal if interpreted.order_signal in {
                "presence_check",
                "availability_ack",
                "generic_reanchor",
            } else self._order_reanchor_mode(interpreted.raw_message)
            if reanchor_mode:
                return DialogueTurn(
                    reply=self._short_order_reanchor_reply(language, request.product.name, mode=reanchor_mode),
                    suggested_action=decision.action,
                )
            if interpreted.order_confirmation_class == "doubtful_asr_greeting":
                return DialogueTurn(
                    reply=self._soft_order_confirmation_follow_up(
                        language,
                        request.product.name,
                        classification="doubtful_asr_greeting",
                    ),
                    suggested_action=decision.action,
                )
            if interpreted.order_confirmation_class == "listening_ack_only":
                return DialogueTurn(
                    reply=self._soft_order_confirmation_follow_up(
                        language,
                        request.product.name,
                        classification="listening_ack_only",
                    ),
                    suggested_action=decision.action,
                )
            return DialogueTurn(
                reply=self._clarify_order(
                    language,
                    request.product.name,
                    short=self._should_use_short_order_reanchor(state),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "answer_order_question":
            return DialogueTurn(
                reply=self._answer_pre_confirmation_question(request, interpreted),
                suggested_action=decision.action,
            )
        if decision.action == "explain_product":
            return DialogueTurn(
                reply=self._explain_product(language, request.product.name),
                suggested_action=decision.action,
            )
        if decision.action == "confirm_order":
            return DialogueTurn(
                reply=self._build_confirm_order_reply(request, interpreted, phrase_seed=phrase_seed),
                suggested_action=decision.action,
            )
        if decision.action == "reassure_customer":
            return DialogueTurn(
                reply=pick_phrase(language, "reassure_customer", phrase_seed),
                suggested_action=decision.action,
            )
        if decision.action == "explain_delivery_options":
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(
                    request,
                    interpreted,
                    self._explain_delivery_options(language, delivery_city, phrase_seed),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "review_delivery_details":
            review_state = self._review_state_without_unconfirmed_city(
                request=request,
                interpreted=interpreted,
                state=state,
            )
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(
                    request,
                    interpreted,
                    self._review_delivery_details(language, review_state, phrase_seed),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "await_delivery_confirmation":
            prompt = (
                "Подтвердите, пожалуйста: да или нет?"
                if language == "ru"
                else "Підтвердіть, будь ласка: так чи ні?"
            )
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
            )
        if decision.action == "ask_delivery_correction":
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(
                    request,
                    interpreted,
                    self._ask_delivery_correction(language, state),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "ask_delivery_branch_criteria":
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(
                    request,
                    interpreted,
                    self._ask_delivery_branch_criteria(language, state, interpreted=interpreted),
                ),
                suggested_action=decision.action,
            )
        if decision.action.startswith("confirm_delivery_method:"):
            method = decision.action.split(":", maxsplit=1)[1]
            if language == "ru":
                label = "Новая почта" if method == "nova_poshta" else "Укрпочта"
                prompt = f"Правильно услышала: {label}?"
            else:
                label = "Нова пошта" if method == "nova_poshta" else "Укрпошта"
                prompt = f"Правильно почула: {label}?"
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
            )
        if decision.action.startswith("confirm_delivery_city:"):
            city = decision.action.split(":", maxsplit=1)[1].strip()
            prompt = f"Правильно услышала: {city}?" if language == "ru" else f"Правильно почула: {city}?"
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
            )
        if decision.action.startswith("ask_pickup_machine_number_full:"):
            prefix = decision.action.split(":", maxsplit=1)[1].strip()
            shown_prefix = prefix if prefix else "..."
            missing_digits = 5 - len(prefix) if prefix and prefix.isdigit() else None
            if missing_digits is not None and missing_digits <= 0:
                missing_digits = None
            label = self._delivery_point_label(language, "pickup_machine")
            ru_missing = (
                "последнюю цифру"
                if missing_digits == 1
                else f"последние {missing_digits} цифры"
                if missing_digits
                else None
            )
            uk_missing = (
                "останню цифру"
                if missing_digits == 1
                else f"останні {missing_digits} цифри"
                if missing_digits
                else None
            )
            prompt = (
                (
                    f"Услышала {label} {shown_prefix}... Назовите, пожалуйста, номер {label} полностью — {ru_missing}."
                    if ru_missing
                    else f"Услышала {label} {shown_prefix}... Назовите, пожалуйста, номер {label} полностью."
                )
                if language == "ru"
                else (
                    f"Почула {label} {shown_prefix}... Назвіть, будь ласка, номер {label} повністю — {uk_missing}."
                    if uk_missing
                    else f"Почула {label} {shown_prefix}... Назвіть, будь ласка, номер {label} повністю."
                )
            )
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
            )
        if decision.action.startswith("confirm_pickup_machine_number:"):
            number = decision.action.split(":", maxsplit=1)[1].strip()
            label = self._delivery_point_label(language, "pickup_machine")
            prompt = (
                f"Правильно услышала: {label} {number}?"
                if language == "ru"
                else f"Правильно почула: {label} {number}?"
            )
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
            )
        if decision.action.startswith("set_delivery_method:"):
            method = decision.action.split(":", maxsplit=1)[1]
            preview_state = state.model_copy(deep=True)
            preview_state.delivery_method = method
            if self._has_sufficient_delivery_details(preview_state):
                preview_state = self._review_state_without_unconfirmed_city(
                    request=request,
                    interpreted=interpreted,
                    state=preview_state,
                )
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(
                        request,
                        interpreted,
                        self._review_delivery_details(language, preview_state, phrase_seed),
                    ),
                    suggested_action="review_delivery_details",
                    state_update={"delivery_method": method},
                )
            if not state.delivery_city:
                prompt = "Добре. Підкажіть місто окремо." if language != "ru" else "Хорошо. Подскажите город отдельно."
                return DialogueTurn(reply=self._compose_delivery_stage_reply(request, interpreted, prompt), suggested_action=decision.action)
            if not state.delivery_branch and not state.delivery_address:
                prompt = (
                    "Дякую. Тепер номер відділення або поштомата окремо."
                    if language != "ru"
                    else "Спасибо. Теперь номер отделения или почтомата отдельно."
                )
                return DialogueTurn(reply=self._compose_delivery_stage_reply(request, interpreted, prompt), suggested_action=decision.action)
            prompt = "Дякую." if language != "ru" else "Спасибо."
            return DialogueTurn(reply=self._compose_delivery_stage_reply(request, interpreted, prompt), suggested_action=decision.action)
        if decision.action.startswith("set_delivery_city:"):
            city = decision.action.split(":", maxsplit=1)[1].strip()
            preview_state = state.model_copy(deep=True)
            preview_state.delivery_city = city
            if preview_state.delivery_method and self._has_sufficient_delivery_details(preview_state):
                preview_state = self._review_state_without_unconfirmed_city(
                    request=request,
                    interpreted=interpreted,
                    state=preview_state,
                )
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(
                        request,
                        interpreted,
                        self._review_delivery_details(language, preview_state, phrase_seed),
                    ),
                    suggested_action="review_delivery_details",
                    state_update={"delivery_city": city, "__confirmed_delivery_city": True},
                )
            if not state.delivery_method:
                prompt = (
                    "Добре. Підкажіть службу доставки окремо."
                    if language != "ru"
                    else "Хорошо. Подскажите службу доставки отдельно."
                )
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                    suggested_action=decision.action,
                    state_update={"delivery_city": city, "__confirmed_delivery_city": True},
                )
            if not state.delivery_branch and not state.delivery_address:
                prompt = (
                    "Дякую. Тепер номер відділення або поштомата окремо."
                    if language != "ru"
                    else "Спасибо. Теперь номер отделения или почтомата отдельно."
                )
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                    suggested_action=decision.action,
                    state_update={"delivery_city": city, "__confirmed_delivery_city": True},
                )
            prompt = "Дякую." if language != "ru" else "Спасибо."
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
                state_update={"delivery_city": city, "__confirmed_delivery_city": True},
            )
        if decision.action.startswith("set_pickup_machine_number:"):
            number = decision.action.split(":", maxsplit=1)[1].strip()
            preview_state = state.model_copy(deep=True)
            preview_state.delivery_method = preview_state.delivery_method or "nova_poshta"
            preview_state.delivery_branch = number
            preview_state.delivery_point_type = "pickup_machine"
            preview_state.delivery_address = None
            if self._has_sufficient_delivery_details(preview_state):
                preview_state = self._review_state_without_unconfirmed_city(
                    request=request,
                    interpreted=interpreted,
                    state=preview_state,
                )
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(
                        request,
                        interpreted,
                        self._review_delivery_details(language, preview_state, phrase_seed),
                    ),
                    suggested_action=decision.action,
                    state_update={
                        "delivery_method": preview_state.delivery_method,
                        "delivery_branch": number,
                        "delivery_point_type": "pickup_machine",
                    },
                )
            prompt = "Добре. Підкажіть місто окремо." if language != "ru" else "Хорошо. Подскажите город отдельно."
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                suggested_action=decision.action,
                state_update={
                    "delivery_method": preview_state.delivery_method,
                    "delivery_branch": number,
                    "delivery_point_type": "pickup_machine",
                },
            )
        if decision.action == "ask_delivery":
            if not state.delivery_method and interpreted.delivery_info.method:
                preview_state = state.model_copy(deep=True)
                preview_state.delivery_method = interpreted.delivery_info.method
                point_type_update: str | None = None
                if interpreted.delivery_info.point_type in {"branch", "pickup_machine"}:
                    preview_state.delivery_point_type = interpreted.delivery_info.point_type
                    point_type_update = interpreted.delivery_info.point_type
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(
                        request,
                        interpreted,
                        self._request_missing_delivery_details(language, preview_state.delivery_method, preview_state),
                    ),
                    suggested_action=decision.action,
                    state_update={
                        "delivery_method": preview_state.delivery_method,
                        "delivery_point_type": point_type_update,
                    },
                )
            if (
                state.delivery_lookup_failed
                and state.delivery_point_type == "pickup_machine"
                and state.delivery_lookup_suggestions
                and state.delivery_lookup_requested_branch
            ):
                requested = str(state.delivery_lookup_requested_branch).strip()
                options = [value for value in state.delivery_lookup_suggestions if value][:3]
                if options:
                    options_text = " / ".join(f"{index + 1}) {value}" for index, value in enumerate(options))
                    prompt = (
                        (
                            f"Нашла несколько городов для почтомата {requested}: {options_text}. "
                            "Скажите, пожалуйста: первый или второй (или назовите город)."
                        )
                        if language == "ru"
                        else (
                            f"Знайшла кілька міст для поштомата {requested}: {options_text}. "
                            "Скажіть, будь ласка: перше чи друге (або назвіть місто)."
                        )
                    )
                    return DialogueTurn(
                        reply=self._compose_delivery_stage_reply(request, interpreted, prompt),
                        suggested_action=decision.action,
                    )
            if not state.delivery_method:
                detected = self._detect_customer_language(request.user_message)
                mode = str(detected.input_mode if detected else "").strip().lower()
                repair_language = mode if mode in {"uk", "ru"} else language
                return DialogueTurn(
                    reply=self._delivery_repair_prompt(repair_language, state),
                    suggested_action=decision.action,
                )
            if state.delivery_method and not self._has_sufficient_delivery_details(state):
                if self._needs_unknown_branch_fallback(request.user_message, state):
                    return DialogueTurn(
                        reply=self._unknown_branch_fallback_reply(language, state),
                        suggested_action=decision.action,
                    )
                if interpreted.delivery_semantic_dedupe:
                    return DialogueTurn(
                        reply=self._compose_delivery_stage_reply(
                            request,
                            interpreted,
                            self._missing_delivery_details_prompt(language, state.delivery_method, state),
                        ),
                        suggested_action=decision.action,
                    )
                return DialogueTurn(
                    reply=self._compose_delivery_stage_reply(
                        request,
                        interpreted,
                        self._request_missing_delivery_details(language, state.delivery_method, state),
                    ),
                    suggested_action=decision.action,
                )
            if self._needs_delivery_repair_prompt(state, interpreted):
                return DialogueTurn(reply=self._delivery_repair_prompt(language, state), suggested_action=decision.action)
            return DialogueTurn(
                reply=self._compose_delivery_stage_reply(
                    request,
                    interpreted,
                    self._delivery_reminder(language, delivery_suffix, phrase_seed),
                ),
                suggested_action=decision.action,
            )
        if decision.action.startswith("confirm_delivery:"):
            return self._confirm_pending_delivery_and_offer_upsell(request)
        if decision.action == "confirm_delivery" and state.delivery_method and self._has_sufficient_delivery_details(state):
            return self._confirm_pending_delivery_and_offer_upsell(request)
        if decision.action.startswith("handle_objection:"):
            objection_type = decision.action.split(":", maxsplit=1)[1]
            if not request.product.improved_model_description:
                return DialogueTurn(
                    reply=self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed),
                    suggested_action=decision.action,
                )
            return DialogueTurn(
                reply=self._compose_objection_reply(
                    request,
                    interpreted,
                    objection_type,
                    improved_name,
                    improved_desc,
                    price_reassurance,
                ),
                suggested_action=decision.action,
            )
        if decision.action == "explain_upsell":
            if not request.product.improved_model_description:
                return DialogueTurn(
                    reply=self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed),
                    suggested_action=decision.action,
                )
            direct_answer = self._build_direct_question_answer(request, interpreted, stage="upsell")
            base_reply = pick_phrase(
                language,
                "explain_upsell",
                phrase_seed,
                improved_name=improved_name,
                improved_desc=detail_summary,
                price_delta_phrase=price_delta_phrase,
            )
            if direct_answer:
                base_reply = f"{direct_answer} {base_reply}".strip()
            return DialogueTurn(
                reply=self._append_followup_question(
                    base_reply,
                    self._upsell_decision_question(language, phrase_seed),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "explain_upsell_short":
            if not request.product.improved_model_description:
                return DialogueTurn(
                    reply=self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed),
                    suggested_action=decision.action,
                )
            short_reply = (
                f"Коротко по {improved_name} різниця така: {detail_summary}"
                if language != "ru"
                else f"Коротко по {improved_name} разница такая: {detail_summary}"
            )
            direct_answer = self._build_direct_question_answer(request, interpreted, stage="upsell")
            if direct_answer:
                short_reply = f"{direct_answer} {short_reply}".strip()
            return DialogueTurn(
                reply=self._append_followup_question(
                    short_reply,
                    self._upsell_decision_question(language, phrase_seed),
                ),
                suggested_action=decision.action,
            )
        if decision.action == "accept_upsell":
            return DialogueTurn(
                reply=pick_phrase(
                    language,
                    "accept_upsell",
                    phrase_seed,
                    improved_name=improved_name,
                ),
                suggested_action=decision.action,
            )
        if decision.action == "close_without_upsell":
            direct_answer = self._build_direct_question_answer(request, interpreted, stage="upsell")
            reply = pick_phrase(language, "close_without_upsell", phrase_seed)
            if direct_answer:
                reply = f"{direct_answer} {reply}".strip()
            return DialogueTurn(
                reply=reply,
                suggested_action=decision.action,
            )
        if decision.action == "cancel_order":
            return DialogueTurn(
                reply=self._cancel_order_reply(language),
                suggested_action=decision.action,
            )

        return DialogueTurn(
            reply=pick_phrase(
                language,
                "reassure_customer",
                phrase_seed,
            ),
            suggested_action="reassure_customer",
        )

    def _generate_opening(self, customer_name: str, product_name: str, language: str) -> str:
        return pick_phrase(
            language.lower(),
            "opening",
            f"{customer_name}:{product_name}:opening",
            product_name=product_name,
        )

    def _phrase_seed_for_request(self, request: ConversationReplyRequest, label: str, extra: str = "") -> str:
        transcript_count = len(request.state.transcript or [])
        return f"{request.state.order_id}:{request.state.stage}:{transcript_count}:{label}:{extra}"

    def _generate_rule_based(self, request: ConversationReplyRequest) -> DialogueTurn:
        language = request.state.language.lower()
        message = request.user_message.lower()
        objection_type = self._detect_objection(message)
        asks_delivery = self._asks_about_delivery(message)
        wants_details = self._wants_more_details(message)
        asks_order_clarification = self._asks_order_clarification(message)
        improved_name, improved_desc, detail_summary, price_reassurance = self._upsell_copy_parts(request, language)
        price_delta_phrase = self._upsell_price_delta_phrase(
            language,
            request.product.price_uah,
            request.product.improved_model_price_uah,
        )
        delivery_city = request.state.delivery_city
        delivery_suffix = self._delivery_suffix(delivery_city, language)
        phrase_seed = f"{request.state.order_id}:{request.state.stage}:{request.user_message}"

        if not request.state.order_confirmed:
            if self._is_greeting(message):
                return DialogueTurn(
                    reply=self._acknowledge_greeting(language, request.product.name),
                    suggested_action="acknowledge_greeting",
                )
            if asks_order_clarification:
                return DialogueTurn(
                    reply=self._clarify_order(
                        language=language,
                        product_name=request.product.name,
                    ),
                    suggested_action="clarify_order",
                )
            if wants_details:
                return DialogueTurn(
                    reply=self._explain_product(language, request.product.name),
                    suggested_action="explain_product",
                )
            if self._is_positive(message):
                return DialogueTurn(
                    reply=self._ask_delivery(language, delivery_suffix, phrase_seed),
                    suggested_action="confirm_order",
                )
            return DialogueTurn(
                reply=pick_phrase(
                    language,
                    "reassure_customer",
                    phrase_seed,
                ),
                suggested_action="reassure_customer",
            )

        if request.state.order_confirmed and not request.state.delivery_confirmed:
            if asks_delivery:
                return DialogueTurn(
                    reply=self._explain_delivery_options(language, delivery_city, phrase_seed),
                    suggested_action="explain_delivery_options",
                )

            return DialogueTurn(
                reply=self._delivery_reminder(language, delivery_suffix, phrase_seed),
                suggested_action="ask_delivery",
            )

        if objection_type:
            if not request.product.improved_model_description:
                return DialogueTurn(
                    reply=self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed),
                    suggested_action=f"handle_objection:{objection_type}",
                )
            return DialogueTurn(
                reply=self._handle_objection(
                    language,
                    objection_type,
                    request.product.name,
                    improved_name,
                    improved_desc,
                    price_reassurance,
                    phrase_seed=self._phrase_seed_for_request(request, f"objection-{objection_type}", request.user_message),
                ),
                suggested_action=f"handle_objection:{objection_type}",
            )

        if not request.state.upsell_offered:
            if not request.product.improved_model_description:
                return DialogueTurn(
                    reply=self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed),
                    suggested_action="explain_upsell",
                )
            return DialogueTurn(
                reply=pick_phrase(
                    language,
                    "explain_upsell",
                    phrase_seed,
                    improved_name=improved_name,
                    improved_desc=detail_summary,
                    price_delta_phrase=price_delta_phrase,
                ),
                suggested_action="explain_upsell",
            )

        if wants_details:
            if not request.product.improved_model_description:
                return DialogueTurn(
                    reply=self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed),
                    suggested_action="explain_upsell",
                )
            return DialogueTurn(
                reply=pick_phrase(
                    language,
                    "explain_upsell",
                    phrase_seed,
                    improved_name=improved_name,
                    improved_desc=detail_summary,
                    price_delta_phrase=price_delta_phrase,
                ),
                suggested_action="explain_upsell",
            )

        if self._is_positive(message):
            return DialogueTurn(
                reply=pick_phrase(
                    language,
                    "accept_upsell",
                    phrase_seed,
                    improved_name=improved_name,
                ),
                suggested_action="accept_upsell",
            )

        if self._is_negative(message):
            return DialogueTurn(
                reply=pick_phrase(
                    language,
                    "close_without_upsell",
                    phrase_seed,
                ),
                suggested_action="close_without_upsell",
            )

        return DialogueTurn(
            reply=(
                self._safe_upsell_no_details_reply(request, language, improved_name, phrase_seed)
                if not request.product.improved_model_description
                else pick_phrase(
                    language,
                    "explain_upsell",
                    phrase_seed,
                    improved_name=improved_name,
                    improved_desc=detail_summary,
                    price_delta_phrase=price_delta_phrase,
                )
            ),
            suggested_action="explain_upsell",
        )

    def _generate_with_llm(
        self,
        request: ConversationReplyRequest,
        preferred_action: str | None = None,
        policy_reason: str | None = None,
        interpreted_intent: str | None = None,
    ) -> DialogueTurn:
        state = request.state
        language = state.language.lower()
        improved_name, improved_desc, detail_summary, _ = self._upsell_copy_parts(request, language)
        delivery_options = self._text(
            language,
            f"Нова пошта або Укрпошта{self._delivery_suffix(state.delivery_city, language)}",
            f"Новая почта или Укрпочта{self._delivery_suffix(state.delivery_city, language)}",
        )
        customer_prompt_context = self._customer_context_for_prompt(request)
        system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
            language_name=get_language_name(state.language),
        )
        user_prompt = f"""
Замовлення: {state.order_id}
Етап: {state.stage}
Мова відповіді: {state.language}
Режим вхідної мови клієнта: {state.language_mode}
Остання явно зафіксована мова клієнта: {state.last_explicit_language}
Поточний стан:
{{
  "order_confirmed": {json.dumps(state.order_confirmed)},
  "delivery_confirmed": {json.dumps(state.delivery_confirmed)},
  "delivery_confirmation_pending": {json.dumps(state.delivery_confirmation_pending)},
  "delivery_city": {json.dumps(state.delivery_city, ensure_ascii=False)},
  "delivery_method": {json.dumps(state.delivery_method, ensure_ascii=False)},
  "delivery_branch": {json.dumps(state.delivery_branch, ensure_ascii=False)},
  "delivery_point_type": {json.dumps(state.delivery_point_type, ensure_ascii=False)},
  "delivery_address": {json.dumps(state.delivery_address, ensure_ascii=False)},
  "upsell_offered": {json.dumps(state.upsell_offered)},
  "upsell_accepted": {json.dumps(state.upsell_accepted)},
  "upsell_declined": {json.dumps(state.upsell_declined)},
  "selected_variant": {json.dumps(state.selected_variant, ensure_ascii=False)},
  "last_objection_type": {json.dumps(state.last_objection_type, ensure_ascii=False)}
}}

Клієнт: {json.dumps(customer_prompt_context, ensure_ascii=False, indent=2)}
Товар: {request.product.model_dump_json(indent=2)}
Пояснення покращеної моделі: {detail_summary}
Доступні варіанти доставки: {delivery_options}
Типові заперечення: {request.objection_examples}
Історія:
{chr(10).join(state.transcript[-8:])}

Живі патерни менеджерів:
{chr(10).join(f"- {note}" for note in get_style_notes(state.language))}

Останнє повідомлення клієнта:
{request.user_message}

Інтерпретація наміру клієнта:
{interpreted_intent or "unknown"}

Політика діалогу:
- preferred_action: {preferred_action or "choose_best_allowed_action"}
- policy_reason: {policy_reason or "none"}
- Ти не маєш права перескакувати на іншу дію, якщо preferred_action задано явно.

Вибери одну найкращу дію менеджера для наступного кроку.
Поверни тільки валідний JSON за заданою схемою.
""".strip()

        output_text = self.client.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=900,
        )
        payload = self._parse_model_payload(output_text or "")
        reply = str(payload.get("reply", "")).strip()
        action = str(payload.get("suggested_action", "")).strip() or "reassure_customer"
        state_update = payload.get("state_update")

        if not reply or not self._is_valid_action(action):
            return self._generate_rule_based(request)

        if (
            request.state.stage == DialogueStage.ORDER_CONFIRMATION
            and not request.state.order_confirmed
            and (
                self._contains_early_closing_text(reply)
                or self._needs_order_reanchor(request.user_message)
            )
        ):
            return DialogueTurn(
                reply=(
                    f"Підкажіть, будь ласка, ми розмовляємо щодо вашого замовлення на "
                    f"{request.product.name}. Воно ще актуальне?"
                ),
                suggested_action="clarify_order",
                state_update={"stage": DialogueStage.ORDER_CONFIRMATION.value},
            )

        if action == "close_without_upsell" and request.state.stage in {
            DialogueStage.ORDER_CONFIRMATION,
            DialogueStage.DELIVERY,
        }:
            fallback_stage = (
                DialogueStage.ORDER_CONFIRMATION.value
                if not request.state.order_confirmed
                else request.state.stage.value
            )
            return DialogueTurn(
                reply=self._clarify_order(language, request.product.name),
                suggested_action="clarify_order",
                state_update={"stage": fallback_stage},
            )

        if action == "confirm_order":
            return DialogueTurn(
                reply=self._build_confirm_order_reply(request),
                suggested_action="confirm_order",
                state_update={"stage": DialogueStage.DELIVERY.value, "order_confirmed": True},
            )

        if action == "confirm_delivery" and isinstance(state_update, dict):
            preview_state = request.state.model_copy(deep=True)
            if isinstance(state_update.get("delivery_city"), str):
                preview_state.delivery_city = self._normalize_city_name(state_update["delivery_city"])
            if isinstance(state_update.get("delivery_method"), str):
                preview_state.delivery_method = self._normalize_delivery_method_state_value(state_update["delivery_method"])
            if isinstance(state_update.get("delivery_branch"), str):
                preview_state.delivery_branch = state_update["delivery_branch"].strip() or None
            if isinstance(state_update.get("delivery_point_type"), str):
                preview_state.delivery_point_type = state_update["delivery_point_type"].strip() or None
            if isinstance(state_update.get("delivery_address"), str):
                preview_state.delivery_address = state_update["delivery_address"].strip() or None
            if preview_state.delivery_method and self._has_sufficient_delivery_details(preview_state):
                confirmed_update = dict(state_update)
                confirmed_update["delivery_confirmed"] = True
                confirmed_update["delivery_confirmation_pending"] = False
                confirmed_update["stage"] = DialogueStage.UPSELL.value
                if not request.product.improved_model_description:
                    return DialogueTurn(
                        reply=self._confirm_delivery_and_safe_upsell_no_details(
                            request=request,
                            language=language,
                            delivery_method=preview_state.delivery_method,
                            delivery_summary=self._delivery_capture_summary(language, preview_state),
                        ),
                        suggested_action=f"confirm_delivery:{preview_state.delivery_method}",
                        state_update=confirmed_update,
                    )
                return DialogueTurn(
                    reply=self._confirm_delivery_and_offer_upsell(
                        language=language,
                        delivery_method=preview_state.delivery_method,
                        improved_name=improved_name,
                        improved_desc=detail_summary,
                        price_delta_phrase=self._upsell_price_delta_phrase(
                            language,
                            request.product.price_uah,
                            request.product.improved_model_price_uah,
                        ),
                        delivery_summary=self._delivery_capture_summary(language, preview_state),
                        phrase_seed=self._phrase_seed_for_request(
                            request,
                            "llm-confirm-delivery-with-upsell",
                            self._delivery_capture_summary(language, preview_state),
                        ),
                    ),
                    suggested_action=f"confirm_delivery:{preview_state.delivery_method}",
                    state_update=confirmed_update,
                )

        if action == "confirm_delivery" and not self._reply_mentions_upsell(reply, improved_name):
            return self._confirm_pending_delivery_and_offer_upsell(request)

        if action == "explain_upsell" and not request.product.improved_model_description:
            return DialogueTurn(
                reply=self._safe_upsell_no_details_reply(
                    request,
                    language,
                    improved_name,
                    self._phrase_seed_for_request(request, "llm-safe-upsell"),
                ),
                suggested_action="explain_upsell",
                state_update=state_update if isinstance(state_update, dict) else None,
            )
        if action.startswith("handle_objection:") and not request.product.improved_model_description:
            return DialogueTurn(
                reply=self._safe_upsell_no_details_reply(
                    request,
                    language,
                    improved_name,
                    self._phrase_seed_for_request(request, f"llm-{action}"),
                ),
                suggested_action=action,
                state_update=state_update if isinstance(state_update, dict) else None,
            )

        reply = self._postprocess_reply(request, action, reply)

        return DialogueTurn(
            reply=reply,
            suggested_action=action,
            state_update=state_update if isinstance(state_update, dict) else None,
        )

    def _extract_delivery_state_update_with_llm(self, request: ConversationReplyRequest) -> dict[str, Any] | None:
        if not self.client:
            return None

        state = request.state
        language = state.language.lower()
        system_prompt = (
            "Ти модуль структурного виділення параметрів доставки.\n"
            "Поверни тільки JSON-об'єкт без markdown.\n"
            "Заповнюй тільки поля delivery_method, delivery_city, delivery_branch, delivery_point_type, delivery_address.\n"
            "Правила:\n"
            "- якщо клієнт назвав службу доставки навіть з помилкою чи скороченням, нормалізуй у delivery_method: nova_poshta або ukrposhta;\n"
            "- якщо є слова поштомат, поштома, почтомат, постомат, це завжди nova_poshta і delivery_point_type=pickup_machine;\n"
            "- якщо є слова укрпошта, укорпошта, укрпоштою, укрпошту, укрпочта, це завжди ukrposhta;\n"
            "- якщо клієнт назвав місто, повертай його у називному відмінку;\n"
            "- якщо клієнт назвав номер відділення словами або порядковим числівником, повертай delivery_branch цифрами;\n"
            "- delivery_point_type: branch | pickup_machine | null;\n"
            "- якщо дані не згадані в останній репліці або не випливають явно з контексту, став null;\n"
            "- не вигадуй нових даних.\n"
            "Приклади:\n"
            '- "Місто Львів, поштома, чотирнадцять тридцять два" -> {"delivery_method":"nova_poshta","delivery_city":"Львів","delivery_branch":"1432","delivery_point_type":"pickup_machine","delivery_address":null}\n'
            '- "Укорпоштою" -> {"delivery_method":"ukrposhta","delivery_city":null,"delivery_branch":null,"delivery_point_type":null,"delivery_address":null}\n'
            '- "Кривий Ріг тринадцяте" -> {"delivery_method":null,"delivery_city":"Кривий Ріг","delivery_branch":"13","delivery_point_type":"branch","delivery_address":null}\n'
        )
        user_prompt = f"""
Мова: {language}
Поточний стан:
{{
  "delivery_method": {json.dumps(state.delivery_method, ensure_ascii=False)},
  "delivery_city": {json.dumps(state.delivery_city, ensure_ascii=False)},
  "delivery_branch": {json.dumps(state.delivery_branch, ensure_ascii=False)},
  "delivery_point_type": {json.dumps(state.delivery_point_type, ensure_ascii=False)},
  "delivery_address": {json.dumps(state.delivery_address, ensure_ascii=False)}
}}

Остання репліка клієнта:
{request.user_message}

Поверни JSON:
{{
  "delivery_method": "nova_poshta|ukrposhta|null",
  "delivery_city": "місто|null",
  "delivery_branch": "номер або відділення|null",
  "delivery_point_type": "branch|pickup_machine|null",
  "delivery_address": "адреса|null"
}}
""".strip()

        try:
            output_text = self.client.generate_text(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_output_tokens=300,
            )
        except Exception as exc:
            logger.warning("Delivery extraction fallback to rule-based path via %s: %s", self.settings.llm_provider, exc)
            return None

        try:
            payload = self._parse_model_payload(output_text or "")
        except Exception as exc:
            logger.warning("Delivery extraction fallback to rule-based path via %s: %s", self.settings.llm_provider, exc)
            return None
        if not isinstance(payload, dict):
            return None
        return self._sanitize_llm_delivery_state_update(request, payload)

    def _sanitize_llm_delivery_state_update(
        self,
        request: ConversationReplyRequest,
        delivery_update: dict[str, Any],
    ) -> dict[str, Any]:
        sanitized = dict(delivery_update)
        normalized_message = normalize_transcript_text(request.user_message, request.state.language.lower()).lower()
        candidate_info = DeliveryInfo()
        proposed_method = sanitized.get("delivery_method")
        if isinstance(proposed_method, str) and proposed_method.strip():
            candidate_info.method = self._normalize_delivery_method_state_value(proposed_method)
        if not candidate_info.method:
            candidate_info.method = request.state.delivery_method
        proposed_city = sanitized.get("delivery_city")
        if isinstance(proposed_city, str) and proposed_city.strip():
            normalized_city = self._normalize_city_name(proposed_city)
            if normalized_city:
                sanitized["delivery_city"] = normalized_city
                candidate_info.city = normalized_city
            else:
                sanitized.pop("delivery_city", None)
        if not candidate_info.city:
            candidate_info.city = request.state.delivery_city
        branch_value = sanitized.get("delivery_branch")
        supported_branch: str | None = None
        if isinstance(branch_value, str) and branch_value.strip():
            supported_branch = self._extract_delivery_branch_candidate(
                normalized_message,
                request.state,
                candidate_info,
            )
            if supported_branch is None:
                sanitized.pop("delivery_branch", None)
                if str(sanitized.get("delivery_point_type") or "").strip().lower() == "branch":
                    sanitized.pop("delivery_point_type", None)
            else:
                sanitized["delivery_branch"] = supported_branch
        address_value = sanitized.get("delivery_address")
        if isinstance(address_value, str) and address_value.strip():
            supported_address = self._extract_delivery_address_candidate(normalized_message, candidate_info.city)
            if supported_address is not None:
                sanitized["delivery_address"] = supported_address
            elif self._should_reject_llm_delivery_address_candidate(
                request.state,
                normalized_message,
                candidate_info,
                supported_branch,
            ):
                sanitized.pop("delivery_address", None)
        return sanitized

    def _should_reject_llm_delivery_address_candidate(
        self,
        state: ConversationState,
        normalized_message: str,
        candidate_info: DeliveryInfo,
        supported_branch: str | None,
    ) -> bool:
        if any(marker in normalized_message for marker in ADDRESS_MARKERS):
            return False
        effective_method = candidate_info.method or state.delivery_method
        effective_city = candidate_info.city or state.delivery_city
        if effective_method != "ukrposhta":
            return False
        if not effective_city:
            return True
        if self._looks_like_branch_only_retry(normalized_message):
            return True
        if state.delivery_branch or state.delivery_address:
            return False
        return bool(supported_branch)

    def _looks_like_branch_only_retry(self, normalized_message: str) -> bool:
        cleaned = normalized_message.strip().lower()
        if not cleaned:
            return False
        if any(marker in cleaned for marker in ADDRESS_MARKERS):
            return False
        if re.search(r"\b(?:відділен|отделени|номер)\b", cleaned, flags=re.IGNORECASE):
            return True
        if re.search(r"\d", cleaned):
            return True
        candidate_segments: list[str] = []
        for candidate in re.split(r"[,.!?;:]+", cleaned):
            normalized_candidate = self._normalize_malformed_branch_hundreds(candidate.strip())
            if normalized_candidate:
                candidate_segments.append(normalized_candidate)
        if cleaned not in candidate_segments:
            candidate_segments.append(self._normalize_malformed_branch_hundreds(cleaned))
        for candidate in candidate_segments:
            for parser_language in ("uk", "ru"):
                if parse_spoken_digit_sequence(candidate, parser_language) is not None:
                    return True
                if parse_spoken_number(candidate, parser_language) is not None:
                    return True
            cleaned_tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", candidate).split()
            if any(ORDINAL_BRANCH_MAP.get(token.lower()) is not None for token in cleaned_tokens):
                return True
        return False

    def _should_mark_branch_retry_uncertain(
        self,
        *,
        previous_state: ConversationState,
        current_state: ConversationState,
        normalized_message: str,
    ) -> bool:
        effective_method = current_state.delivery_method or previous_state.delivery_method
        effective_city = current_state.delivery_city or previous_state.delivery_city
        if effective_method not in {"nova_poshta", "ukrposhta"}:
            return False
        if not effective_city:
            return False
        if current_state.delivery_branch or current_state.delivery_address:
            return False
        if not self._looks_like_branch_only_retry(normalized_message):
            return False
        return True

    def _customer_context_for_prompt(self, request: ConversationReplyRequest) -> dict[str, Any]:
        customer_payload = request.customer.model_dump()
        if not request.state.delivery_confirmed:
            customer_payload["city"] = None
            customer_payload["delivery_method"] = None
            customer_payload["delivery_branch"] = None
            customer_payload["delivery_address"] = None
        return customer_payload

    def _apply_delivery_state_update(self, state: ConversationState, delivery_update: dict[str, Any]) -> ConversationState:
        updated = state.model_copy(deep=True)
        previous_method = updated.delivery_method
        previous_city = updated.delivery_city
        previous_point_type = updated.delivery_point_type
        clear_location = bool(delivery_update.pop("__clear_delivery_location", False))
        if clear_location:
            updated.delivery_branch = None
            updated.delivery_address = None
            updated.delivery_point_type = None
        if any(delivery_update.get(key) for key in ("delivery_method", "delivery_city", "delivery_branch", "delivery_address")):
            updated.delivery_lookup_failed = False
            updated.delivery_lookup_requested_branch = None
            updated.delivery_lookup_suggestions = []
        if isinstance(delivery_update.get("delivery_method"), str):
            normalized_method = self._normalize_delivery_method_state_value(delivery_update["delivery_method"])
            if normalized_method:
                updated.delivery_method = normalized_method
                if (
                    previous_method
                    and updated.delivery_method != previous_method
                    and not any(
                        key in delivery_update
                        for key in (
                            "delivery_city",
                            "delivery_branch",
                            "delivery_address",
                            "delivery_point_type",
                        )
                    )
                ):
                    updated.delivery_branch = None
                    updated.delivery_address = None
                    updated.delivery_point_type = None
        if isinstance(delivery_update.get("delivery_city"), str):
            normalized_city = self._normalize_delivery_city_state_value(
                delivery_update["delivery_city"],
                delivery_update,
                updated,
            )
            if normalized_city:
                updated.delivery_city = normalized_city
                if (
                    previous_city
                    and updated.delivery_city != previous_city
                    and not state.delivery_confirmation_pending
                    and not any(
                        key in delivery_update
                        for key in (
                            "delivery_branch",
                            "delivery_address",
                            "delivery_point_type",
                        )
                    )
                ):
                    updated.delivery_branch = None
                    updated.delivery_address = None
                    updated.delivery_point_type = None
        if isinstance(delivery_update.get("delivery_branch"), str):
            updated.delivery_branch = delivery_update["delivery_branch"].strip() or updated.delivery_branch
        if isinstance(delivery_update.get("delivery_point_type"), str):
            normalized_point_type = delivery_update["delivery_point_type"].strip().lower()
            if normalized_point_type in {"branch", "pickup_machine"}:
                updated.delivery_point_type = normalized_point_type
                if (
                    updated.delivery_point_type != previous_point_type
                    and "delivery_branch" not in delivery_update
                    and updated.delivery_branch
                ):
                    updated.delivery_branch = None
                    updated.delivery_address = None
        if isinstance(delivery_update.get("delivery_address"), str):
            address_candidate = delivery_update["delivery_address"].strip()
            if address_candidate:
                normalized_address = self._normalize_address_text(address_candidate, updated.delivery_city)
                if updated.delivery_method == "ukrposhta" and updated.delivery_address and normalized_address:
                    language = updated.language.lower() if updated.language.lower() in {"uk", "ru"} else "uk"
                    existing_parts = self._extract_ukrposhta_address_parts(updated.delivery_address)
                    incoming_parts = self._extract_ukrposhta_address_parts(normalized_address)
                    merged_parts = dict(existing_parts)
                    for key, value in incoming_parts.items():
                        if value and not merged_parts.get(key):
                            merged_parts[key] = value
                    formatted = self._format_ukrposhta_address_parts(language, merged_parts)
                    updated.delivery_address = formatted or updated.delivery_address
                else:
                    updated.delivery_address = normalized_address or updated.delivery_address
        if updated.delivery_branch and not updated.delivery_point_type:
            updated.delivery_point_type = "branch"
        if updated.delivery_point_type == "branch" and updated.delivery_branch:
            updated.delivery_address = None
        if updated.delivery_address:
            updated.delivery_branch = None
            if updated.delivery_point_type == "branch":
                updated.delivery_point_type = None
        return updated

    def _normalize_delivery_city_state_value(
        self,
        value: str,
        delivery_update: dict[str, Any],
        state: ConversationState | None = None,
    ) -> str | None:
        normalized_city = self._normalize_city_name(value)
        if normalized_city:
            return normalized_city
        candidate = str(value or "").strip(" ,.-")
        if self._looks_like_garbage_delivery_entity(candidate):
            return None
        if not any(delivery_update.get(key) for key in ("delivery_branch", "delivery_address", "delivery_point_type")):
            if state is None:
                return None
            return self._extract_unknown_delivery_settlement_candidate(candidate, state)
        compact_candidate = re.sub(r"[\s-]+", "", candidate)
        if len(compact_candidate) < 6 or self._looks_like_non_city_phrase(candidate):
            return None
        return " ".join(part[:1].upper() + part[1:] for part in candidate.split() if part)

    def _looks_like_garbage_delivery_entity(self, candidate: str) -> bool:
        cleaned = str(candidate or "").strip().lower()
        if not cleaned:
            return True
        if re.search(r"([a-zа-яіїєґё])\1{2,}", cleaned, flags=re.IGNORECASE):
            return True
        normalized = re.sub(r"[^\w\s'’іїєґ-]+", " ", cleaned, flags=re.IGNORECASE).strip()
        if not normalized:
            return True
        tokens = re.findall(r"[a-zа-яіїєґё'’-]+", normalized, flags=re.IGNORECASE)
        if not tokens:
            return True
        joined = " ".join(tokens)
        delivery_markers = (
            "нова",
            "пошта",
            "укрпошта",
            "укрпочта",
            "відділен",
            "отделен",
            "поштомат",
            "постомат",
            "област",
            "район",
            "смт",
            "місто",
            "город",
            "вулиц",
            "улиц",
            "буд",
            "дом",
            "кварт",
        )
        if any(marker in joined for marker in delivery_markers):
            return False
        if len(tokens) <= 6:
            neutral_tokens = {
                "так",
                "да",
                "угу",
                "ага",
                "ок",
                "окей",
                "добре",
                "гаразд",
                "хорошо",
                "добрый",
                "доброго",
                "дякую",
                "спасибо",
                "зрозуміло",
                "понятно",
                "слухаю",
                "слушаю",
            }
            if all(token in neutral_tokens for token in tokens):
                return True
            if any(token.startswith(("актуал", "актуальн", "підтвер", "подтверд")) for token in tokens):
                return True
            if ("замовлен" in joined or "заказ" in joined) and any(
                token.startswith(("актуал", "актуальн", "підтвер", "подтверд")) for token in tokens
            ):
                return True
            if "можу" in tokens and "говорити" in tokens:
                return True
        if len(tokens) == 1 and len(tokens[0]) >= 6 and re.search(r"(.)\1{2,}", tokens[0], flags=re.IGNORECASE):
            return True
        return False

    def _build_llm_client(self) -> Any | None:
        adapter = RuntimeLLMAdapter(self.settings)
        if not adapter.available:
            return None
        return adapter

    def _sanitize_delivery_state_update_for_commit(
        self,
        *,
        state: ConversationState,
        user_message: str,
        suggested_action: str,
        state_update: dict[str, Any],
    ) -> dict[str, Any]:
        sanitized = dict(state_update)
        confirmed_city = bool(sanitized.pop("__confirmed_delivery_city", False))
        normalized_message = normalize_transcript_text(user_message, state.language.lower()).lower()
        candidate_info = DeliveryInfo()
        proposed_method = sanitized.get("delivery_method")
        if isinstance(proposed_method, str) and proposed_method.strip():
            normalized_method = self._normalize_delivery_method_state_value(proposed_method)
            if normalized_method:
                sanitized["delivery_method"] = normalized_method
                candidate_info.method = normalized_method
            else:
                sanitized.pop("delivery_method", None)
        if not candidate_info.method:
            candidate_info.method = state.delivery_method
        proposed_city = sanitized.get("delivery_city")
        if isinstance(proposed_city, str) and proposed_city.strip():
            allow_unlisted_city = confirmed_city or str(suggested_action or "").startswith("set_delivery_city:")
            if allow_unlisted_city:
                normalized_city = self._normalize_delivery_city_state_value(
                    proposed_city,
                    sanitized,
                    state,
                )
            else:
                normalized_city = self._normalize_city_name(proposed_city)
            if normalized_city:
                sanitized["delivery_city"] = normalized_city
                candidate_info.city = normalized_city
            else:
                sanitized.pop("delivery_city", None)
                candidate_info.city = state.delivery_city
        else:
            candidate_info.city = state.delivery_city
        branch_value = sanitized.get("delivery_branch")
        supported_branch: str | None = None
        if isinstance(branch_value, str) and branch_value.strip():
            supported_branch = self._extract_delivery_branch_candidate(
                normalized_message,
                state,
                candidate_info,
            )
            if supported_branch is None:
                sanitized.pop("delivery_branch", None)
                if str(sanitized.get("delivery_point_type") or "").strip().lower() == "branch":
                    sanitized.pop("delivery_point_type", None)
            else:
                sanitized["delivery_branch"] = supported_branch
        address_value = sanitized.get("delivery_address")
        if isinstance(address_value, str) and address_value.strip():
            supported_address = self._extract_delivery_address_candidate(normalized_message, candidate_info.city)
            if supported_address is not None:
                sanitized["delivery_address"] = supported_address
            else:
                sanitized.pop("delivery_address", None)
        return sanitized

    def _advance_state(
        self,
        state: ConversationState,
        user_message: str,
        suggested_action: str,
        state_update: dict[str, Any] | None = None,
    ) -> ConversationState:
        lower_msg = user_message.lower()
        order_was_confirmed = state.order_confirmed
        delivery_was_confirmed = state.delivery_confirmed
        upsell_was_accepted = state.upsell_accepted
        stage_before_transition = state.stage
        pre_meaningful_waiting_user = (
            state.stage == DialogueStage.ORDER_CONFIRMATION
            and not state.order_confirmed
            and not state.meaningful_user_turn_confirmed
        )

        if self._is_bounded_llm_fallback_turn(state):
            if state_update:
                state_update = dict(state_update)
                state_update.pop("delivery_city", None)
                state_update.pop("delivery_branch", None)
                state_update.pop("upsell_accepted", None)
            if suggested_action == "accept_upsell":
                suggested_action = "explain_upsell_short"
            if suggested_action.startswith(
                (
                    "set_delivery_city:",
                    "set_pickup_machine_number:",
                    "ask_pickup_machine_number_full:",
                    "confirm_pickup_machine_number:",
                )
            ):
                suggested_action = "ask_delivery"

        if pre_meaningful_waiting_user and suggested_action not in {"confirm_order", "cancel_order"}:
            suggested_action = "clarify_order"
            state_update = None

        if state_update:
            if delivery_was_confirmed:
                state_update = {k: v for k, v in state_update.items() if not str(k).startswith("delivery_")}
            if upsell_was_accepted:
                state_update = {k: v for k, v in state_update.items() if not str(k).startswith("upsell_") and k != "selected_variant"}
            if "customer_city" in state_update and "delivery_city" not in state_update:
                state_update = dict(state_update)
                state_update["delivery_city"] = state_update["customer_city"]
            state_update = self._sanitize_delivery_state_update_for_commit(
                state=state,
                user_message=user_message,
                suggested_action=suggested_action,
                state_update=state_update,
            )
            for key in ("delivery_city", "delivery_method", "delivery_branch", "delivery_point_type", "delivery_address"):
                if key in state_update and isinstance(state_update[key], str):
                    if key == "delivery_city":
                        normalized_delivery_city = self._normalize_delivery_city_state_value(
                            state_update[key],
                            state_update,
                            state,
                        )
                        if normalized_delivery_city:
                            state.delivery_city = normalized_delivery_city
                    elif key == "delivery_method":
                        normalized_method = self._normalize_delivery_method_state_value(state_update[key])
                        if normalized_method:
                            state.delivery_method = normalized_method
                    elif key == "delivery_point_type":
                        normalized_point_type = state_update[key].strip().lower()
                        if normalized_point_type in {"branch", "pickup_machine"}:
                            state.delivery_point_type = normalized_point_type
                    else:
                        cleaned_value = state_update[key].strip()
                        if cleaned_value:
                            setattr(state, key, cleaned_value)

            if "selected_variant" in state_update:
                value = state_update["selected_variant"]
                if value in {"basic", "pro"}:
                    state.selected_variant = value

            if "last_objection_type" in state_update:
                value = state_update["last_objection_type"]
                state.last_objection_type = value if isinstance(value, str) and value else None
            if "bounded_llm_fallback_last_bucket" in state_update:
                value = state_update["bounded_llm_fallback_last_bucket"]
                state.bounded_llm_fallback_last_bucket = value if isinstance(value, str) and value else None
            if "bounded_llm_fallback_last_used_transcript_len" in state_update:
                value = state_update["bounded_llm_fallback_last_used_transcript_len"]
                if isinstance(value, int):
                    state.bounded_llm_fallback_last_used_transcript_len = value

            if isinstance(state_update.get("delivery_confirmed"), bool):
                state.delivery_confirmed = state_update["delivery_confirmed"]
            if isinstance(state_update.get("delivery_confirmation_pending"), bool):
                state.delivery_confirmation_pending = state_update["delivery_confirmation_pending"]
            if isinstance(state_update.get("order_confirmed"), bool):
                state.order_confirmed = state_update["order_confirmed"]

        if suggested_action == "cancel_order":
            state.order_cancelled = True
            state.order_confirmed = False
            state.delivery_confirmed = False
            state.delivery_confirmation_pending = False
            state.delivery_details_uncertain = False
            state.delivery_lookup_failed = False
            state.delivery_lookup_requested_branch = None
            state.delivery_lookup_suggestions = []
            state.upsell_offered = False
            state.upsell_accepted = False
            state.upsell_declined = False
            state.selected_variant = "basic"
            state.stage = DialogueStage.CLOSING

        if suggested_action == "confirm_order":
            if state.stage == DialogueStage.ORDER_CONFIRMATION:
                state.order_confirmed = True
                state.stage = DialogueStage.DELIVERY

        if suggested_action.startswith("set_delivery_method:"):
            method = suggested_action.split(":", maxsplit=1)[1]
            if not state.delivery_method:
                normalized_method = self._normalize_delivery_method_state_value(method)
                if normalized_method:
                    state.delivery_method = normalized_method
            state.delivery_confirmation_pending = False
            state.stage = DialogueStage.DELIVERY

        if suggested_action.startswith("set_pickup_machine_number:"):
            number = suggested_action.split(":", maxsplit=1)[1].strip()
            state.delivery_method = state.delivery_method or "nova_poshta"
            state.delivery_branch = number
            state.delivery_point_type = "pickup_machine"
            state.delivery_address = None
            state.delivery_confirmation_pending = self._has_sufficient_delivery_details(state)
            state.delivery_details_uncertain = False
            state.stage = DialogueStage.DELIVERY

        if suggested_action.startswith("ask_pickup_machine_number_full:"):
            prefix = suggested_action.split(":", maxsplit=1)[1].strip()
            if prefix and not prefix.isdigit():
                pass
            else:
                state.delivery_method = state.delivery_method or "nova_poshta"
                state.delivery_branch = prefix if prefix.isdigit() else None
                state.delivery_point_type = "pickup_machine"
                state.delivery_address = None
                state.delivery_confirmation_pending = False
                state.delivery_details_uncertain = True
                state.stage = DialogueStage.DELIVERY

        if suggested_action.startswith("confirm_pickup_machine_number:"):
            number = suggested_action.split(":", maxsplit=1)[1].strip()
            if number.isdigit():
                state.delivery_method = state.delivery_method or "nova_poshta"
                state.delivery_branch = number
                state.delivery_point_type = "pickup_machine"
                state.delivery_address = None
                state.delivery_confirmation_pending = False
                state.delivery_details_uncertain = True
                state.stage = DialogueStage.DELIVERY

        if suggested_action == "confirm_delivery" and state.delivery_method and self._has_sufficient_delivery_details(state):
            suggested_action = f"confirm_delivery:{state.delivery_method}"

        if suggested_action.startswith("confirm_delivery:"):
            if not state.delivery_method:
                state.delivery_method = suggested_action.split(":", maxsplit=1)[1]
            state.delivery_confirmation_pending = False
            state.delivery_details_uncertain = False
            state.delivery_lookup_failed = False
            state.delivery_lookup_requested_branch = None
            state.delivery_lookup_suggestions = []
            state.delivery_confirmed = True
            state.upsell_offered = True
            state.stage = DialogueStage.UPSELL

        if suggested_action == "review_delivery_details":
            state.delivery_confirmation_pending = True
            state.stage = DialogueStage.DELIVERY

        if suggested_action == "await_delivery_confirmation":
            state.delivery_confirmation_pending = True
            state.stage = DialogueStage.DELIVERY

        if suggested_action in {"ask_delivery", "ask_delivery_correction", "ask_delivery_branch_criteria"}:
            state.delivery_confirmation_pending = False
        if suggested_action == "ask_delivery_correction" and (
            state.delivery_method or state.delivery_city or state.delivery_branch or state.delivery_address
        ):
            state.delivery_details_uncertain = True
        if suggested_action == "ask_delivery_branch_criteria":
            state.delivery_details_uncertain = True

        if suggested_action.startswith("handle_objection:"):
            state.last_objection_type = suggested_action.split(":", maxsplit=1)[1]
            if stage_before_transition not in {DialogueStage.CLOSING, DialogueStage.OBJECTION_HANDLING}:
                state.stage = stage_before_transition
            else:
                state.stage = DialogueStage.OBJECTION_HANDLING

        if suggested_action in {"explain_upsell", "explain_upsell_short", "offer_upsell"}:
            state.upsell_offered = True
            state.stage = DialogueStage.UPSELL

        if suggested_action == "close_without_upsell":
            state.upsell_offered = True
            state.upsell_declined = True
            state.upsell_accepted = False
            state.selected_variant = "basic"
            state.stage = DialogueStage.CLOSING

        if suggested_action == "accept_upsell":
            state.upsell_offered = True
            state.upsell_accepted = True
            state.upsell_declined = False
            state.selected_variant = "pro"
            state.stage = DialogueStage.CLOSING

        if suggested_action == "close_without_upsell":
            state.upsell_accepted = False
            state.upsell_declined = True
            state.selected_variant = "basic"
            state.stage = DialogueStage.CLOSING

        if suggested_action == "close_without_upsell" and stage_before_transition in {
            DialogueStage.ORDER_CONFIRMATION,
            DialogueStage.DELIVERY,
        }:
            if not state.order_confirmed:
                state.stage = DialogueStage.ORDER_CONFIRMATION
            else:
                state.stage = stage_before_transition
            state.delivery_confirmation_pending = False
            state.delivery_details_uncertain = False
            state.delivery_lookup_failed = False
            state.delivery_lookup_requested_branch = None
            state.delivery_lookup_suggestions = []
            normalized_message = normalize_transcript_text(user_message, state.language.lower()).lower()
            if self._explicitly_declines_upsell(normalized_message):
                state.upsell_offered = True
                state.upsell_accepted = False
                state.upsell_declined = True
                state.selected_variant = "basic"
            else:
                state.upsell_offered = False
                state.upsell_accepted = False
                state.upsell_declined = False
                state.selected_variant = "basic"

        delivery_just_confirmed = state.delivery_confirmed and not delivery_was_confirmed
        if suggested_action.startswith("confirm_delivery:") or delivery_just_confirmed:
            state.delivery_confirmation_pending = False
            state.delivery_confirmed = True
            if suggested_action.startswith("confirm_delivery:"):
                state.upsell_offered = True
            elif not state.upsell_accepted:
                state.upsell_offered = False
            if state.stage != DialogueStage.CLOSING:
                state.stage = DialogueStage.UPSELL
        elif state.delivery_confirmed and state.stage == DialogueStage.DELIVERY:
            state.stage = DialogueStage.UPSELL

        if state.upsell_accepted:
            state.stage = DialogueStage.CLOSING

        if state.delivery_confirmation_pending and not self._has_sufficient_delivery_details(state):
            state.delivery_confirmation_pending = False
            state.delivery_details_uncertain = False

        if state.order_confirmed and state.stage == DialogueStage.ORDER_CONFIRMATION:
            state.stage = DialogueStage.DELIVERY

        if state.delivery_confirmed:
            state.delivery_confirmation_pending = False
            if state.stage in {DialogueStage.ORDER_CONFIRMATION, DialogueStage.DELIVERY}:
                state.stage = DialogueStage.UPSELL

        if state.order_confirmed and not state.delivery_confirmed and state.stage in {
            DialogueStage.UPSELL,
            DialogueStage.OBJECTION_HANDLING,
        }:
            state.stage = DialogueStage.DELIVERY

        if suggested_action != "cancel_order":
            if order_was_confirmed:
                state.order_confirmed = True
            if delivery_was_confirmed:
                state.delivery_confirmed = True
                state.delivery_confirmation_pending = False
                if state.stage in {DialogueStage.ORDER_CONFIRMATION, DialogueStage.DELIVERY}:
                    state.stage = DialogueStage.UPSELL
            if upsell_was_accepted:
                state.upsell_offered = True
                state.upsell_accepted = True
                state.upsell_declined = False
                state.selected_variant = "pro"
                state.stage = DialogueStage.CLOSING

        return state

    def _detect_objection(self, user_message: str) -> str | None:
        if self._wants_to_cancel_order(user_message):
            return None
        if self._explicitly_declines_upsell(user_message):
            return "not_needed"
        for objection_type, keywords in OBJECTION_KEYWORDS.items():
            if any(keyword in user_message for keyword in keywords):
                return objection_type
        return None

    def _explicitly_declines_upsell(self, user_message: str) -> bool:
        if any(keyword in user_message for keyword in UPSLL_DECLINE_KEEP_BASE_KEYWORDS):
            return True
        if re.search(r"\bне\s+цікав\w*\b", user_message) or re.search(r"\bне\s+интерес\w*\b", user_message):
            return True
        mentions_base = any(token in user_message for token in ("basic", "базов", "звичайн"))
        leave_as_is = "залишимо" in user_message or "оставим" in user_message or "як є" in user_message
        choose_base = any(token in user_message for token in ("дай", "дайте", "мені", "мне", "фіксу", "фиксир"))
        reject_pro = any(token in user_message for token in ("не хочу pro", "не хочу про", "без pro", "без про"))
        return (mentions_base and (leave_as_is or choose_base)) or reject_pro

    def _explicitly_accepts_upsell(self, user_message: str) -> bool:
        if any(keyword in user_message for keyword in UPSELL_ACCEPT_KEYWORDS):
            return True
        mentions_pro = "pro" in user_message or "про" in user_message
        replace_base_with_improved = (
            any(token in user_message for token in ("замін", "замен"))
            and any(token in user_message for token in ("базов", "basic"))
        )
        positive_action = any(
            token in user_message
            for token in ("додавайте", "добавляйте", "додайте", "добавьте", "беру", "візьму", "хочу", "оформлюйте")
        )
        mentions_improved = bool(re.search(r"\b(?:покращен\w*|улучшен\w*)\b", user_message, flags=re.IGNORECASE))
        accept_improved_action = any(
            token in user_message
            for token in (
                "давайте",
                "додавайте",
                "додайте",
                "добавляйте",
                "добавьте",
                "беру",
                "візьму",
                "візьмемо",
                "беремо",
                "хочу",
                "оформлю",
                "оформлюйте",
            )
        )
        return (mentions_pro and positive_action) or replace_base_with_improved or (mentions_improved and accept_improved_action)

    def _handle_objection(
        self,
        language: str,
        objection_type: str,
        product_name: str,
        improved_name: str,
        improved_desc: str,
        price_reassurance: str = "",
        phrase_seed: str | None = None,
    ) -> str:
        seed = phrase_seed or f"{improved_name}:{objection_type}"
        if objection_type == "price":
            reply = pick_phrase(
                language,
                "objection_price",
                f"{seed}:price",
                improved_name=improved_name,
                improved_desc=improved_desc,
            )
            return f"{reply} {price_tail(language, price_reassurance)}".strip()
        if objection_type == "need_time":
            return pick_phrase(
                language,
                "objection_need_time",
                f"{seed}:need_time",
                improved_name=improved_name,
                improved_desc=improved_desc,
            )
        if objection_type == "need_details":
            return pick_phrase(
                language,
                "objection_need_details",
                f"{seed}:need_details",
                improved_name=improved_name,
                improved_desc=improved_desc,
            )
        return pick_phrase(
            language,
            "objection_not_needed",
            f"{seed}:not_needed",
            improved_name=improved_name,
            improved_desc=improved_desc,
        )

    def _delivery_suffix(self, city: str | None, language: str = "uk") -> str:
        if not city:
            return ""
        if language == "ru":
            return f" для города {city}"
        return f" для міста {city}"

    def _ask_delivery(self, language: str, delivery_suffix: str, phrase_seed: str) -> str:
        return pick_phrase(
            language,
            "confirm_order",
            phrase_seed,
            delivery_suffix=delivery_suffix,
        )

    def _confirm_order_with_delivery_question(self, language: str, phrase_seed: str, delivery_suffix: str = "") -> str:
        return self._delivery_followup_question(language, phrase_seed, delivery_suffix)

    def _build_confirm_order_reply(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn | None = None,
        phrase_seed: str | None = None,
    ) -> str:
        seed = phrase_seed or self._phrase_seed_for_request(request, "confirm_order", request.user_message)
        delivery_suffix = self._delivery_suffix(request.state.delivery_city, request.state.language.lower())
        if interpreted and (interpreted.asks_price or interpreted.asks_payment or interpreted.asks_product_question or interpreted.asks_delivery):
            direct_answer = self._build_direct_question_answer(request, interpreted, stage="order_confirmation")
            if direct_answer:
                return (
                    f"{direct_answer} "
                    f"{self._delivery_followup_question(request.state.language.lower(), seed, delivery_suffix)}"
                ).strip()
        if self._asks_price_question(request.user_message.lower()):
            return self._answer_price_and_ask_delivery(request, phrase_seed=seed)
        return self._confirm_order_with_delivery_question(request.state.language.lower(), seed, delivery_suffix)

    def _answer_price_and_ask_delivery(self, request: ConversationReplyRequest, phrase_seed: str | None = None) -> str:
        language = request.state.language.lower()
        seed = phrase_seed or self._phrase_seed_for_request(request, "price-and-delivery", request.user_message)
        raw_price = request.product.price_uah
        if isinstance(raw_price, float) and raw_price.is_integer():
            price = str(int(raw_price))
        else:
            price = str(raw_price)
        if language == "ru":
            return (
                f"Да, конечно. Стоимость {request.product.name} составляет {price} гривен. "
                f"{self._delivery_followup_question(language, seed, self._delivery_suffix(request.state.delivery_city, language))}"
            )
        return (
            f"Так, звісно. Вартість {request.product.name} становить {price} гривень. "
            f"{self._delivery_followup_question(language, seed, self._delivery_suffix(request.state.delivery_city, language))}"
        )

    def _delivery_followup_question(self, language: str, phrase_seed: str, delivery_suffix: str = "") -> str:
        return pick_phrase(
            language,
            "confirm_order",
            phrase_seed,
            delivery_suffix=delivery_suffix,
        )

    def _build_direct_question_answer(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        stage: str,
    ) -> str:
        parts: list[str] = []
        if interpreted.asks_price:
            parts.append(self._price_answer_only(request, stage=stage))
        if interpreted.asks_payment:
            parts.append(self._payment_answer_only(request))
        if interpreted.asks_product_question:
            parts.append(self._product_answer_only(request, stage=stage))
        if interpreted.asks_delivery:
            parts.append(self._delivery_answer_only(request))
        if interpreted.asks_service_wrap_up and stage == "upsell":
            parts.append(self._upsell_wrap_up_answer_only(request.state.language.lower()))
        return " ".join(part for part in parts if part).strip()

    def _answer_pre_confirmation_question(self, request: ConversationReplyRequest, interpreted: InterpretedTurn) -> str:
        direct_answer = self._build_direct_question_answer(request, interpreted, stage="order_confirmation")
        if direct_answer:
            return f"{direct_answer} {self._ask_order_actuality_followup(request.state.language.lower())}".strip()
        return self._clarify_order(request.state.language.lower(), request.product.name)

    def _compose_delivery_stage_reply(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        base_reply: str,
    ) -> str:
        direct_answer = self._build_direct_question_answer(request, interpreted, stage="delivery")
        if not direct_answer:
            return base_reply
        if direct_answer.strip() == base_reply.strip():
            return base_reply
        return f"{direct_answer} {base_reply}".strip()

    def _compose_objection_reply(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        objection_type: str,
        improved_name: str,
        improved_desc: str,
        price_reassurance: str = "",
    ) -> str:
        language = request.state.language.lower()
        phrase_seed = self._phrase_seed_for_request(request, f"objection-{objection_type}", request.user_message)
        base_reply = self._handle_objection(
            language,
            objection_type,
            request.product.name,
            improved_name,
            improved_desc,
            price_reassurance,
            phrase_seed=phrase_seed,
        )
        direct_answer = self._build_direct_question_answer(request, interpreted, stage="upsell")
        followup_question = self._objection_followup_question(language, objection_type)
        if not direct_answer:
            return self._append_followup_question(base_reply, followup_question)
        combined_reply = f"{base_reply} {direct_answer}".strip()
        return self._append_followup_question(combined_reply, followup_question)

    def _price_answer_only(self, request: ConversationReplyRequest, stage: str = "") -> str:
        if stage == "upsell":
            return self._upsell_price_answer_only(request)
        language = request.state.language.lower()
        raw_price = request.product.price_uah
        if isinstance(raw_price, float) and raw_price.is_integer():
            price = str(int(raw_price))
        else:
            price = str(raw_price)
        if language == "ru":
            return f"Стоимость {request.product.name} составляет {price} гривен."
        return f"Вартість {request.product.name} становить {price} гривень."

    def _payment_answer_only(self, request: ConversationReplyRequest) -> str:
        language = request.state.language.lower()
        if language == "ru":
            return "Да, оплата при получении есть: можно оформить наложенный платеж у перевозчика."
        return "Так, післяплата є: можна оформити оплату при отриманні у перевізника."

    def _product_answer_only(self, request: ConversationReplyRequest, stage: str) -> str:
        language = request.state.language.lower()
        improved_name = self._safe_improved_name(request, language)
        improved_desc = request.product.improved_model_description or self._safe_improved_fallback_description(language)
        user_message = request.user_message.lower()
        if stage == "upsell":
            if language == "ru":
                return f"{improved_name} отличается тем, что {improved_desc}."
            return f"{improved_name} відрізняється тим, що {improved_desc}."
        if any(token in user_message for token in ("потуж", "мощност", "ват")):
            if language == "ru":
                return (
                    f"Точную мощность {request.product.name} я сейчас не вижу в карточке, "
                    "но это базовая модель для ежедневного домашнего использования."
                )
            return (
                f"Точну потужність {request.product.name} я зараз не бачу в картці, "
                "але це базова модель для щоденного домашнього користування."
            )
        if language == "ru":
            return (
                f"{request.product.name} — это базовая модель для ежедневного использования дома, "
                "она рассчитана на обычную сушку и аккуратную укладку."
            )
        return (
            f"{request.product.name} — це базова модель для щоденного користування вдома, "
            "вона добре підходить для звичайного сушіння й акуратної укладки."
        )

    def _delivery_answer_only(self, request: ConversationReplyRequest) -> str:
        return self._explain_delivery_options(
            request.state.language.lower(),
            request.state.delivery_city,
            self._phrase_seed_for_request(request, "delivery-options-answer", request.user_message),
        )

    def _cancel_order_reply(self, language: str) -> str:
        if language == "ru":
            return "Хорошо, отменяю это заказ. Спасибо, что сразу сказали."
        return "Добре, скасовую це замовлення. Дякую, що одразу сказали."

    def _safe_improved_name(self, request: ConversationReplyRequest, language: str) -> str:
        if request.product.improved_model_name:
            return request.product.improved_model_name
        if language == "ru":
            return f"обновлённая версия {request.product.name}"
        return f"оновлена версія {request.product.name}"

    def _safe_improved_fallback_description(self, language: str) -> str:
        if language == "ru":
            return "это обновлённая версия, но точных дополнительных отличий сейчас в карточке не вижу"
        return "це оновлена версія, але точних додаткових відмінностей зараз у картці не бачу"

    def _safe_upsell_no_details_reply(
        self,
        request: ConversationReplyRequest,
        language: str,
        improved_name: str,
        phrase_seed: str | None = None,
    ) -> str:
        seed = phrase_seed or self._phrase_seed_for_request(request, "safe-upsell", request.user_message)
        price_delta_phrase = self._upsell_price_delta_phrase(
            language,
            request.product.price_uah,
            request.product.improved_model_price_uah,
        )
        capitalized_price_delta = price_delta_phrase[:1].upper() + price_delta_phrase[1:] if price_delta_phrase else ""
        base_reply = pick_phrase(
            language,
            "safe_upsell_no_details",
            seed,
            improved_name=improved_name,
            price_delta_phrase=price_delta_phrase,
            price_delta_phrase_capitalized=capitalized_price_delta,
        )
        return self._append_followup_question(base_reply, self._upsell_decision_question(language, seed))

    def _confirm_delivery_and_safe_upsell_no_details(
        self,
        request: ConversationReplyRequest,
        language: str,
        delivery_method: str,
        delivery_summary: str = "",
    ) -> str:
        seed = self._phrase_seed_for_request(request, "confirm-delivery-no-details", delivery_summary)
        price_delta_phrase = self._upsell_price_delta_phrase(
            language,
            request.product.price_uah,
            request.product.improved_model_price_uah,
        )
        capitalized_price_delta = price_delta_phrase[:1].upper() + price_delta_phrase[1:] if price_delta_phrase else ""
        return pick_phrase(
            language,
            "confirm_delivery_no_details",
            seed,
            delivery_text="Новой почтой" if language == "ru" and delivery_method == "nova_poshta" else (
                "Укрпочтой" if language == "ru" else (
                    "Новою поштою" if delivery_method == "nova_poshta" else "Укрпоштою"
                )
            ),
            delivery_summary=delivery_summary,
            improved_name=self._safe_improved_name(request, language),
            price_delta_phrase_capitalized=capitalized_price_delta,
        )

    def _upsell_copy_parts(
        self,
        request: ConversationReplyRequest,
        language: str,
    ) -> tuple[str, str, str, str]:
        improved_name = self._safe_improved_name(request, language)
        base_desc = request.product.improved_model_description or self._safe_improved_fallback_description(language)
        if not request.product.improved_model_description:
            return improved_name, base_desc, base_desc, ""
        improved_desc = get_product_benefit_text(language, request.product.name, improved_name, base_desc)
        detail_summary = get_product_detail_summary(language, request.product.name, improved_name, improved_desc)
        price_reassurance = get_product_price_reassurance(language, request.product.name, improved_name, improved_desc)
        return improved_name, improved_desc, detail_summary, price_reassurance

    def _ask_order_actuality_followup(self, language: str) -> str:
        if language == "ru":
            return "Подскажите, пожалуйста, заказ еще актуален?"
        return "Підкажіть, будь ласка, замовлення ще актуальне?"

    def _upsell_decision_question(self, language: str, phrase_seed: str | None = None) -> str:
        return pick_phrase(language, "upsell_decision_question", phrase_seed or f"{language}:upsell-decision")

    def _objection_followup_question(self, language: str, objection_type: str) -> str:
        if objection_type == "need_time":
            if language == "ru":
                return "Подскажите, пожалуйста, оставляем базовую модель или коротко ещё пояснить разницу?"
            return "Підкажіть, будь ласка, залишаємо базову модель чи коротко ще пояснити різницю?"
        if objection_type == "need_details":
            if language == "ru":
                return "Подсказать ещё коротко разницу или сразу добавить AirStyle Pro?"
            return "Підказати ще коротко різницю чи одразу додати AirStyle Pro?"
        return self._upsell_decision_question(language, f"{language}:objection:{objection_type}")

    def _append_followup_question(self, reply: str, question: str) -> str:
        cleaned_reply = reply.strip()
        if not cleaned_reply:
            return question
        if "?" in cleaned_reply:
            return cleaned_reply
        if cleaned_reply[-1] not in ".!?":
            cleaned_reply += "."
        return f"{cleaned_reply} {question}".strip()

    def _postprocess_reply(self, request: ConversationReplyRequest, action: str, reply: str) -> str:
        state = request.state
        language = state.language.lower()
        if (
            state.stage == DialogueStage.ORDER_CONFIRMATION
            and not state.order_confirmed
            and action in {"confirm_order", "reassure_customer"}
        ):
            lowered = reply.lower()
            has_question = "?" in reply
            mentions_delivery = any(
                token in lowered
                for token in ("доставка", "доставк", "пошта", "почта", "відправити", "отправить")
            )
            if not has_question and not mentions_delivery:
                base_reply = reply.rstrip()
                if base_reply and base_reply[-1] not in ".!?":
                    base_reply += "."
                reply = (
                    f"{base_reply} "
                    f"{self._delivery_followup_question(language, self._phrase_seed_for_request(request, 'postprocess-confirm-order'))}"
                ).strip()
            if self._asks_price_question(request.user_message.lower()) and not self._reply_mentions_price(reply, request.product.price_uah):
                reply = self._answer_price_and_ask_delivery(request)
        if (
            state.stage in {DialogueStage.UPSELL, DialogueStage.OBJECTION_HANDLING}
            and action == "explain_upsell"
            and "?" not in reply
        ):
            reply = self._append_followup_question(
                reply,
                self._upsell_decision_question(language, self._phrase_seed_for_request(request, "postprocess-upsell")),
            )
        if (
            state.stage in {DialogueStage.UPSELL, DialogueStage.OBJECTION_HANDLING}
            and action in {"explain_upsell", "explain_upsell_short"}
            and self._asks_price_question(request.user_message.lower())
        ):
            improved_total = self._format_price_amount(request.product.improved_model_price_uah)
            if improved_total and improved_total not in reply:
                direct = self._upsell_price_answer_only(request)
                reply = f"{direct} {reply}".strip() if direct else reply
        if (
            state.stage in {DialogueStage.UPSELL, DialogueStage.OBJECTION_HANDLING}
            and action.startswith("handle_objection:")
            and "?" not in reply
        ):
            objection_type = action.split(":", maxsplit=1)[1]
            reply = self._append_followup_question(
                reply,
                self._objection_followup_question(language, objection_type),
            )
        return self._sanitize_rendered_reply(language, reply)

    def _acknowledge_greeting(self, language: str, product_name: str, *, short: bool = False) -> str:
        if short:
            if language == "ru":
                return "Подскажите, пожалуйста, по заказу всё ещё актуально?"
            return "Підкажіть, будь ласка, замовлення ще актуальне?"
        if language == "ru":
            return (
                f"Добрый день. Звоню по вашему заказу на {product_name}. "
                "Подскажите, пожалуйста, заказ ещё актуален?"
            )
        return (
            f"Доброго дня. Телефоную щодо вашого замовлення на {product_name}. "
            "Підкажіть, будь ласка, замовлення ще актуальне?"
        )

    def _clarify_order(self, language: str, product_name: str, *, short: bool = False) -> str:
        if short:
            if language == "ru":
                return f"Подскажите, пожалуйста, заказ на {product_name} ещё актуален?"
            return f"Підкажіть, будь ласка, замовлення на {product_name} ще актуальне?"
        if language == "ru":
            return (
                f"Подскажу коротко: это {product_name}, базовая модель на каждый день. "
                "Звоню по вашему заказу на неё. Подскажите, пожалуйста, он ещё актуален?"
            )
        return (
            f"Коротко підкажу: це {product_name}, базова модель на щодень. "
            "Телефоную щодо вашого замовлення на неї. Підкажіть, будь ласка, воно ще актуальне?"
        )

    def _short_order_reanchor_reply(self, language: str, product_name: str, *, mode: str) -> str:
        if mode == "presence_check":
            if language == "ru":
                return f"Да, я вас слышу. Подскажите, пожалуйста, заказ на {product_name} ещё актуален?"
            return f"Так, я вас чую. Підкажіть, будь ласка, замовлення на {product_name} ще актуальне?"
        if mode == "availability_ack":
            if language == "ru":
                return f"Отлично. Подскажите, пожалуйста, заказ на {product_name} ещё актуален?"
            return f"Чудово. Підкажіть, будь ласка, замовлення на {product_name} ще актуальне?"
        if language == "ru":
            return f"Подскажите, пожалуйста, мы говорим о вашем заказе на {product_name}. Он ещё актуален?"
        return f"Підкажіть, будь ласка, ми розмовляємо щодо вашого замовлення на {product_name}. Воно ще актуальне?"

    def _soft_order_confirmation_follow_up(self, language: str, product_name: str, *, classification: str) -> str:
        if classification == "listening_ack_only":
            if language == "ru":
                return f"Отлично, я вас слышу. Подскажите, пожалуйста, заказ на {product_name} ещё актуален?"
            return f"Чудово, я вас чую. Підкажіть, будь ласка, замовлення на {product_name} ще актуальне?"
        if language == "ru":
            return f"Подскажите, пожалуйста, заказ на {product_name} ещё актуален?"
        return f"Підкажіть, будь ласка, замовлення на {product_name} ще актуальне?"

    def _classify_order_signal(self, state: ConversationState, interpreted: InterpretedTurn) -> str | None:
        if state.stage != DialogueStage.ORDER_CONFIRMATION or state.order_confirmed:
            return None
        reanchor_mode = self._order_reanchor_mode(interpreted.raw_message)
        if reanchor_mode:
            return reanchor_mode
        if interpreted.positive and self._has_explicit_order_confirmation(interpreted):
            return "explicit_confirmation"
        if self._looks_like_ambiguous_order_confirmation(interpreted):
            return "ambiguous_ack"
        return None

    def _classify_order_confirmation_business_class(
        self,
        state: ConversationState,
        interpreted: InterpretedTurn,
    ) -> str | None:
        if state.stage != DialogueStage.ORDER_CONFIRMATION or state.order_confirmed:
            return None
        normalized = interpreted.normalized_message
        if not normalized:
            return None
        if self._looks_like_doubtful_asr_greeting(interpreted.raw_message) or self._looks_like_doubtful_asr_greeting(normalized):
            return "doubtful_asr_greeting"
        if interpreted.order_signal == "explicit_confirmation":
            return "confirmed_order_relevant"
        if interpreted.confirmation_outcome == "weak_yes" and not self._looks_like_ambiguous_order_confirmation(interpreted):
            return "confirmed_order_relevant"
        if interpreted.wants_details:
            return None
        if (
            interpreted.order_signal in {"presence_check", "availability_ack"}
            or self._looks_like_listening_ack_only(normalized)
        ):
            return "listening_ack_only"
        return None

    def _explain_product(self, language: str, product_name: str) -> str:
        if language == "ru":
            return (
                f"Коротко: {product_name} это базовая удобная модель на каждый день. "
                "Если по заказу всё актуально, подскажите, пожалуйста, и я сразу перейду к доставке."
            )
        return (
            f"Коротко: {product_name} це базова зручна модель на щодень. "
            "Якщо замовлення ще актуальне, підкажіть, будь ласка, і я одразу перейду до доставки."
        )

    def _delivery_reminder(self, language: str, delivery_suffix: str, phrase_seed: str) -> str:
        return pick_phrase(language, "delivery_reminder", phrase_seed, city_suffix=delivery_suffix)

    def _explain_delivery_options(self, language: str, city: str | None, phrase_seed: str) -> str:
        city_suffix = self._delivery_suffix(city, language)
        return pick_phrase(language, "delivery_options", phrase_seed, city_suffix=city_suffix)

    def _confirm_delivery_and_offer_upsell(
        self,
        language: str,
        delivery_method: str,
        improved_name: str,
        improved_desc: str,
        price_delta_phrase: str,
        delivery_summary: str = "",
        phrase_seed: str = "",
    ) -> str:
        delivery_text = (
            "Новой почтой"
            if language == "ru" and delivery_method == "nova_poshta"
            else "Укрпочтой"
            if language == "ru"
            else "Новою поштою"
            if delivery_method == "nova_poshta"
            else "Укрпоштою"
        )
        return pick_phrase(
            language,
            "confirm_delivery_with_upsell",
            phrase_seed or f"{language}:confirm-delivery",
            delivery_text=delivery_text,
            delivery_summary=delivery_summary,
            improved_name=improved_name,
            improved_desc=improved_desc,
            price_delta_phrase=price_delta_phrase,
        )

    def _review_delivery_details(self, language: str, state: ConversationState, phrase_seed: str) -> str:
        method_text = self._delivery_method_label(language, state.delivery_method)
        summary = self._delivery_capture_summary(language, state)
        if state.delivery_details_uncertain:
            correction_prompt = self._delivery_uncertain_retry_prompt(language, state)
            return pick_phrase(
                language,
                "review_delivery_uncertain",
                f"{phrase_seed}:uncertain",
                method_text=method_text,
                summary=summary,
                correction_prompt=correction_prompt,
            )
        return pick_phrase(
            language,
            "review_delivery_details",
            phrase_seed,
            method_text=method_text,
            summary=summary,
        )

    def _confirm_pending_delivery_and_offer_upsell(self, request: ConversationReplyRequest) -> DialogueTurn:
        language = request.state.language.lower()
        if not request.state.delivery_method or not self._has_sufficient_delivery_details(request.state):
            if not request.state.delivery_method:
                return DialogueTurn(
                    reply=self._delivery_reminder(
                        language,
                        self._delivery_suffix(request.state.delivery_city, language),
                        self._phrase_seed_for_request(request, "confirm-delivery-reminder"),
                    ),
                    suggested_action="ask_delivery",
                )
            return DialogueTurn(
                reply=self._request_missing_delivery_details(
                    language,
                    request.state.delivery_method,
                    request.state,
                ),
                suggested_action="ask_delivery",
            )
        improved_name, improved_desc, detail_summary, _ = self._upsell_copy_parts(request, language)
        effective_detail_summary = detail_summary
        if self._is_live_runtime(request):
            effective_detail_summary = self._shorten_upsell_fragment_for_live(detail_summary, max_words=12)
            if not effective_detail_summary:
                effective_detail_summary = self._shorten_upsell_fragment_for_live(improved_desc, max_words=12)
        if not request.product.improved_model_description:
            return DialogueTurn(
                reply=self._confirm_delivery_and_safe_upsell_no_details(
                    request=request,
                    language=language,
                    delivery_method=request.state.delivery_method,
                    delivery_summary=self._delivery_capture_summary(language, request.state),
                ),
                suggested_action=f"confirm_delivery:{request.state.delivery_method}",
            )
        return DialogueTurn(
            reply=self._confirm_delivery_and_offer_upsell(
                language=language,
                delivery_method=request.state.delivery_method,
                improved_name=improved_name,
                improved_desc=effective_detail_summary,
                price_delta_phrase=self._upsell_price_delta_phrase(
                    language,
                    request.product.price_uah,
                    request.product.improved_model_price_uah,
                ),
                delivery_summary=self._delivery_capture_summary(language, request.state),
                phrase_seed=self._phrase_seed_for_request(
                    request,
                    "confirm-delivery-with-upsell",
                    self._delivery_capture_summary(language, request.state),
                ),
            ),
            suggested_action=f"confirm_delivery:{request.state.delivery_method}",
        )

    def _ask_delivery_correction(self, language: str, state: ConversationState) -> str:
        if not state.delivery_method:
            if language == "ru":
                return "Хорошо, тогда подскажите ещё раз данные для отправки: служба доставки, город, отделение или адрес."
            return "Добре, тоді підкажіть ще раз дані для відправки: служба доставки, місто, відділення або адреса."
        method_text = self._delivery_method_label(language, state.delivery_method)
        summary = self._delivery_capture_summary(language, state)
        correction_prompt = self._delivery_uncertain_retry_prompt(language, state)
        if language == "ru":
            if summary:
                return f"Хорошо, тогда перепроверим {method_text}{summary}. Если нужно исправить, {correction_prompt}."
            return f"Хорошо, тогда {method_text.lower()} уточню ещё раз. {correction_prompt[:1].upper() + correction_prompt[1:]}."
        if summary:
            return f"Добре, тоді ще раз звірю {method_text}{summary}. Якщо потрібно виправити, {correction_prompt}."
        return f"Добре, тоді {method_text.lower()} уточню ще раз. {correction_prompt[:1].upper() + correction_prompt[1:]}."

    def _request_missing_delivery_details(self, language: str, method: str, state: ConversationState) -> str:
        method_text = self._delivery_method_label(language, method)
        summary = self._delivery_capture_summary(language, state)
        missing_prompt = self._missing_delivery_details_prompt(language, method, state)
        if (
            state.delivery_details_uncertain
            and state.delivery_city
            and not state.delivery_branch
            and not state.delivery_address
            and state.delivery_point_type != "pickup_machine"
        ):
            if language == "ru":
                return (
                    f"Пока зафиксировала {method_text}{summary}. "
                    "Номер отделения не поймала, подскажите, пожалуйста, только номер отдельно."
                )
            return (
                f"Поки зафіксувала {method_text}{summary}. "
                "Номер відділення не зловила, підкажіть, будь ласка, тільки номер окремо."
            )
        if state.delivery_details_uncertain and summary:
            correction_prompt = self._delivery_uncertain_retry_prompt(language, state)
            if language == "ru":
                return f"Правильно поняла пока так: {method_text}{summary}. {missing_prompt} Если нет, {correction_prompt}"
            return f"Правильно зрозуміла поки так: {method_text}{summary}. {missing_prompt} Якщо ні, {correction_prompt}"
        if state.delivery_details_uncertain:
            if language == "ru":
                return (
                    f"Извините, не совсем поняла, но пока услышала {method_text}. "
                    f"{missing_prompt} Если нет, подскажите, пожалуйста, ещё раз."
                )
            return (
                f"Перепрошую, не зовсім зрозуміла, але поки почула {method_text}. "
                f"{missing_prompt} Якщо ні, підкажіть, будь ласка, ще раз."
            )
        if language == "ru":
            return f"Хорошо, {method_text} зафиксировала{summary}. {missing_prompt}"
        return f"Добре, {method_text} зафіксувала{summary}. {missing_prompt}"

    def _delivery_method_label(self, language: str, method: str | None) -> str:
        if method == "ukrposhta":
            return "Укрпочта" if language == "ru" else "Укрпошта"
        return "Новая почта" if language == "ru" else "Нова пошта"

    def _contains_delivery_keyword(self, message: str, keyword: str) -> bool:
        return bool(re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", message, flags=re.IGNORECASE))

    def _contains_early_closing_text(self, reply: str) -> bool:
        lowered = reply.lower()
        closing_markers = (
            "допомогти",
            "звертайтесь",
            "обращайтесь",
            "гарного дня",
            "хорошего дня",
            "до побачення",
            "до свидания",
            "если решите",
            "якщо вирішите",
        )
        return any(marker in lowered for marker in closing_markers)

    def _wants_to_cancel_order(self, user_message: str) -> bool:
        return any(keyword in user_message for keyword in CANCEL_ORDER_KEYWORDS)

    def _reply_mentions_delivery_question(self, reply: str) -> bool:
        lowered = reply.lower()
        has_delivery_keyword = any(
            token in lowered
            for token in (
                "доставк",
                "пошта",
                "почта",
                "укрпошта",
                "укрпочта",
                "нова пошта",
                "новая почта",
            )
        )
        has_question = "?" in reply or any(
            token in lowered for token in ("підкажіть", "подскажите", "який", "какий", "оберемо", "выберем")
        )
        return has_delivery_keyword and has_question

    def _reply_mentions_upsell(self, reply: str, improved_name: str) -> bool:
        lowered = reply.lower()
        return (
            improved_name.lower() in lowered
            or "покращен" in lowered
            or "улучшен" in lowered
            or "різниц" in lowered
            or "разниц" in lowered
        )

    def _reply_mentions_price(self, reply: str, price_uah: int | None) -> bool:
        lowered = reply.lower()
        if price_uah is not None and str(price_uah) in reply:
            return True
        return any(token in lowered for token in ("вартість", "стоимость", "кошту", "ціна", "цена", "до сплати", "к оплате"))

    def _order_reanchor_mode(self, user_message: str) -> str | None:
        cleaned = re.sub(r"[^a-zа-яіїєґ0-9\s]", " ", user_message.lower(), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return "generic_reanchor"
        if cleaned in {"hi", "hello", "hey"}:
            return "generic_reanchor"
        if any(
            phrase in cleaned
            for phrase in (
                "вы тут",
                "ви тут",
                "вы здесь",
                "ви тут є",
                "меня слышно",
                "мене чути",
                "я вас плохо слышу",
                "я вас погано чую",
                "вас плохо слышно",
                "вас погано чути",
                "вы на связи",
                "ви на зв язку",
            )
        ):
            return "presence_check"
        tokens = cleaned.split()
        if any(token in {"тут", "слышно", "чути", "слышу", "чую", "плохо", "погано", "ау", "алло", "аллоу"} for token in tokens):
            short_presence_tokens = {
                "вы",
                "ви",
                "тут",
                "слышно",
                "чути",
                "слышу",
                "чую",
                "плохо",
                "погано",
                "меня",
                "мене",
                "вас",
                "я",
                "ау",
                "алло",
                "аллоу",
                "есть",
                "є",
                "на",
                "связи",
                "зв язку",
            }
            if all(token in short_presence_tokens for token in tokens):
                return "presence_check"
        listening_tokens = {"слухаю", "слушаю", "слухав", "слушал", "алло", "аллоу"}
        if not any(token in listening_tokens for token in tokens):
            availability_tokens = {"зручно", "удобно", "це", "это", "мені", "мне", "так", "да", "зараз", "сейчас"}
            if any(token in {"зручно", "удобно"} for token in tokens) and all(
                token in availability_tokens for token in tokens
            ):
                return "availability_ack"
            return None
        if (
            tokens
            and tokens[0] in WEAK_YES_MARKERS
            and len(tokens) <= 6
            and "вас" in tokens
            and ("слухаю" in tokens or "слушаю" in tokens)
        ):
            return None
        allowed_tokens = listening_tokens | {"так", "да", "я", "вас", "добрий", "день", "добрый"}
        if all(token in allowed_tokens for token in tokens):
            return "availability_ack"
        return None

    def _needs_order_reanchor(self, user_message: str) -> bool:
        return self._order_reanchor_mode(user_message) is not None

    def _resolve_language_behavior(self, state: ConversationState, user_message: str) -> LanguageDetection:
        normalized = user_message.strip().lower()
        current_render_language = state.language.lower() if state.language.lower() in {"uk", "ru"} else "uk"
        sticky_language = (
            state.last_explicit_language.lower()
            if isinstance(state.last_explicit_language, str) and state.last_explicit_language.lower() in {"uk", "ru"}
            else current_render_language
        )
        explicit_language = self._detect_explicit_language_switch(normalized)
        if explicit_language:
            return LanguageDetection(
                input_mode=explicit_language,
                render_language=explicit_language,
                explicit_language=explicit_language,
            )
        detected = self._detect_customer_language(user_message)
        if not detected:
            fallback_mode = state.language_mode if state.language_mode in {"uk", "ru", "mixed"} else sticky_language
            return LanguageDetection(input_mode=fallback_mode, render_language=current_render_language)
        if detected.input_mode == "mixed":
            return LanguageDetection(
                input_mode="mixed",
                render_language=sticky_language,
                ru_score=detected.ru_score,
                uk_score=detected.uk_score,
            )
        if detected.input_mode == current_render_language:
            return detected
        strong_switch = abs(detected.ru_score - detected.uk_score) >= 2 or max(detected.ru_score, detected.uk_score) >= 4
        if state.stage != DialogueStage.ORDER_CONFIRMATION:
            if self._has_strong_language_keyword(normalized, detected.input_mode):
                detected.explicit_language = detected.input_mode
                return detected
            if state.delivery_method:
                return LanguageDetection(
                    input_mode="mixed",
                    render_language=sticky_language,
                    ru_score=detected.ru_score,
                    uk_score=detected.uk_score,
                )
            if strong_switch:
                detected.explicit_language = detected.input_mode
                return detected
            return LanguageDetection(
                input_mode="mixed",
                render_language=sticky_language,
                ru_score=detected.ru_score,
                uk_score=detected.uk_score,
            )
        if self._has_strong_language_keyword(normalized, detected.input_mode):
            detected.explicit_language = detected.input_mode
            return detected
        if strong_switch:
            detected.explicit_language = detected.input_mode
            return detected
        return LanguageDetection(
            input_mode="mixed",
            render_language=sticky_language,
            ru_score=detected.ru_score,
            uk_score=detected.uk_score,
        )

    def _detect_explicit_language_switch(self, normalized_message: str) -> str | None:
        if not normalized_message:
            return None
        ru_switch_markers = (
            "по-русски",
            "по русски",
            "на русском",
            "русском языке",
            "говорите по-русски",
            "можно по-русски",
            "давайте по-русски",
        )
        uk_switch_markers = (
            "українською",
            "по-українськи",
            "по українськи",
            "украинском языке",
            "говоріть українською",
            "можна українською",
            "давайте українською",
        )
        if any(marker in normalized_message for marker in ru_switch_markers):
            return "ru"
        if any(marker in normalized_message for marker in uk_switch_markers):
            return "uk"
        return None

    def _detect_customer_language(self, user_message: str) -> LanguageDetection | None:
        normalized = user_message.strip().lower()
        if not normalized:
            return None
        tokens = set(re.findall(r"[a-zа-яіїєґё]+", normalized, flags=re.IGNORECASE))
        ru_token_markers = {"да", "но", "заказ", "цена", "мне", "можно", "куда", "туда", "обычно"}
        uk_token_markers = {"так", "але", "замовлення", "ціна", "мені", "можна", "куди", "туди", "зазвичай"}
        has_ru_tokens = any(token in tokens for token in ru_token_markers)
        has_uk_tokens = any(token in tokens for token in uk_token_markers)
        ru_score = sum(2 for char in normalized if char in "ыэёъ")
        uk_score = sum(2 for char in normalized if char in "іїєґ")
        ru_score += sum(1 for token in RU_LANGUAGE_MARKERS if token in normalized)
        uk_score += sum(1 for token in UK_LANGUAGE_MARKERS if token in normalized)
        ru_score += sum(
            1
            for token in tokens
            if token
            in {
                "да",
                "но",
                "цену",
                "цена",
                "нужен",
                "нужно",
                "сынок",
                "оформлял",
                "почтой",
                "можно",
                "лучше",
                "удобнее",
                "куда",
                "туда",
                "обычно",
                "мне",
                "меня",
                "русски",
            }
        )
        uk_score += sum(
            1
            for token in tokens
            if token
            in {
                "так",
                "але",
                "ціну",
                "ціна",
                "потрібен",
                "потрібно",
                "синок",
                "оформляв",
                "поштою",
                "можна",
                "краще",
                "зручніше",
                "куди",
                "туди",
                "зазвичай",
                "мені",
                "мене",
                "українською",
            }
        )
        if ru_score == 0 and uk_score == 0:
            return None
        if ru_score > 0 and uk_score > 0:
            score_gap = abs(ru_score - uk_score)
            if (has_ru_tokens and has_uk_tokens) or score_gap <= 1 or min(ru_score, uk_score) >= 3:
                return LanguageDetection(
                    input_mode="mixed",
                    render_language=None,
                    ru_score=ru_score,
                    uk_score=uk_score,
                )
        detected_mode = "ru" if ru_score > uk_score else "uk"
        return LanguageDetection(
            input_mode=detected_mode,
            render_language=detected_mode,
            ru_score=ru_score,
            uk_score=uk_score,
        )

    def _has_strong_language_keyword(self, normalized_message: str, language: str) -> bool:
        markers = RU_LANGUAGE_MARKERS if language == "ru" else UK_LANGUAGE_MARKERS
        return any(marker in normalized_message for marker in markers)

    def _should_confirm_with_mixed_question(self, interpreted: InterpretedTurn) -> bool:
        cleaned = interpreted.normalized_message.replace("-", " ")
        cleaned = re.sub(r"[^\w\s'’іїєґ]+", " ", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        tokens = cleaned.split()
        if any(token in {"зручно", "удобно"} for token in tokens):
            return True
        return any(token in {"але", "но", "спочатку", "сначала", "далі", "дальше"} for token in tokens[1:])

    def _delivery_update_has_meaningful_details(self, delivery_update: dict[str, Any]) -> bool:
        return any(
            isinstance(delivery_update.get(key), str) and delivery_update.get(key, "").strip()
            for key in ("delivery_method", "delivery_city", "delivery_branch", "delivery_address")
        )

    def _delivery_update_is_uncertain(self, user_message: str, delivery_update: dict[str, Any]) -> bool:
        if not self._delivery_update_has_meaningful_details(delivery_update):
            return False
        normalized = user_message.lower()
        return any(marker in normalized for marker in DELIVERY_UNCERTAINTY_MARKERS)

    def _needs_delivery_repair_prompt(self, state: ConversationState, interpreted: InterpretedTurn) -> bool:
        if interpreted.intent != "unknown":
            return False
        if not interpreted.normalized_message.strip():
            return False
        if state.delivery_confirmation_pending:
            return False
        return True

    def _delivery_repair_prompt(self, language: str, state: ConversationState) -> str:
        if not state.delivery_method:
            if language == "ru":
                return "Извините, не совсем поняла. Подскажите, пожалуйста, доставка будет Новой почтой или Укрпочтой?"
            return "Перепрошую, не зовсім зрозуміла. Підкажіть, будь ласка, доставка буде Нова пошта чи Укрпошта?"
        missing_prompt = self._missing_delivery_details_prompt(language, state.delivery_method, state)
        if language == "ru":
            return f"Извините, не совсем поняла. {missing_prompt}"
        return f"Перепрошую, не зовсім зрозуміла. {missing_prompt}"

    def _needs_unknown_branch_fallback(self, user_message: str, state: ConversationState) -> bool:
        if state.delivery_method != "nova_poshta" or state.delivery_branch or state.delivery_point_type == "pickup_machine":
            return False
        normalized = user_message.lower()
        mentions_unknown_branch = any(marker in normalized for marker in UNKNOWN_BRANCH_MARKERS) or (
            ("не знаю" in normalized or "не пам'ятаю" in normalized or "не помню" in normalized or "уточню" in normalized)
            and ("відділення" in normalized or "отделени" in normalized or "номер" in normalized)
        )
        if mentions_unknown_branch:
            return True
        if (state.delivery_address or state.delivery_city) and any(marker in normalized for marker in PARTIAL_ADDRESS_MARKERS):
            return True
        return False

    def _unknown_branch_fallback_reply(self, language: str, state: ConversationState) -> str:
        known_parts: list[str] = []
        if state.delivery_city:
            known_parts.append(self._localize_delivery_text(language, state.delivery_city))
        if state.delivery_address:
            known_parts.append(self._localize_delivery_text(language, state.delivery_address))
        if language == "ru":
            intro = f"Поняла, пока вижу {', '.join(known_parts)}. " if known_parts else ""
            return (
                f"{intro}Если точный номер отделения сейчас не помните, можем оформить на постомат "
                "или вы сможете уточнить номер чуть позже. Что вам удобнее?"
            )
        intro = f"Зрозуміла, поки бачу {', '.join(known_parts)}. " if known_parts else ""
        return (
            f"{intro}Якщо точний номер відділення зараз не пам'ятаєте, можемо оформити на поштомат "
            "або ви зможете уточнити номер трохи пізніше. Що вам зручніше?"
        )

    def _format_price_amount(self, raw_price: float | int | None) -> str | None:
        if raw_price is None:
            return None
        if isinstance(raw_price, float) and raw_price.is_integer():
            return str(int(raw_price))
        if isinstance(raw_price, (int, float)):
            return str(raw_price)
        return None

    def _upsell_price_delta_value(self, base_price: float | int | None, improved_price: float | int | None) -> float | int | None:
        if base_price is None or improved_price is None:
            return None
        delta = improved_price - base_price
        if delta <= 0:
            return None
        if isinstance(delta, float) and delta.is_integer():
            return int(delta)
        return delta

    def _upsell_price_delta_phrase(
        self,
        language: str,
        base_price: float | int | None,
        improved_price: float | int | None,
    ) -> str:
        delta = self._upsell_price_delta_value(base_price, improved_price)
        formatted_delta = self._format_price_amount(delta) if delta is not None else None
        if formatted_delta:
            if language == "ru":
                return f"стоит всего на {formatted_delta} гривен дороже"
            return f"коштує всього на {formatted_delta} гривень дорожче"
        return "идёт с небольшой доплатой" if language == "ru" else "йде з невеликою доплатою"

    def _upsell_price_answer_only(self, request: ConversationReplyRequest) -> str:
        language = request.state.language.lower()
        improved_name = request.product.improved_model_name or self._text(language, "оновлена версія", "обновлённая версия")
        total_price = self._format_price_amount(request.product.improved_model_price_uah)
        delta = self._format_price_amount(
            self._upsell_price_delta_value(request.product.price_uah, request.product.improved_model_price_uah)
        )
        if delta and total_price:
            if language == "ru":
                return f"Доплата за {improved_name} составляет {delta} гривен, то есть общая сумма будет {total_price} гривен."
            return f"Доплата за {improved_name} становить {delta} гривень, тобто загальна сума буде {total_price} гривень."
        if total_price:
            if language == "ru":
                return f"{improved_name} стоит {total_price} гривен."
            return f"{improved_name} коштує {total_price} гривень."
        if language == "ru":
            return f"По {improved_name} идёт небольшая доплата."
        return f"По {improved_name} йде невелика доплата."

    def _delivery_uncertain_retry_prompt(self, language: str, state: ConversationState) -> str:
        if state.delivery_address and not state.delivery_branch:
            if language == "ru":
                return "подскажите, пожалуйста, полный адрес отдельно"
            return "підкажіть, будь ласка, повну адресу окремо"
        if state.delivery_point_type == "pickup_machine":
            if state.delivery_branch and self._is_partial_pickup_machine_number_candidate(state.delivery_branch):
                missing_digits = 5 - len(state.delivery_branch)
                missing_digits = missing_digits if missing_digits > 0 else 0
                ru_missing = (
                    "последнюю цифру"
                    if missing_digits == 1
                    else f"последние {missing_digits} цифры"
                    if missing_digits
                    else "цифры"
                )
                uk_missing = (
                    "останню цифру"
                    if missing_digits == 1
                    else f"останні {missing_digits} цифри"
                    if missing_digits
                    else "цифри"
                )
                if language == "ru":
                    return f"подскажите, пожалуйста, {ru_missing} номера постамата отдельно"
                return f"підкажіть, будь ласка, {uk_missing} номера поштомата окремо"
            if state.delivery_city:
                if language == "ru":
                    return "подскажите, пожалуйста, номер постамата отдельно"
                return "підкажіть, будь ласка, номер поштомата окремо"
            if language == "ru":
                return "подскажите, пожалуйста, город и номер постамата отдельно"
            return "підкажіть, будь ласка, місто та номер поштомата окремо"
        if state.delivery_city:
            if language == "ru":
                return "подскажите, пожалуйста, номер отделения отдельно"
            return "підкажіть, будь ласка, номер відділення окремо"
        if language == "ru":
            return "подскажите, пожалуйста, город и номер отделения отдельно"
        return "підкажіть, будь ласка, місто та номер відділення окремо"

    def _delivery_capture_summary(self, language: str, state: ConversationState) -> str:
        parts: list[str] = []
        if state.delivery_city:
            parts.append(self._localize_delivery_text(language, state.delivery_city))
        if state.delivery_branch:
            label = self._delivery_point_label(language, state.delivery_point_type)
            parts.append(f"{label} {state.delivery_branch}")
        if state.delivery_address:
            parts.append(self._localize_delivery_text(language, state.delivery_address))

        if not parts:
            return ""

        if language == "ru":
            return " (" + ", ".join(parts) + ")"
        return " (" + ", ".join(parts) + ")"

    def _message_mentions_city_value(self, normalized_message: str, city: str) -> bool:
        message = str(normalized_message or "").strip().lower()
        city_value = str(city or "").strip().lower()
        if not message or not city_value:
            return False
        if re.search(rf"(?<!\\w){re.escape(city_value)}(?!\\w)", message, flags=re.IGNORECASE):
            return True
        compact_city = re.sub(r"[\\s-]+", "", city_value)
        compact_message = re.sub(r"[\\s-]+", "", message)
        return bool(compact_city) and compact_city in compact_message

    def _user_history_mentions_city(
        self,
        *,
        transcript: list[str],
        current_user_message: str,
        city: str,
    ) -> bool:
        city_value = str(city or "").strip().lower()
        if not city_value:
            return False
        current_marker = f"user: {current_user_message}"
        for line in transcript:
            if not isinstance(line, str):
                continue
            if not line.startswith("user:"):
                continue
            if line == current_marker:
                continue
            if self._message_mentions_city_value(line[len("user:") :].strip().lower(), city_value):
                return True
        return False

    def _review_state_without_unconfirmed_city(
        self,
        *,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> ConversationState:
        if not state.delivery_city:
            return state
        if state.delivery_point_type == "pickup_machine" and state.delivery_branch and not state.delivery_details_uncertain:
            return state
        normalized_message = str(interpreted.normalized_message or "").strip().lower()
        if self._message_mentions_city_value(normalized_message, state.delivery_city):
            return state
        if self._user_history_mentions_city(
            transcript=list(state.transcript or []),
            current_user_message=request.user_message,
            city=state.delivery_city,
        ):
            return state
        sanitized = state.model_copy(deep=True)
        sanitized.delivery_city = None
        return sanitized

    def _localize_delivery_text(self, language: str, value: str) -> str:
        if language != "ru":
            return value
        lowered = value.lower()
        city_map = {
            "київ": "Киев",
            "львів": "Львов",
            "одеса": "Одесса",
            "харків": "Харьков",
            "ужгород": "Ужгород",
            "кривий ріг": "Кривой Рог",
        }
        if lowered in city_map:
            return city_map[lowered]
        localized = value
        replacements = (
            ("вулиця", "улица"),
            ("площа", "площадь"),
            ("провулок", "переулок"),
            ("бульвар", "бульвар"),
            ("проспект", "проспект"),
            ("біля", "возле"),
            ("ринку", "рынка"),
        )
        for source, target in replacements:
            localized = re.sub(rf"\b{source}\b", target, localized, flags=re.IGNORECASE)
        localized = re.sub(r"\bвул\.\s*", "ул. ", localized, flags=re.IGNORECASE)
        localized = re.sub(r"([А-Яа-яA-Za-z]+)ській\b", r"\1ской", localized)
        localized = re.sub(r"([А-Яа-яA-Za-z]+)ські\b", r"\1ские", localized)
        localized = re.sub(r"([А-Яа-яA-Za-z]+)ська\b", r"\1ская", localized)
        localized = re.sub(r"([А-Яа-яA-Za-z]+)ський\b", r"\1ский", localized)
        localized = re.sub(r"([А-Яа-яA-Za-z]+)ька\b", r"\1ькая", localized)
        return localized

    def _sanitize_rendered_reply(self, language: str, reply: str) -> str:
        if language != "ru":
            return reply
        sanitized = reply
        literal_replacements = (
            ("Фен для волосся", "Фен для волос"),
            ("фен для волосся", "фен для волос"),
            ("для волосся", "для волос"),
            ("волосся", "волос"),
            ("актуальне", "актуально"),
            ("післяплата", "оплата при получении"),
            ("оплату при отриманні", "оплату при получении"),
            ("відділення", "отделение"),
            ("поштомат", "постамат"),
            ("Нова пошта", "Новая почта"),
            ("Новою поштою", "Новой почтой"),
            ("Укрпошта", "Укрпочта"),
            ("Укрпоштою", "Укрпочтой"),
            ("місто", "город"),
            ("Місто", "Город"),
            ("будь ласка", "пожалуйста"),
            ("Будь ласка", "Пожалуйста"),
            ("Доброго дня", "Добрый день"),
            ("доброго дня", "добрый день"),
            ("замовлення", "заказ"),
            ("Замовлення", "Заказ"),
            ("доставка буде", "доставка будет"),
            ("будетт", "будет"),
            ("очікуйте на накладну", "ожидайте накладную"),
            ("гарного дня", "хорошего дня"),
        )
        for source, target in literal_replacements:
            sanitized = sanitized.replace(source, target)
        sanitized = self._localize_delivery_text("ru", sanitized)
        sanitized = re.sub(r"\s{2,}", " ", sanitized).strip()
        return sanitized

    def _is_sufficient_ukrposhta_address_state(self, state: ConversationState) -> bool:
        if not state.delivery_address:
            return False
        text = str(state.delivery_address or "")
        parts = self._extract_ukrposhta_address_parts(text)
        if not parts:
            return False
        required_oblast = bool(re.search(r"(область|обл\.?)", text.lower()))
        required_apartment = bool(re.search(r"(квартира|кв\.|кв)\b", text.lower()))
        if required_oblast and not parts.get("oblast"):
            return False
        if required_apartment and not parts.get("apartment"):
            return False
        if not (parts.get("street") and parts.get("house")):
            return False
        return bool(parts.get("settlement") or state.delivery_city)

    def _has_sufficient_delivery_details(self, state: ConversationState) -> bool:
        if state.delivery_method == "ukrposhta":
            return bool(
                self._is_sufficient_ukrposhta_address_state(state)
                or (state.delivery_city and state.delivery_branch)
            )
        if state.delivery_method == "nova_poshta":
            return bool(state.delivery_city and state.delivery_branch)
        return bool(state.delivery_city and (state.delivery_branch or state.delivery_address))

    def _missing_delivery_details_prompt(self, language: str, method: str, state: ConversationState) -> str:
        needs_city = not state.delivery_city
        needs_branch = not state.delivery_branch and not state.delivery_address
        needs_address = (
            method == "ukrposhta"
            and (
                not state.delivery_address
                or not self._is_sufficient_ukrposhta_address_state(state)
            )
            and not (state.delivery_city and state.delivery_branch)
        )

        if method == "ukrposhta":
            if state.delivery_address and not self._is_sufficient_ukrposhta_address_state(state):
                return self._missing_ukrposhta_address_parts_prompt(language, state.delivery_address, city=state.delivery_city)
            if needs_address and not needs_city and not needs_branch:
                if language == "ru":
                    return "Подскажите, пожалуйста, полный адрес."
                return "Підкажіть, будь ласка, повну адресу."
            if needs_city and not needs_branch:
                if language == "ru":
                    return "Подскажите, пожалуйста, город."
                return "Підкажіть, будь ласка, місто."
            if not needs_city and needs_branch:
                if language == "ru":
                    return "Подскажите, пожалуйста, отделение."
                return "Підкажіть, будь ласка, відділення."
            if language == "ru":
                return "Подскажите, пожалуйста, полный адрес или город и отделение."
            return "Підкажіть, будь ласка, повну адресу або місто й відділення."

        if needs_city and not needs_branch:
            if language == "ru":
                return "Подскажите, пожалуйста, город."
            return "Підкажіть, будь ласка, місто."
        if state.delivery_point_type == "pickup_machine" and needs_city and needs_branch:
            if language == "ru":
                return "Подскажите, пожалуйста, город и номер постамата."
            return "Підкажіть, будь ласка, місто й номер поштомата."
        if not needs_city and needs_branch:
            if state.delivery_point_type == "pickup_machine":
                if language == "ru":
                    return "Подскажите, пожалуйста, номер постамата."
                return "Підкажіть, будь ласка, номер поштомата."
            if language == "ru":
                return "Подскажите, пожалуйста, номер отделения или постамата."
            return "Підкажіть, будь ласка, номер відділення або поштомата."
        if language == "ru":
            return "Подскажите, пожалуйста, город и номер отделения или постамата."
        return "Підкажіть, будь ласка, місто й відділення або номер поштомата."

    def _extract_ukrposhta_address_parts(self, value: str) -> dict[str, str | None]:
        raw = str(value or "").strip()
        cleaned = re.sub(r"\s{2,}", " ", re.sub(r"[;]+", ",", raw)).strip()
        lowered = cleaned.lower()
        parts: dict[str, str | None] = {"oblast": None, "settlement": None, "street": None, "house": None, "apartment": None}

        match = re.search(r"([а-яіїєґ'’\-\s]+?)\s*(область|обл\.?)", lowered)
        if match:
            oblast = match.group(1).strip(" ,.-")
            if oblast:
                parts["oblast"] = self._titlecase_phrase(oblast)

        settlement_match = re.search(
            r"(місто|м\.|город|г\.|село|с\.|селище|смт|пгт)\s+([а-яіїєґ'’\-\s]+)",
            lowered,
        )
        if settlement_match:
            settlement = settlement_match.group(2).split(",")[0].strip(" ,.-")
            if settlement:
                prefix = settlement_match.group(1).strip(" .")
                prefix = "смт" if prefix in {"смт", "пгт"} else ("село" if prefix in {"село", "с"} else ("селище" if prefix == "селище" else ("місто" if prefix in {"місто", "м"} else "місто")))
                if prefix in {"смт", "село", "селище", "місто"}:
                    parts["settlement"] = f"{prefix} {self._titlecase_phrase(settlement)}"
        else:
            head = cleaned.split(",")[0].strip()
            head_lower = head.lower()
            if head and not any(token in head_lower for token in ("вулиц", "улиц", "просп", "пров", "бул", "буд", "дом", "кварт", "кв")):
                tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", head).strip()
                if tokens and not any(char.isdigit() for char in tokens):
                    parts["settlement"] = self._titlecase_phrase(tokens)

        street_match = re.search(
            r"(вулиця|вул\.?|улица|ул\.?)\s+([а-яіїєґ'’\-\s]+?)(?:,|\s+(?:будинок|буд\.|дом|д\.|квартира|кв\.|кв)\b|\s+\d)",
            lowered,
        )
        if street_match:
            street = street_match.group(2).strip(" ,.-")
            if street:
                parts["street"] = f"вулиця {self._titlecase_phrase(street)}"

        house_match = re.search(r"(будинок|буд\.|дом|д\.)\s*([0-9]{1,4}[а-яa-z]?)", lowered)
        if not house_match and parts["street"]:
            house_match = re.search(r"(?:вулиця|вул\.?|улица|ул\.?)\s+[а-яіїєґ'’\-\s]+?\s+([0-9]{1,4}[а-яa-z]?)\b", lowered)
        if house_match:
            house = house_match.group(2).strip()
            parts["house"] = house if house else None

        apartment_match = re.search(r"(квартира|кв\.|кв)\s*([0-9]{1,4})", lowered)
        if apartment_match:
            apt = apartment_match.group(2).strip()
            parts["apartment"] = apt if apt else None

        return parts

    def _is_complete_ukrposhta_address(self, value: str) -> bool:
        text = str(value or "")
        parts = self._extract_ukrposhta_address_parts(text)
        if not parts:
            return False
        required_oblast = bool(re.search(r"(область|обл\.?)", text.lower()))
        required_apartment = bool(re.search(r"(квартира|кв\.|кв)\b", text.lower()))
        if required_oblast and not parts.get("oblast"):
            return False
        if required_apartment and not parts.get("apartment"):
            return False
        return bool(parts.get("settlement") and parts.get("street") and parts.get("house"))

    def _missing_ukrposhta_address_parts_prompt(self, language: str, address: str, *, city: str | None = None) -> str:
        address_text = str(address or "")
        parts = self._extract_ukrposhta_address_parts(address_text)
        missing: list[str] = []
        required_keys: list[str] = ["settlement", "street", "house"]
        if city:
            required_keys = [key for key in required_keys if key != "settlement"]
        lowered = address_text.lower()
        if re.search(r"(область|обл\.?)", lowered):
            required_keys.insert(0, "oblast")
        if re.search(r"(квартира|кв\.|кв)\b", lowered):
            required_keys.append("apartment")
        for key in required_keys:
            if not parts.get(key):
                missing.append(key)
        if not missing:
            if language == "ru":
                return "Подскажите, пожалуйста, полный адрес."
            return "Підкажіть, будь ласка, повну адресу."
        key = missing[0]
        if key == "oblast":
            if language == "ru":
                return "Подскажите, пожалуйста, область."
            return "Підкажіть, будь ласка, область."
        if key == "settlement":
            if language == "ru":
                return "Подскажите, пожалуйста, населённый пункт."
            return "Підкажіть, будь ласка, населений пункт."
        if key == "street":
            if language == "ru":
                return "Подскажите, пожалуйста, улицу."
            return "Підкажіть, будь ласка, вулицю."
        if key == "house":
            if language == "ru":
                return "Подскажите, пожалуйста, номер дома."
            return "Підкажіть, будь ласка, номер будинку."
        if language == "ru":
            return "Подскажите, пожалуйста, номер квартиры."
        return "Підкажіть, будь ласка, номер квартири."

    def _delivery_point_label(self, language: str, point_type: str | None) -> str:
        if point_type == "pickup_machine":
            return "поштомат" if language != "ru" else "постомат"
        return "відділення" if language != "ru" else "отделение"

    def _normalize_city_name(self, value: str) -> str | None:
        normalized = value.strip(" ,.-")
        normalized = re.sub(r"^(?:у|в|до|на)\s+", "", normalized, flags=re.IGNORECASE)
        normalized = re.sub(
            rf"\b(?:{DELIVERY_BRANCH_PATTERN}|{PICKUP_MACHINE_PATTERN})\b.*$",
            "",
            normalized,
            flags=re.IGNORECASE,
        ).strip(" ,.-")
        normalized = re.sub(r"\s{2,}", " ", normalized).strip()
        lowered = normalized.lower()
        if re.search(r"\b(?:поштом|постом|почтом)\w*\b", lowered, flags=re.IGNORECASE):
            return None
        if re.search(r"\b(?:пошта|почта|укрпошта|укрпочта|відділення|отделение|номер)\b", lowered, flags=re.IGNORECASE):
            return None
        if not normalized or len(normalized) == 1:
            return None
        explicit_settlement_match = re.fullmatch(
            r"(?P<prefix>місто|город|село|селище|смт|пгт)\s+(?P<name>[a-zа-яіїєґё'’-]+(?:[\s-]+[a-zа-яіїєґё'’-]+){0,2})",
            normalized,
            flags=re.IGNORECASE,
        )
        if explicit_settlement_match:
            prefix = str(explicit_settlement_match.group("prefix") or "").strip().lower()
            name = str(explicit_settlement_match.group("name") or "").strip(" ,.-")
            if not name:
                return None
            normalized_name = " ".join(part[:1].upper() + part[1:] for part in name.split() if part)
            if prefix in {"місто", "город"}:
                alias = CITY_NAME_ALIASES.get(normalized_name.lower())
                return alias or normalized_name
            if prefix == "пгт":
                prefix = "смт"
            return f"{prefix} {normalized_name}"
        alias = CITY_NAME_ALIASES.get(normalized.lower())
        if alias:
            return alias
        canonical_city_map: dict[str, str] = {}
        for token in COMMON_CITY_TOKENS:
            lowered = token.lower()
            canonical_city_map[lowered] = CITY_NAME_ALIASES.get(lowered) or " ".join(
                part[:1].upper() + part[1:] for part in token.split() if part
            )
        for alias_key, alias_value in CITY_NAME_ALIASES.items():
            canonical_city_map[alias_key.lower()] = alias_value

        lowered = normalized.lower()
        if lowered in canonical_city_map:
            return canonical_city_map[lowered]

        compact = re.sub(r"[\s-]+", "", lowered)
        compact_city_map = {
            re.sub(r"[\s-]+", "", key): value for key, value in canonical_city_map.items()
        }
        if compact in compact_city_map:
            return compact_city_map[compact]
        close_matches = difflib.get_close_matches(compact, list(compact_city_map.keys()), n=1, cutoff=0.84)
        if close_matches:
            return compact_city_map[close_matches[0]]

        # Avoid locking obviously noisy single-word fragments as a fake city.
        if self._looks_like_garbage_delivery_entity(normalized):
            return None
        if " " not in normalized and len(normalized) <= 10:
            return None
        return " ".join(part[:1].upper() + part[1:] for part in normalized.split() if part)

    def _normalize_delivery_method_state_value(self, value: str) -> str | None:
        normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in {"nova_poshta", "nova", "нова_пошта"}:
            return "nova_poshta"
        if normalized in {"ukrposhta", "укрпошта", "укрпочта"}:
            return "ukrposhta"
        return None

    def _normalize_address_text(self, value: str, city: str | None) -> str:
        normalized = value.strip(" ,.")
        normalized = re.sub(r"^(?:місто|город)\s+", "", normalized, flags=re.IGNORECASE)
        if city:
            normalized = re.sub(
                rf"^(?:{re.escape(city)})(?:\s*,\s*|\s+)",
                "",
                normalized,
                flags=re.IGNORECASE,
            )
            normalized = re.sub(
                rf"^(?:місто|город)\s+{re.escape(city)}(?:\s*,\s*|\s+)",
                "",
                normalized,
                flags=re.IGNORECASE,
            )
        return normalized.strip(" ,.")

    def _asks_about_delivery(self, user_message: str) -> bool:
        return any(keyword in user_message for keyword in DELIVERY_QUESTION_KEYWORDS)

    def _wants_more_details(self, user_message: str) -> bool:
        if self._detect_objection(user_message) == "need_details":
            return True
        if any(keyword in user_message for keyword in ("послухаю", "послушаю")):
            return True
        if self._explicitly_declines_upsell(user_message):
            return False
        if self._order_reanchor_mode(user_message) in {"presence_check", "availability_ack"}:
            return False
        return any(keyword in user_message for keyword in DETAIL_INTEREST_KEYWORDS)

    def _asks_product_question(self, user_message: str) -> bool:
        if self._asks_about_delivery(user_message) and not any(
            keyword in user_message for keyword in PRODUCT_REFERENCE_KEYWORDS
        ):
            return False
        if any(keyword in user_message for keyword in PRODUCT_QUESTION_KEYWORDS):
            return True
        if "не відповіли" in user_message or "не ответили" in user_message:
            return any(keyword in user_message for keyword in PRODUCT_REFERENCE_KEYWORDS)
        mentions_product = any(keyword in user_message for keyword in PRODUCT_REFERENCE_KEYWORDS)
        mentions_quality = any(keyword in user_message for keyword in PRODUCT_QUALITY_KEYWORDS)
        looks_like_question = "?" in user_message or user_message.startswith(("а ", "а він", "а он", "підкажіть", "скажіть"))
        if mentions_product and mentions_quality and looks_like_question:
            return True
        return False

    def _asks_price_question(self, user_message: str) -> bool:
        return any(
            keyword in user_message
            for keyword in (
                "скільки кошту",
                "скільки буде кошту",
                "скільки до сплати",
                "скільки платити",
                "до сплати",
                "яка ціна",
                "скажіть ціну",
                "скажіть спочатку ціну",
                "скажите цену",
                "назвіть ціну",
                "назовите цену",
                "не сказали ціну",
                "не сказали цену",
                "яка вартість",
                "яка сума",
                "какая цена",
                "сколько стоит",
                "сколько к оплате",
                "сколько платить",
                "вартість",
                "стоимость",
            )
        )

    def _asks_payment_question(self, user_message: str) -> bool:
        return any(
            keyword in user_message
            for keyword in (
                "післяплата",
                "послеплата",
                "накладений платіж",
                "наложенный платеж",
                "оплата при отриманні",
                "оплата при получении",
                "як оплатити",
                "как оплатить",
                "яка оплата",
                "какая оплата",
                "які варіанти оплати",
                "какие варианты оплаты",
            )
        )

    def _asks_service_wrap_up(self, user_message: str) -> bool:
        return any(
            keyword in user_message
            for keyword in (
                "щось ще потрібно",
                "щось ще треба",
                "ще щось потрібно",
                "ще щось треба",
                "більше нічого не потрібно",
                "что-то еще нужно",
                "что то еще нужно",
                "еще что-то нужно",
                "еще что то нужно",
                "что-нибудь еще нужно",
                "что нибудь еще нужно",
                "больше ничего не нужно",
            )
        )

    def _asks_order_clarification(self, user_message: str) -> bool:
        if any(keyword in user_message for keyword in ORDER_CLARIFICATION_KEYWORDS):
            return True
        return (
            ("замовлен" in user_message or "заказ" in user_message or "товар" in user_message)
            and ("яке" in user_message or "какое" in user_message or "який" in user_message or "какой" in user_message)
        )

    def _upsell_wrap_up_answer_only(self, language: str) -> str:
        if language == "ru":
            return "Нет, больше ничего не нужно."
        return "Ні, більше нічого не потрібно."

    def _is_positive(self, message: str) -> bool:
        normalized = re.sub(r"\s{2,}", " ", message.lower()).strip()
        return any(
            re.search(rf"(?<!\w){re.escape(token)}(?!\w)", normalized)
            for token in ("так", "да", "добре", "хорошо", "зручно", "удобно", "підтверджую", "подтверждаю", "угу", "ага", "ага добре")
        ) or self._contains_fuzzy_order_confirmation_marker(normalized)

    def _is_negative(self, message: str) -> bool:
        normalized = re.sub(r"\s{2,}", " ", message.lower()).strip()
        return any(
            re.search(rf"(?<!\w){re.escape(token)}(?!\w)", normalized)
            for token in NEGATIVE_KEYWORDS
            if " " not in token
        ) or any(token in normalized for token in NEGATIVE_KEYWORDS if " " in token)

    def _is_greeting(self, message: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґІЇЄҐ-]+", " ", message.lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned or "?" in message:
            return False
        if cleaned in GREETING_KEYWORDS:
            return True
        return any(
            cleaned.startswith(f"{token} ")
            for token in GREETING_KEYWORDS
            if token not in {"слухаю", "алло"}
        )

    def _looks_like_ambiguous_order_confirmation(self, interpreted: InterpretedTurn) -> bool:
        if interpreted.confirmation_outcome != "unclear":
            return False
        if (
            interpreted.wants_details
            or interpreted.asks_order_clarification
            or interpreted.asks_delivery
            or interpreted.asks_price
            or interpreted.asks_payment
            or interpreted.asks_product_question
            or interpreted.cancel_intent
        ):
            return False
        normalized = interpreted.normalized_message
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return True
        if any(token in cleaned for token in ("слухаю", "слушаю", "слухав", "слушал", "алло")):
            return True
        tokens = cleaned.split()
        return len(tokens) <= 4

    def _looks_like_listening_ack_only(self, normalized_message: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        tokens = cleaned.split()
        if tokens and tokens[0] in WEAK_YES_MARKERS:
            return False
        if self._looks_like_doubtful_asr_greeting(cleaned):
            return False
        if any(marker in cleaned for marker in EXPLICIT_ORDER_CONFIRMATION_MARKERS):
            return False
        if self._contains_fuzzy_order_confirmation_marker(cleaned):
            return False
        listening_markers = (
            "я вас слухаю",
            "я вас слушаю",
            "слухаю",
            "слушаю",
            "алло",
            "аллоу",
            "здравствуйте я вас слушаю",
            "добрий день я вас слухаю",
        )
        return any(marker in cleaned for marker in listening_markers)

    def _looks_like_doubtful_asr_greeting(self, normalized_message: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        suspicious_patterns = (
            r"\bкак я вас\b",
            r"\bяк я вас\b",
            r"\bкратце\b",
            r"\bслухав\b",
            r"\bслушал\b",
            r"\bвасуха\b",
            r"\bвасух\b",
        )
        if any(re.search(pattern, cleaned) for pattern in suspicious_patterns):
            return True
        return normalized_message.strip().endswith("?") and any(token in cleaned for token in ("слухаю", "слушаю"))

    def _has_explicit_order_confirmation(self, interpreted: InterpretedTurn) -> bool:
        return interpreted.confirmation_outcome == "explicit_yes"

    def _contains_fuzzy_order_confirmation_marker(self, normalized_message: str) -> bool:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return False
        if any(marker in cleaned for marker in PHONE_DISTORTED_ORDER_CONFIRMATION_MARKERS):
            return True
        for token in cleaned.split():
            if len(token) < 5:
                continue
            for target in FUZZY_ORDER_CONFIRMATION_TARGETS:
                if difflib.SequenceMatcher(None, token, target).ratio() >= 0.62:
                    return True
        return False

    def _has_explicit_delivery_confirmation(self, interpreted: InterpretedTurn) -> bool:
        normalized = interpreted.normalized_message.replace("-", " ")
        cleaned = re.sub(r"[^\w\s'’іїєґ]+", " ", normalized)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return interpreted.confirmation_outcome == "explicit_yes" and any(
            marker in cleaned for marker in EXPLICIT_DELIVERY_CONFIRMATION_MARKERS
        )

    def _pending_delivery_method_confirmation(self, state: ConversationState) -> str | None:
        last_assistant = None
        for entry in reversed(state.transcript):
            if entry.startswith("assistant:"):
                last_assistant = entry.split("assistant:", maxsplit=1)[1].strip().lower()
                break
        if not last_assistant:
            return None
        if "правильно почула" in last_assistant or "правильно услышала" in last_assistant:
            if "нова пошта" in last_assistant or "новая почта" in last_assistant:
                return "nova_poshta"
            if "укрпошта" in last_assistant or "укрпочта" in last_assistant:
                return "ukrposhta"
        return None

    def _pending_delivery_city_confirmation(self, state: ConversationState) -> str | None:
        last_assistant = None
        for entry in reversed(state.transcript):
            if entry.startswith("assistant:"):
                last_assistant = entry.split("assistant:", maxsplit=1)[1].strip()
                break
        if not last_assistant:
            return None
        lowered = last_assistant.lower()
        if "правильно почула" not in lowered and "правильно услышала" not in lowered:
            return None
        if any(token in lowered for token in ("нова пошта", "новая почта", "укрпошта", "укрпочта", "поштомат", "постомат")):
            return None
        match = re.search(r":\s*([^?]+)\??", last_assistant)
        if not match:
            return None
        candidate = str(match.group(1) or "").strip(" ?!.")
        if not candidate or self._looks_like_garbage_delivery_entity(candidate):
            return None
        return candidate

    def _pending_upsell_short_details_prompt(self, state: ConversationState) -> bool:
        last_assistant = None
        for entry in reversed(state.transcript):
            if entry.startswith("assistant:"):
                last_assistant = entry.split("assistant:", maxsplit=1)[1].strip().lower()
                break
        if not last_assistant:
            return False
        if any(token in last_assistant for token in ("показати коротко", "цікаво коротко", "цікавить коротко")):
            return True
        if any(token in last_assistant for token in ("показать коротко", "интересно коротко")):
            return True
        return False

    def _last_user_message(self, state: ConversationState) -> str | None:
        for entry in reversed(state.transcript):
            if entry.startswith("user:"):
                return entry.split("user:", maxsplit=1)[1].strip()
        return None

    def _is_stale_delivery_turn(
        self,
        previous_state: ConversationState,
        current_state: ConversationState,
        interpreted: InterpretedTurn,
    ) -> bool:
        if not (current_state.order_confirmed and not current_state.delivery_confirmed):
            return False
        if not interpreted.delivery_info.has_any_details():
            return False

        normalized = interpreted.normalized_message
        correction_markers = (
            "ні",
            "нет",
            "не так",
            "не туда",
            "не туди",
            "інше",
            "другой",
            "інший",
            "замість",
            "виправ",
            "помилка",
            "ошибка",
        )
        if any(marker in normalized for marker in correction_markers) or (" не " in normalized and " а " in normalized):
            return False

        if (
            current_state.delivery_confirmation_pending
            and current_state.delivery_point_type == "pickup_machine"
            and isinstance(current_state.delivery_branch, str)
            and re.fullmatch(r"\d{5}", current_state.delivery_branch.strip() or "")
            and isinstance(interpreted.delivery_info.branch, str)
            and re.fullmatch(r"\d{2,5}", interpreted.delivery_info.branch.strip() or "")
            and interpreted.confirmation_outcome in {None, "unclear"}
            and len(normalized.split()) <= 4
            and not self._message_mentions_pickup_machine_fuzzy(normalized)
        ):
            return True

        if (
            current_state.delivery_confirmation_pending
            and current_state.delivery_method == "ukrposhta"
            and bool(current_state.delivery_address)
            and interpreted.confirmation_outcome in {None, "unclear"}
            and len(normalized.split()) <= 6
            and not any(token in normalized for token in ("укрпошт", "nova", "нова", "поштомат", "постомат", "відділен", "отделен"))
        ):
            return True

        previous_user_message = self._last_user_message(previous_state)
        if not previous_user_message:
            return False

        language = current_state.language.lower() if current_state.language.lower() in {"uk", "ru"} else "uk"
        previous_normalized = normalize_transcript_text(previous_user_message, language).lower()
        previous_info = self._extract_delivery_info(previous_state, previous_user_message, previous_normalized)

        if not previous_info.has_any_details():
            return False

        current_branch = interpreted.delivery_info.branch or ""
        previous_branch = previous_info.branch or ""
        if current_branch and previous_branch and previous_branch.startswith(current_branch) and len(current_branch) < len(previous_branch):
            return True

        def _count_details(info: DeliveryInfo) -> int:
            return sum(1 for value in (info.method, info.city, info.branch, info.address) if value)

        current_count = _count_details(interpreted.delivery_info)
        previous_count = _count_details(previous_info)
        if previous_count >= 2 and current_count <= 1 and len(normalized.split()) <= 4:
            return True

        if (
            current_state.delivery_method
            and current_state.delivery_city
            and current_state.delivery_branch
            and current_count <= 1
            and len(normalized.split()) <= 4
        ):
            return True

        return False

    def _pending_pickup_machine_number_confirmation(self, state: ConversationState) -> str | None:
        last_assistant = None
        for entry in reversed(state.transcript):
            if entry.startswith("assistant:"):
                last_assistant = entry.split("assistant:", maxsplit=1)[1].strip().lower()
                break
        if not last_assistant:
            return None
        if "правильно почула" not in last_assistant and "правильно услышала" not in last_assistant:
            return None
        if "поштомат" not in last_assistant and "постомат" not in last_assistant:
            return None
        if "все" in last_assistant and any(marker in last_assistant for marker in ("вірно", "верно", "правильно")):
            return None
        match = re.search(r"\b(\d{2,5})\b", last_assistant)
        if not match:
            return None
        return match.group(1)

    def _pending_pickup_machine_number_full_prompt(self, state: ConversationState) -> str | None:
        last_assistant = None
        for entry in reversed(state.transcript):
            if entry.startswith("assistant:"):
                last_assistant = entry.split("assistant:", maxsplit=1)[1].strip().lower()
                break
        if not last_assistant:
            return None
        if "повністю" not in last_assistant and "полностью" not in last_assistant:
            return None
        if "назвіть" not in last_assistant and "назовите" not in last_assistant:
            return None
        match = re.search(r"(?:почула|услышала)\s+(\d{2,4})", last_assistant, flags=re.IGNORECASE)
        if match:
            return match.group(1)
        match = re.search(r"\b(\d{2,4})\b", last_assistant)
        if match:
            return match.group(1)
        return None

    def _is_partial_pickup_machine_number_candidate(self, candidate: str | None) -> bool:
        value = str(candidate or "").strip()
        if not value or not value.isdigit():
            return False
        return len(value) < 4

    def _classify_confirmation_outcome(self, state: ConversationState, normalized_message: str, positive: bool) -> str | None:
        cleaned = normalized_message.replace("-", " ")
        cleaned = re.sub(r"[^\w\s'’іїєґ]+", " ", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if not cleaned:
            return None
        if self._is_negative(cleaned):
            negative_tokens = cleaned.split()
            explicit_negative_phrase = any(
                marker in cleaned
                for marker in (
                    "не хочу",
                    "не потрібно",
                    "не нужно",
                    "не треба",
                    "залишаємо",
                    "оставляем",
                )
            )
            if explicit_negative_phrase or len(negative_tokens) <= 2:
                return "negative"
        tokens = cleaned.split()
        if any(marker in cleaned for marker in ("слухаю", "слушаю", "слухав", "слушал", "алло", "ау", "васух")):
            if not (
                tokens
                and tokens[0] in WEAK_YES_MARKERS
                and len(tokens) <= 6
                and "вас" in tokens
                and ("слухаю" in tokens or "слушаю" in tokens)
            ):
                return "unclear"
        if self._contains_fuzzy_order_confirmation_marker(cleaned):
            return "explicit_yes"
        if state.delivery_confirmation_pending and any(
            marker in cleaned for marker in EXPLICIT_DELIVERY_CONFIRMATION_MARKERS
        ):
            return "explicit_yes"
        if state.stage == DialogueStage.ORDER_CONFIRMATION and any(
            marker in cleaned for marker in EXPLICIT_ORDER_CONFIRMATION_MARKERS
        ):
            return "explicit_yes"
        if not positive:
            return "unclear" if state.stage in {DialogueStage.ORDER_CONFIRMATION, DialogueStage.DELIVERY} else None
        blocked_tokens = {"грустно", "погано", "плохо", "слышу", "чую", "чути", "ау", "васуха", "васух"}
        if any(token in {"зручно", "удобно"} for token in tokens):
            if not any(token in blocked_tokens for token in tokens):
                return "weak_yes"
        if all(token in WEAK_YES_MARKERS for token in tokens) and len(tokens) <= 3:
            return "weak_yes"
        if tokens and tokens[0] in WEAK_YES_MARKERS and not any(token in blocked_tokens for token in tokens[1:]) and len(tokens) <= 6:
            return "weak_yes"
        return "unclear"

    def _delivery_info_to_state_update(self, delivery_info: DeliveryInfo) -> dict[str, Any]:
        state_update: dict[str, Any] = {}
        if delivery_info.method:
            state_update["delivery_method"] = delivery_info.method
        if delivery_info.city:
            state_update["delivery_city"] = delivery_info.city
        if delivery_info.branch:
            state_update["delivery_branch"] = delivery_info.branch
        if delivery_info.point_type:
            state_update["delivery_point_type"] = delivery_info.point_type
        if delivery_info.address:
            state_update["delivery_address"] = delivery_info.address
        return state_update

    def _extract_delivery_info(
        self,
        state: ConversationState,
        user_message: str,
        normalized_message: str,
    ) -> DeliveryInfo:
        info = DeliveryInfo()
        cleaned = normalized_message.strip()
        if not cleaned:
            return info
        if self._asks_about_delivery(cleaned):
            info.is_question = True
            return info

        if (
            state.stage == DialogueStage.DELIVERY
            and state.order_confirmed
            and not state.delivery_confirmed
            and not any((state.delivery_method, state.delivery_city, state.delivery_branch, state.delivery_address))
        ):
            delivery_markers = (
                "достав",
                "нова",
                "новая",
                "укрпошт",
                "укрпочт",
                "відділен",
                "отделен",
                "поштомат",
                "постомат",
                "адрес",
                "вулиц",
                "улиц",
                "будин",
                "дом",
                "індекс",
                "индекс",
            )
            if (
                len(cleaned.split()) <= 12
                and (self._contains_fuzzy_order_confirmation_marker(cleaned) or any(
                    marker in cleaned for marker in EXPLICIT_ORDER_CONFIRMATION_MARKERS
                ))
                and not any(marker in cleaned for marker in delivery_markers)
            ):
                return info

        locked_ukrposhta_address = state.delivery_method == "ukrposhta" and bool(state.delivery_address)
        if locked_ukrposhta_address and not (
            self._message_mentions_nova_poshta(cleaned) or self._message_mentions_nova_poshta_weak(cleaned)
        ):
            if re.search(rf"\b(?:{PICKUP_MACHINE_PATTERN})\b", cleaned, flags=re.IGNORECASE):
                return info

        if re.search(rf"\b(?:{PICKUP_MACHINE_PATTERN})\b", cleaned, flags=re.IGNORECASE):
            info.method = "nova_poshta"
            info.point_type = "pickup_machine"
        elif self._message_mentions_nova_poshta(cleaned):
            info.method = "nova_poshta"
        elif self._message_mentions_ukrposhta(cleaned):
            info.method = "ukrposhta"
        elif (
            state.stage == DialogueStage.DELIVERY
            or state.delivery_confirmation_pending
            or (state.order_confirmed and not state.delivery_confirmed)
        ):
            if self._message_mentions_nova_poshta_weak(cleaned):
                info.method_candidate = "nova_poshta"
                info.uncertain = True
            elif self._message_mentions_ukrposhta_weak(cleaned):
                info.method_candidate = "ukrposhta"
                info.uncertain = True

        info.city = self._extract_delivery_city_candidate(cleaned, state)
        info.branch = self._extract_delivery_branch_candidate(cleaned, state, info)
        info.branch_preference = self._extract_delivery_branch_preference(cleaned)
        if (
            info.branch
            and info.branch.isdigit()
            and len(info.branch) == 5
            and not info.address
            and (info.method == "nova_poshta" or state.delivery_method == "nova_poshta")
            and info.point_type != "pickup_machine"
        ):
            info.method = info.method or "nova_poshta"
            info.point_type = "pickup_machine"
        if info.branch and not info.point_type:
            info.point_type = "branch"
        if not info.city and info.branch and info.point_type != "pickup_machine":
            info.city = self._extract_delivery_city_from_branch_context(cleaned)
        if not info.city:
            info.city_candidate = self._extract_fuzzy_delivery_city_candidate(cleaned)
        if not info.city and not info.city_candidate:
            unknown_settlement = self._extract_unknown_delivery_settlement_candidate(cleaned, state)
            if unknown_settlement:
                if self._is_plausible_unknown_settlement(unknown_settlement):
                    info.city = unknown_settlement
                else:
                    info.city_candidate = unknown_settlement
        address_city = info.city
        if not address_city and (
            state.delivery_method == "ukrposhta"
            or info.method == "ukrposhta"
            or info.method_candidate == "ukrposhta"
        ):
            address_city = state.delivery_city
        info.address = self._extract_delivery_address_candidate(cleaned, address_city)
        if (
            state.delivery_method == "ukrposhta"
            or info.method == "ukrposhta"
            or info.method_candidate == "ukrposhta"
        ):
            merged_address = self._merge_ukrposhta_address_candidate(
                language=state.language.lower(),
                previous_address=state.delivery_address if state.delivery_method == "ukrposhta" else None,
                extracted_address=info.address,
                normalized_message=cleaned,
            )
            if merged_address:
                info.method = info.method or "ukrposhta"
                info.address = merged_address
        info.uncertain = any(marker in cleaned for marker in DELIVERY_UNCERTAINTY_MARKERS)
        hard_uncertainty = any(
            marker in cleaned
            for marker in (
                "або",
                "или",
                "чи то",
                "не пам'ятаю",
                "не помню",
                "не впевнен",
                "не уверен",
            )
        )

        if info.method and info.uncertain and not hard_uncertainty and not any((info.city, info.branch, info.address)):
            info.uncertain = False

        if info.method and hard_uncertainty and not any((info.city, info.branch, info.address)):
            info.method_candidate = info.method
            info.method = None

        if not info.method and state.delivery_method and any((info.city, info.branch, info.address)):
            info.method = state.delivery_method
        if not info.method and info.city and info.branch and not info.address and info.point_type == "branch":
            info.method = "nova_poshta"
        if not info.city and state.delivery_city and info.branch:
            info.city = state.delivery_city
        if info.address and not info.city and state.delivery_city:
            info.city = state.delivery_city
        return info

    def _is_plausible_unknown_settlement(self, settlement: str) -> bool:
        candidate = str(settlement or "").strip()
        if not candidate:
            return False
        lowered = candidate.lower()
        if lowered.startswith(("село ", "селище ", "смт ", "пгт ")):
            return True
        base = re.sub(r"^(?:місто|город|село|селище|смт|пгт)\s+", "", lowered, flags=re.IGNORECASE).strip()
        if not base:
            return False
        if re.search(r"([бвгґджзклмнпрстфхцчшщ])\1", base, flags=re.IGNORECASE):
            return False
        if not re.search(r"[аеёиоуыэюяіїє]", base, flags=re.IGNORECASE):
            return False
        return base.endswith(
            (
                "івка",
                "ївка",
                "овка",
                "евка",
                "ськ",
                "ське",
                "ський",
                "город",
                "град",
                "піль",
                "пілля",
                "ель",
            )
        )

    def _extract_delivery_city_candidate(self, normalized_message: str, state: ConversationState) -> str | None:
        normalized_message = str(normalized_message or "")
        candidates: list[str] = []
        compact_message = re.sub(r"[\s-]+", "", normalized_message.lower())
        known_keys = sorted({*COMMON_CITY_TOKENS, *CITY_NAME_ALIASES.keys()}, key=len, reverse=True)
        for key in known_keys:
            lowered_key = key.lower()
            if " " in lowered_key:
                if lowered_key in normalized_message:
                    candidates.append(key)
                    continue
            if re.search(rf"(?<!\w){re.escape(lowered_key)}(?!\w)", normalized_message, flags=re.IGNORECASE):
                candidates.append(key)
                continue
            compact_key = re.sub(r"[\s-]+", "", lowered_key)
            if compact_key and compact_key in compact_message:
                candidates.append(key)
        for candidate in candidates:
            normalized = self._normalize_city_name(candidate)
            if normalized:
                return normalized
        explicit_settlement_match = re.search(
            r"\b(?P<prefix>місто|город|село|селище|смт|пгт)\s+(?P<name>[a-zа-яіїєґё'’-]+(?:[\s-]+[a-zа-яіїєґё'’-]+){0,2})",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if explicit_settlement_match:
            prefix = str(explicit_settlement_match.group("prefix") or "").strip().lower()
            name = str(explicit_settlement_match.group("name") or "").strip(" ,.-")
            name = re.sub(
                rf"\b(?:{DELIVERY_BRANCH_PATTERN}|{PICKUP_MACHINE_PATTERN}|номер|вулиця|улица|будинок|дом|квартира|індекс|индекс)\b.*$",
                "",
                name,
                flags=re.IGNORECASE,
            ).strip(" ,.-")
            compact_name = re.sub(r"[\s-]+", "", name)
            allow_unknown_settlement = bool(
                state.delivery_method
                or state.delivery_confirmation_pending
                or re.search(rf"\b(?:{PICKUP_MACHINE_PATTERN})\b", normalized_message, flags=re.IGNORECASE)
                or self._message_mentions_nova_poshta(normalized_message)
                or self._message_mentions_ukrposhta(normalized_message)
            )
            if (
                len(compact_name) >= 4
                and not self._looks_like_non_city_phrase(name)
                and not self._looks_like_garbage_delivery_entity(name)
            ):
                strict_match = self._extract_known_city_from_fragment(name)
                if strict_match:
                    if prefix in {"село", "селище"}:
                        return f"{prefix} {strict_match}"
                    if prefix in {"смт", "пгт"}:
                        return f"смт {strict_match}"
                    return strict_match
        return None

    def _titlecase_phrase(self, value: str) -> str:
        cleaned = str(value or "").strip(" ,.-")
        if not cleaned:
            return ""
        parts = [part for part in re.split(r"[\s-]+", cleaned) if part]
        return " ".join(part[:1].upper() + part[1:] for part in parts)

    def _extract_known_city_from_fragment(self, fragment: str) -> str | None:
        message = str(fragment or "").strip()
        if not message:
            return None
        compact_message = re.sub(r"[\s-]+", "", message.lower())
        known_keys = sorted({*COMMON_CITY_TOKENS, *CITY_NAME_ALIASES.keys()}, key=len, reverse=True)
        candidates: list[str] = []
        for key in known_keys:
            lowered_key = key.lower()
            if " " in lowered_key:
                if lowered_key in message.lower():
                    candidates.append(key)
                    continue
            if re.search(rf"(?<!\w){re.escape(lowered_key)}(?!\w)", message, flags=re.IGNORECASE):
                candidates.append(key)
                continue
            compact_key = re.sub(r"[\s-]+", "", lowered_key)
            if compact_key and compact_key in compact_message:
                candidates.append(key)
        for candidate in candidates:
            normalized = self._normalize_city_name(candidate)
            if normalized:
                return normalized
        return None

    def _extract_fuzzy_delivery_city_candidate(self, normalized_message: str) -> str | None:
        cleaned = str(normalized_message or "").strip().lower()
        if not cleaned or any(char.isdigit() for char in cleaned):
            return None
        tokens = re.findall(r"[a-zа-яіїєґё'’-]+", cleaned, flags=re.IGNORECASE)
        if not 1 <= len(tokens) <= 3:
            return None
        if self._looks_like_non_city_phrase(cleaned):
            return None
        fuzzy_candidates: list[str] = []
        for size in (3, 2, 1):
            for index in range(0, max(len(tokens) - size + 1, 0)):
                candidate = " ".join(tokens[index : index + size]).strip()
                if candidate and not self._looks_like_non_city_phrase(candidate):
                    fuzzy_candidates.append(candidate)
        for candidate in fuzzy_candidates:
            normalized = self._fuzzy_match_known_city(candidate)
            if normalized:
                return normalized
        return None

    def _extract_unknown_delivery_settlement_candidate(
        self,
        normalized_message: str,
        state: ConversationState,
    ) -> str | None:
        if state.stage != DialogueStage.DELIVERY and not state.delivery_confirmation_pending:
            return None
        if not (
            state.delivery_method
            or state.delivery_confirmation_pending
            or re.search(rf"\b(?:{PICKUP_MACHINE_PATTERN})\b", normalized_message, flags=re.IGNORECASE)
            or self._message_mentions_nova_poshta(normalized_message)
            or self._message_mentions_ukrposhta(normalized_message)
        ):
            return None

        explicit_match = re.search(
            r"\b(?P<prefix>місто|город|село|селище|смт|пгт)\s+(?P<name>[a-zа-яіїєґё'’-]+(?:[\s-]+[a-zа-яіїєґё'’-]+){0,2})",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if explicit_match:
            prefix = str(explicit_match.group("prefix") or "").strip().lower()
            name = str(explicit_match.group("name") or "").strip(" ,.-")
            normalized = self._normalize_city_name(f"{prefix} {name}")
            if normalized and self._is_plausible_unknown_settlement(normalized):
                return normalized
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message.lower())
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.-")
        if not cleaned:
            return None
        disallowed_tokens = {
            "так",
            "да",
            "актуально",
            "актуальне",
            "добрий",
            "доброго",
            "добрый",
            "доброе",
            "слухаю",
            "слушаю",
            "слухав",
            "слушал",
            "алло",
            "аллоу",
            "угу",
            "ага",
            "добре",
            "хорошо",
            "дякую",
            "спасибо",
            "підтверджую",
            "подтверждаю",
            "нова",
            "новая",
            "пошта",
            "почта",
            "укрпошта",
            "укрпочта",
            "поштомат",
            "поштомата",
            "поштомату",
            "постомат",
            "постомата",
            "постомату",
            "відділення",
            "отделение",
            "отделения",
        }

        def resolve_clause(candidate_clause: str) -> str | None:
            candidate_clause = candidate_clause.strip(" ,.-")
            candidate_clause = re.sub(
                rf"\b(?:{DELIVERY_BRANCH_PATTERN}|{PICKUP_MACHINE_PATTERN}|номер)\b.*$",
                "",
                candidate_clause,
                flags=re.IGNORECASE,
            ).strip(" ,.-")
            if not candidate_clause or self._looks_like_non_city_phrase(candidate_clause):
                return None
            tokens = re.findall(r"[a-zа-яіїєґё'’-]+", candidate_clause, flags=re.IGNORECASE)
            if not 1 <= len(tokens) <= 2:
                return None
            if any(re.match(r"(?:поштом|постом|почтом)", token, flags=re.IGNORECASE) for token in tokens):
                return None
            if any(re.search(r"(.)\1{2,}", token, flags=re.IGNORECASE) for token in tokens):
                return None
            if any(re.search(r"([аеёиоуыэюяіїє])\1{1,}$", token, flags=re.IGNORECASE) for token in tokens):
                return None
            if any(token in disallowed_tokens for token in tokens):
                return None
            if self._message_mentions_pickup_machine_fuzzy(normalized_message) and len(tokens) == 1:
                return None
            candidate = None
            prefix = None
            if len(tokens) == 2:
                first, second = tokens
                if first in {"село", "селище", "смт", "пгт", "місто", "город"}:
                    prefix = first
                    candidate = second
                else:
                    if len(second) < 6 or len(first) > 5:
                        return None
                    candidate = second
            else:
                candidate = tokens[0]
            candidate = str(candidate or "").strip()
            compact_candidate = re.sub(r"[\s-]+", "", candidate)
            min_compact_len = 3 if prefix else 6
            if len(compact_candidate) < min_compact_len or self._looks_like_non_city_phrase(candidate):
                return None
            if self._looks_like_garbage_delivery_entity(candidate):
                return None
            titled = self._titlecase_phrase(candidate)
            if prefix in {"село", "селище"}:
                return f"{prefix} {titled}"
            if prefix in {"смт", "пгт"}:
                return f"смт {titled}"
            if prefix in {"місто", "город"}:
                return titled
            return titled

        for clause in [part.strip() for part in cleaned.split(",") if part.strip()][:3]:
            resolved = resolve_clause(clause)
            if resolved:
                return resolved
        return None

    def _extract_delivery_city_from_branch_context(self, normalized_message: str) -> str | None:
        branch_match = re.search(
            rf"\b(?:{DELIVERY_BRANCH_PATTERN}|номер)\b",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if not branch_match:
            return None
        prefix = normalized_message[: branch_match.start()].strip(" ,.-")
        if not prefix:
            return None
        clauses = [part.strip(" ,.-") for part in re.split(r"[,;:]+", prefix) if part.strip(" ,.-")]
        if not clauses:
            clauses = [prefix]
        for clause in reversed(clauses):
            cleaned_clause = re.sub(
                r"\b(?:нова\s+пошта|нова|укрпошта|укрпочта|укорпошта|укорпочта|пошта|почта)\b",
                "",
                clause,
                flags=re.IGNORECASE,
            ).strip(" ,.-")
            tokens = re.findall(r"[a-zа-яіїєґё'’-]+", cleaned_clause, flags=re.IGNORECASE)
            while tokens and ORDINAL_BRANCH_MAP.get(tokens[-1].lower()) is not None:
                tokens.pop()
            candidate = " ".join(tokens).strip()
            if not candidate:
                continue
            normalized = self._normalize_city_name(candidate)
            if normalized:
                return normalized
            compact_candidate = re.sub(r"[\s-]+", "", candidate)
            if len(compact_candidate) < 6:
                continue
            if self._looks_like_non_city_phrase(candidate) or self._looks_like_garbage_delivery_entity(candidate):
                continue
            return self._titlecase_phrase(candidate)
        return None

    def _fuzzy_match_known_city(self, candidate: str) -> str | None:
        compact_candidate = re.sub(r"[\s-]+", "", candidate.lower())
        if not compact_candidate or len(compact_candidate) < 6:
            return None
        canonical_city_map: dict[str, str] = {}
        for token in COMMON_CITY_TOKENS:
            lowered = token.lower()
            canonical_city_map[re.sub(r"[\s-]+", "", lowered)] = CITY_NAME_ALIASES.get(lowered) or " ".join(
                part[:1].upper() + part[1:] for part in token.split() if part
            )
        for alias_key, alias_value in CITY_NAME_ALIASES.items():
            canonical_city_map[re.sub(r"[\s-]+", "", alias_key.lower())] = alias_value
        close_matches = difflib.get_close_matches(compact_candidate, list(canonical_city_map.keys()), n=1, cutoff=0.78)
        if not close_matches:
            return None
        return canonical_city_map[close_matches[0]]

    def _looks_like_non_city_phrase(self, candidate: str) -> bool:
        lowered = candidate.lower()
        if re.search(r"\b(?:поштом|постом|почтом)\w*\b", lowered, flags=re.IGNORECASE):
            return True
        if re.search(r"\b(?:пошто|пошт|почто|почт)\w*\b", lowered, flags=re.IGNORECASE):
            return True
        return any(
            token in lowered
            for token in (
                "нова",
                "новая",
                "пошта",
                "почта",
                "укрпошта",
                "укрпочта",
                "номер",
                "отделение",
                "відділення",
                "підтвердж",
                "подтверж",
                "послеплата",
                "післяплата",
                "доставка",
            )
        )

    def _message_mentions_nova_poshta(self, normalized_message: str) -> bool:
        if any(token in normalized_message for token in ("новапошта", "новаяпочта")):
            return True
        tokens = re.findall(r"[a-zа-яіїєґё]+", normalized_message.lower(), flags=re.IGNORECASE)
        if any(token.startswith(("новапошт", "новаяпочт")) for token in tokens):
            return True
        has_nova = any(token.startswith("нов") for token in tokens)
        has_post = any(token.startswith(("пошт", "почт", "пошк", "пост")) for token in tokens)
        return has_nova and has_post

    def _message_mentions_nova_poshta_weak(self, normalized_message: str) -> bool:
        lowered = normalized_message.lower()
        tokens = re.findall(r"[a-zа-яіїєґё]+", lowered, flags=re.IGNORECASE)
        if re.search(r"(?<!\w)(?:нп|н\\.п)(?!\w)", lowered, flags=re.IGNORECASE):
            return True
        if any(token.startswith("нов") for token in tokens) and not self._message_mentions_nova_poshta(lowered):
            return True
        return False

    def _message_mentions_ukrposhta(self, normalized_message: str) -> bool:
        if any(token in normalized_message for token in ("укрпочта", "укорпочта", "укорпошта")):
            return True
        tokens = re.findall(r"[a-zа-яіїєґё]+", normalized_message.lower(), flags=re.IGNORECASE)
        if any(token.startswith(("укрпошт", "укрпочт", "укорпошт", "укорпочт")) for token in tokens):
            return True
        has_ukr = any(token.startswith(("укр", "укор")) for token in tokens)
        has_post = any(token.startswith(("пошт", "почт")) for token in tokens)
        return has_ukr and has_post

    def _message_mentions_ukrposhta_weak(self, normalized_message: str) -> bool:
        lowered = normalized_message.lower()
        tokens = re.findall(r"[a-zа-яіїєґё]+", lowered, flags=re.IGNORECASE)
        if any(token.startswith(("укр", "укор")) for token in tokens) and not self._message_mentions_ukrposhta(lowered):
            return True
        return False

    def _extract_delivery_branch_candidate(
        self,
        normalized_message: str,
        state: ConversationState,
        info: DeliveryInfo,
    ) -> str | None:
        lowered_message = normalized_message.lower()
        if re.search(r"\b(?:грн|грив|uah|₴|руб|₽|usd|eur|\\$|€)\b", lowered_message) and re.search(
            r"\b\d{1,3}[.,]\d{3}\b",
            lowered_message,
        ):
            return None
        explicit_pickup_machine_word = bool(
            re.search(r"\b(?:поштом|постом|штом|штам|postomat|почтомат)\w*\b", lowered_message, flags=re.IGNORECASE)
        )
        if info.point_type == "pickup_machine" or self._message_mentions_pickup_machine_fuzzy(normalized_message):
            pickup_machine_candidates = self._pickup_machine_numeric_candidates_from_segment(normalized_message)
            if pickup_machine_candidates:
                best_candidate = pickup_machine_candidates[0]
                if (
                    best_candidate.isdigit()
                    and len(best_candidate) == 4
                    and not explicit_pickup_machine_word
                ):
                    return None
                return best_candidate
        known_city = info.city or state.delivery_city
        has_explicit_branch_marker = bool(
            re.search(
                rf"(?:{PICKUP_MACHINE_PATTERN}|{DELIVERY_BRANCH_PATTERN}|номер)\b",
                normalized_message,
                flags=re.IGNORECASE,
            )
        )
        if state.delivery_method == "ukrposhta" and state.delivery_address and not has_explicit_branch_marker:
            return None
        replacement_digits = re.findall(r"\b(\d{5})\b", normalized_message)
        if replacement_digits and (info.method or state.delivery_method or known_city):
            lowered = f" {normalized_message.lower()} "
            if " не " in lowered and " а " in lowered:
                return replacement_digits[-1]
        spaced_delivery_number = self._extract_spaced_delivery_number(normalized_message)
        if spaced_delivery_number is not None and (known_city or has_explicit_branch_marker):
            return spaced_delivery_number
        if spaced_delivery_number is not None and (info.method or state.delivery_method):
            if len(spaced_delivery_number) >= 5:
                return spaced_delivery_number
        split_pickup_machine_number = self._extract_split_pickup_machine_number(normalized_message)
        if split_pickup_machine_number is not None:
            return split_pickup_machine_number
        patterns = (
            rf"(?:{PICKUP_MACHINE_PATTERN})\s*(?:номер\s*)?(\d{{1,4}})",
            rf"(?:{DELIVERY_BRANCH_PATTERN})\s*(?:номер\s*)?(\d{{1,4}})",
            rf"(\d{{1,4}})\s*(?:{DELIVERY_BRANCH_PATTERN})",
        )
        for pattern in patterns:
            match = re.search(pattern, normalized_message, flags=re.IGNORECASE)
            if match:
                return match.group(1)

        bare_digit_match = re.fullmatch(r"(\d{2,4})[.?!,]*", normalized_message.strip())
        if (info.method or state.delivery_method or known_city) and bare_digit_match:
            return bare_digit_match.group(1)

        if known_city:
            city_then_digits_match = re.fullmatch(
                rf"{re.escape(known_city)}[\s,.-]+(\d{{1,4}})",
                normalized_message.strip(),
                flags=re.IGNORECASE,
            )
            if city_then_digits_match:
                return city_then_digits_match.group(1)

        candidate_segments = [normalized_message]
        prefix_keyword_match = re.search(
            rf"(.+?)\s+(?:це\s+і\s+є\s+)?номер\s+(?:поштомата|поштомату|відділення|отделения)\b",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if prefix_keyword_match:
            candidate_segments.insert(0, prefix_keyword_match.group(1).strip())
        pickup_prefix_match = re.search(
            rf"(.+?)\s+(?:це|это)\s+(?:{PICKUP_MACHINE_PATTERN})\b",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if pickup_prefix_match:
            candidate_segments.insert(0, pickup_prefix_match.group(1).strip())
        keyword_match = re.search(
            rf"(?:{PICKUP_MACHINE_PATTERN}|{DELIVERY_BRANCH_PATTERN}|номер)\b[\s,.:-]*(.+)$",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if keyword_match:
            candidate_segments.insert(0, keyword_match.group(1).strip())
        for segment in candidate_segments:
            segment = re.sub(
                rf"^(?:(?:{PICKUP_MACHINE_PATTERN})\b(?:\s+(?:це|то))?|(?:{DELIVERY_BRANCH_PATTERN}|номер)\b)[\s,.:-]*",
                "",
                segment,
                flags=re.IGNORECASE,
            ).strip()
            segment_variants: list[str] = []
            for candidate in re.split(r"[,.!?;:]+", segment):
                normalized_candidate = candidate.strip()
                if normalized_candidate:
                    segment_variants.append(normalized_candidate)
            if segment and segment not in segment_variants:
                segment_variants.append(segment)
            for candidate in segment_variants:
                candidate = re.sub(
                    rf"^(?:{PICKUP_MACHINE_PATTERN})\b(?:\s+(?:це|то))?[\s,.:-]*",
                    "",
                    candidate,
                    flags=re.IGNORECASE,
                ).strip()
                if not candidate:
                    continue
                candidate = re.sub(r"[^\w\s'’іїєґ-]+", " ", candidate).strip()
                if not candidate:
                    continue
                candidate = self._normalize_malformed_branch_hundreds(candidate)
                hybrid_branch_value = self._extract_hybrid_delivery_branch_number(candidate)
                if hybrid_branch_value is not None and (known_city or has_explicit_branch_marker):
                    return hybrid_branch_value
                for parser_language in ("uk", "ru"):
                    numeric_value = parse_spoken_digit_sequence(candidate, parser_language)
                    if numeric_value is not None and (known_city or has_explicit_branch_marker):
                        return str(numeric_value)
                for parser_language in ("uk", "ru"):
                    numeric_value = parse_spoken_number(candidate, parser_language)
                    if numeric_value is not None and 1 <= numeric_value <= 9999 and (known_city or has_explicit_branch_marker):
                        return str(numeric_value)

        cleaned_tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message).split()
        for token in cleaned_tokens:
            ordinal_value = ORDINAL_BRANCH_MAP.get(token.lower())
            if ordinal_value is not None:
                return str(ordinal_value)
        return None

    def _extract_delivery_branch_preference(self, normalized_message: str) -> str | None:
        cleaned = str(normalized_message or "").strip().lower()
        if not cleaned:
            return None
        if re.search(r"\b(?:будь[- ]?яке|любо[еє]|неважно|все\s+равно|як\s+завгодно|як\s+угодно)\b", cleaned):
            return "any"
        if re.search(r"\b(?:ближче|ближе)\s+до\s+центру\b|\bцентральн[а-яіїєґё]+\b|\bцентр(?:у|а)?\b", cleaned):
            return "center"
        if re.search(r"\b(?:біля|возле)\s+метро\b", cleaned):
            return "metro"
        if re.search(
            r"\b(?:по|за)\s+адрес(?:ою|ою|у)?\b|\b(?:біля|возле)\s+(?:дому|дома)\b|\b(?:до|к)\s+(?:дому|дома)\b",
            cleaned,
        ):
            return "near_address"
        if re.search(r"\b(?:найближч[а-яіїєґё]+|ближайш[а-яіїєґё]+|поруч|поблизу|рядом|поближе)\b", cleaned):
            return "nearest"
        return None

    def _apply_pickup_machine_source_of_truth(
        self,
        *,
        previous_state: ConversationState,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> ConversationState:
        if not self._should_use_pickup_machine_source_of_truth(request, interpreted, state):
            return state
        candidate_numbers = self._collect_pickup_machine_candidate_numbers(
            normalized_message=interpreted.normalized_message,
            previous_state=previous_state,
            interpreted=interpreted,
            state=state,
        )
        if not candidate_numbers:
            return state
        candidate_city = state.delivery_city or interpreted.delivery_info.city or previous_state.delivery_city
        lookup_numbers = candidate_numbers
        if not candidate_city:
            max_length = max(len(number) for number in candidate_numbers)
            lookup_numbers = [number for number in candidate_numbers if len(number) == max_length]
        for candidate_number in lookup_numbers:
            warehouse_match = (
                self.nova_poshta_service.find_pickup_machine(candidate_city, candidate_number)
                if candidate_city
                else self.nova_poshta_service.find_pickup_machine_by_number(candidate_number)
            )
            if warehouse_match is None and candidate_city and len(candidate_number) == 5:
                city_candidates = self.nova_poshta_service.find_pickup_machine_city_candidates_by_number(
                    candidate_number,
                    limit=3,
                )
                if len(city_candidates) == 1:
                    resolved_city = city_candidates[0]
                    warehouse_match = self.nova_poshta_service.find_pickup_machine(resolved_city, candidate_number)
                    if warehouse_match is None:
                        warehouse_match = self.nova_poshta_service.find_pickup_machine_by_number(candidate_number)
                elif len(city_candidates) >= 2:
                    updated = state.model_copy(deep=True)
                    updated.delivery_method = state.delivery_method or "nova_poshta"
                    updated.delivery_city = None
                    updated.delivery_branch = candidate_number
                    updated.delivery_point_type = "pickup_machine"
                    updated.delivery_address = None
                    updated.delivery_details_uncertain = True
                    updated.delivery_lookup_failed = True
                    updated.delivery_lookup_requested_branch = candidate_number
                    updated.delivery_lookup_suggestions = city_candidates
                    updated.transcript.append("audit:pickup_machine_source_of_truth:ambiguous_number_candidates")
                    return updated
            if warehouse_match is None:
                continue
            updated = state.model_copy(deep=True)
            updated.delivery_method = "nova_poshta"
            updated.delivery_city = self._normalize_city_name(warehouse_match.city) or warehouse_match.city
            updated.delivery_branch = warehouse_match.branch
            updated.delivery_point_type = warehouse_match.point_type
            updated.delivery_address = None
            updated.delivery_details_uncertain = False
            updated.transcript.append(
                f"audit:pickup_machine_source_of_truth:{'city_match_success' if candidate_city else 'unique_number_match'}"
            )
            return updated
        if not candidate_city:
            for candidate_number in lookup_numbers:
                if len(candidate_number) != 5:
                    continue
                candidates = self.nova_poshta_service.find_pickup_machine_city_candidates_by_number(candidate_number, limit=3)
                if len(candidates) < 2:
                    continue
                updated = state.model_copy(deep=True)
                updated.delivery_method = state.delivery_method or "nova_poshta"
                updated.delivery_city = None
                updated.delivery_branch = candidate_number
                updated.delivery_point_type = "pickup_machine"
                updated.delivery_address = None
                updated.delivery_details_uncertain = True
                updated.delivery_lookup_failed = True
                updated.delivery_lookup_requested_branch = candidate_number
                updated.delivery_lookup_suggestions = candidates
                updated.transcript.append("audit:pickup_machine_source_of_truth:ambiguous_number_candidates")
                return updated
        live_1010_fallback = self._resolve_live_pickup_machine_1010_fallback(
            candidate_city=candidate_city,
            candidate_numbers=candidate_numbers,
            normalized_message=interpreted.normalized_message,
            state=state,
        )
        if live_1010_fallback is not None:
            return live_1010_fallback
        stt_provider = str(request.metadata.get("stt_provider") or "").strip().lower()
        if (
            stt_provider == "elevenlabs_realtime"
            and interpreted.delivery_info.branch
            and candidate_numbers
            and max(len(number) for number in candidate_numbers) <= 4
        ):
            updated = state.model_copy(deep=True)
            updated.delivery_method = state.delivery_method or "nova_poshta"
            updated.delivery_city = state.delivery_city or previous_state.delivery_city
            updated.delivery_branch = None
            updated.delivery_point_type = "pickup_machine"
            updated.delivery_address = None
            updated.delivery_details_uncertain = False
            if candidate_city:
                updated.transcript.append("audit:pickup_machine_source_of_truth:city_mismatch_no_fallback")
            return updated
        if state.delivery_branch != previous_state.delivery_branch or interpreted.delivery_info.branch:
            updated = state.model_copy(deep=True)
            updated.delivery_method = state.delivery_method or "nova_poshta"
            updated.delivery_city = state.delivery_city or previous_state.delivery_city
            updated.delivery_point_type = "pickup_machine"
            updated.delivery_address = None
            updated.delivery_details_uncertain = True
            if candidate_city:
                updated.transcript.append("audit:pickup_machine_source_of_truth:city_mismatch_no_fallback")
            return updated
        if candidate_city:
            updated = state.model_copy(deep=True)
            updated.transcript.append("audit:pickup_machine_source_of_truth:city_mismatch_no_fallback")
            return updated
        return state

    def _apply_delivery_lookup_suggestion_selection(
        self,
        *,
        previous_state: ConversationState,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> ConversationState:
        selected_city = self._resolve_delivery_lookup_suggestion_city(
            normalized_message=interpreted.normalized_message,
            previous_state=previous_state,
        )
        if selected_city is not None and previous_state.delivery_lookup_requested_branch:
            requested_branch = str(previous_state.delivery_lookup_requested_branch).strip()
            if requested_branch:
                updated = state.model_copy(deep=True)
                updated.delivery_method = previous_state.delivery_method or state.delivery_method or "nova_poshta"
                updated.delivery_city = selected_city
                updated.delivery_branch = requested_branch
                updated.delivery_point_type = "pickup_machine"
                updated.delivery_address = None
                updated.delivery_details_uncertain = True
                updated.delivery_lookup_failed = False
                updated.delivery_lookup_requested_branch = None
                updated.delivery_lookup_suggestions = []
                warehouse_match = self.nova_poshta_service.find_pickup_machine(selected_city, requested_branch)
                if warehouse_match is not None:
                    updated.delivery_method = "nova_poshta"
                    updated.delivery_city = self._normalize_city_name(warehouse_match.city) or warehouse_match.city
                    updated.delivery_branch = warehouse_match.branch
                    updated.delivery_point_type = warehouse_match.point_type
                    updated.delivery_details_uncertain = False
                return updated
        selected_branch = self._resolve_delivery_lookup_suggestion_branch(
            normalized_message=interpreted.normalized_message,
            previous_state=previous_state,
        )
        if selected_branch is None:
            return state
        updated = state.model_copy(deep=True)
        updated.delivery_method = previous_state.delivery_method or state.delivery_method or "nova_poshta"
        updated.delivery_city = previous_state.delivery_city or state.delivery_city
        updated.delivery_branch = selected_branch
        updated.delivery_point_type = "branch"
        updated.delivery_address = None
        updated.delivery_details_uncertain = False
        updated.delivery_lookup_failed = False
        updated.delivery_lookup_requested_branch = None
        updated.delivery_lookup_suggestions = []
        return updated

    def _resolve_delivery_lookup_suggestion_city(
        self,
        *,
        normalized_message: str,
        previous_state: ConversationState,
    ) -> str | None:
        if not previous_state.delivery_lookup_failed:
            return None
        if previous_state.delivery_point_type != "pickup_machine":
            return None
        if not previous_state.delivery_lookup_requested_branch:
            return None
        suggestions = [str(item).strip() for item in previous_state.delivery_lookup_suggestions if item]
        if not suggestions:
            return None
        cleaned_tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message.lower()).split()
        if not cleaned_tokens:
            return None
        for explicit in re.findall(r"\b(\d)\b", normalized_message):
            option_index = int(explicit) - 1
            if 0 <= option_index < len(suggestions):
                return suggestions[option_index]
        for token in cleaned_tokens:
            ordinal_value = ORDINAL_BRANCH_MAP.get(token.lower())
            if ordinal_value is None:
                continue
            option_index = ordinal_value - 1
            if 0 <= option_index < len(suggestions):
                return suggestions[option_index]
        lowered = normalized_message.lower()
        for suggestion in suggestions:
            if suggestion.lower() in lowered:
                return suggestion
        return None

    def _apply_nova_poshta_branch_source_of_truth(
        self,
        *,
        previous_state: ConversationState,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> ConversationState:
        if not self._should_use_nova_poshta_branch_source_of_truth(request, interpreted, previous_state, state):
            return state
        candidate_city = state.delivery_city or interpreted.delivery_info.city or previous_state.delivery_city
        candidate_branch = state.delivery_branch or interpreted.delivery_info.branch or previous_state.delivery_branch
        if not candidate_city or not candidate_branch:
            return state
        warehouse_match = self.nova_poshta_service.find_branch(candidate_city, candidate_branch)
        if warehouse_match is None:
            if not self._should_use_nova_poshta_branch_no_match_fallback(interpreted, state):
                return state
            updated = state.model_copy(deep=True)
            updated.delivery_city = self._normalize_city_name(candidate_city) or candidate_city
            updated.delivery_branch = None
            updated.delivery_point_type = "branch"
            updated.delivery_address = None
            updated.delivery_details_uncertain = True
            updated.delivery_lookup_failed = True
            updated.delivery_lookup_requested_branch = str(candidate_branch).strip() or None
            updated.delivery_lookup_suggestions = self.nova_poshta_service.suggest_branch_options(candidate_city, limit=2)
            return updated
        updated = state.model_copy(deep=True)
        updated.delivery_method = "nova_poshta"
        updated.delivery_city = self._normalize_city_name(warehouse_match.city) or warehouse_match.city
        updated.delivery_branch = warehouse_match.branch
        updated.delivery_point_type = warehouse_match.point_type
        updated.delivery_address = None
        updated.delivery_details_uncertain = False
        updated.delivery_lookup_failed = False
        updated.delivery_lookup_requested_branch = None
        updated.delivery_lookup_suggestions = []
        return updated

    def _should_use_nova_poshta_branch_no_match_fallback(
        self,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> bool:
        if not state.delivery_city:
            return False
        return bool(interpreted.delivery_info.city or state.delivery_confirmation_pending)

    def _resolve_delivery_lookup_suggestion_branch(
        self,
        *,
        normalized_message: str,
        previous_state: ConversationState,
    ) -> str | None:
        if not previous_state.delivery_lookup_failed:
            return None
        suggestion_numbers = self._extract_delivery_lookup_suggestion_numbers(previous_state.delivery_lookup_suggestions)
        if not suggestion_numbers:
            return None
        cleaned_tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", normalized_message.lower()).split()
        if not cleaned_tokens:
            return None
        explicit_numbers = re.findall(r"\d{1,4}", normalized_message)
        for number in explicit_numbers:
            if number in suggestion_numbers:
                return number
        for token in cleaned_tokens:
            ordinal_value = ORDINAL_BRANCH_MAP.get(token.lower())
            if ordinal_value is None:
                continue
            option_index = ordinal_value - 1
            if 0 <= option_index < len(suggestion_numbers):
                return suggestion_numbers[option_index]
        return None

    def _extract_delivery_lookup_suggestion_numbers(self, suggestions: list[str]) -> list[str]:
        numbers: list[str] = []
        for suggestion in suggestions:
            match = re.search(r"\b(\d{1,4})\b", str(suggestion))
            if not match:
                continue
            branch_number = str(match.group(1) or "").strip()
            if branch_number and branch_number not in numbers:
                numbers.append(branch_number)
        return numbers

    def _resolve_live_pickup_machine_1010_fallback(
        self,
        *,
        candidate_city: str | None,
        candidate_numbers: list[str],
        normalized_message: str,
        state: ConversationState,
    ) -> ConversationState | None:
        if not candidate_city:
            return None
        normalized_city = self._normalize_city_name(candidate_city) or candidate_city
        compact_city = re.sub(r"[\s-]+", "", normalized_city.lower())
        if compact_city not in {"київ", "кривийріг"}:
            return None
        if candidate_numbers != ["1010"]:
            return None
        if not re.search(r"\b1010\b", normalized_message):
            return None
        updated = state.model_copy(deep=True)
        updated.delivery_method = state.delivery_method or "nova_poshta"
        updated.delivery_city = normalized_city
        updated.delivery_branch = "1010"
        updated.delivery_point_type = "pickup_machine"
        updated.delivery_address = None
        updated.delivery_details_uncertain = False
        return updated

    def _should_use_pickup_machine_source_of_truth(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> bool:
        if not self.nova_poshta_service.available:
            return False
        if not state.order_confirmed or state.delivery_confirmed:
            return False
        if state.delivery_method == "ukrposhta" and state.delivery_address:
            return False
        runtime_channel = str(request.metadata.get("runtime_channel") or "").strip().lower()
        stt_provider = str(request.metadata.get("stt_provider") or "").strip().lower()
        if runtime_channel != "sip_live" or stt_provider not in {"elevenlabs_realtime", "deepgram"}:
            return False
        normalized_message = interpreted.normalized_message
        if not self._message_mentions_pickup_machine_fuzzy(normalized_message):
            return False
        return bool(
            state.delivery_city
            or interpreted.delivery_info.city
            or self._collect_pickup_machine_candidate_numbers(
                normalized_message=normalized_message,
                previous_state=request.state,
                interpreted=interpreted,
                state=state,
            )
        )

    def _should_use_nova_poshta_branch_source_of_truth(
        self,
        request: ConversationReplyRequest,
        interpreted: InterpretedTurn,
        previous_state: ConversationState,
        state: ConversationState,
    ) -> bool:
        if not self.nova_poshta_service.available:
            return False
        if not state.order_confirmed or state.delivery_confirmed:
            return False
        if state.delivery_method != "nova_poshta":
            return False
        if state.delivery_point_type == "pickup_machine":
            return False
        if self._message_mentions_pickup_machine_fuzzy(interpreted.normalized_message):
            return False
        runtime_channel = str(request.metadata.get("runtime_channel") or "").strip().lower()
        if runtime_channel != "sip_live":
            return False
        if not (state.delivery_city and state.delivery_branch):
            return False
        city_changed = state.delivery_city != previous_state.delivery_city
        branch_changed = state.delivery_branch != previous_state.delivery_branch
        return city_changed or branch_changed or (
            state.delivery_confirmation_pending and interpreted.delivery_info.has_any_details()
        )

    def _ask_delivery_branch_criteria(
        self,
        language: str,
        state: ConversationState,
        *,
        interpreted: InterpretedTurn | None = None,
    ) -> str:
        city_text = self._localize_delivery_text(language, state.delivery_city) if state.delivery_city else None
        requested_branch = state.delivery_lookup_requested_branch
        suggestions = [item for item in state.delivery_lookup_suggestions if item][:2]
        preference = interpreted.delivery_info.branch_preference if interpreted else None
        recent_attempts = 0
        for entry in reversed(state.transcript[-12:]):
            if not isinstance(entry, str) or not entry.startswith("assistant:"):
                continue
            lowered = entry.lower()
            if "відділення" not in lowered and "отделени" not in lowered:
                continue
            if any(token in lowered for token in ("перше", "друге", "первое", "второе", "підкажіть", "подскажите")):
                recent_attempts += 1
        if suggestions and (preference or recent_attempts >= 1):
            options_text = " / ".join(f"{index + 1}) {value}" for index, value in enumerate(suggestions))
            if language == "ru":
                preference_intro = ""
                if preference == "center":
                    preference_intro = "Поняла, вам удобнее ближе к центру. "
                elif preference == "near_address":
                    preference_intro = "Поняла, вам удобнее ближе к дому/по адресу. "
                elif preference == "metro":
                    preference_intro = "Поняла, хотите ближе к метро. "
                elif preference == "nearest":
                    preference_intro = "Поняла, хотите ближайшее. "
                elif preference == "any":
                    preference_intro = "Хорошо, можно любое. "
                intro = (
                    f"Пока не вижу в {city_text} отделения {requested_branch}. "
                    if city_text and requested_branch
                    else "Пока не вижу точного совпадения по отделению. "
                )
                return (
                    f"{intro}{preference_intro}Могу предложить варианты: {options_text}. "
                    "Скажите, пожалуйста: первое или второе (или назовите другой номер/населённый пункт)."
                )
            preference_intro = ""
            if preference == "center":
                preference_intro = "Зрозуміла, вам зручніше ближче до центру. "
            elif preference == "near_address":
                preference_intro = "Зрозуміла, вам зручніше ближче до дому/за адресою. "
            elif preference == "metro":
                preference_intro = "Зрозуміла, хочете ближче до метро. "
            elif preference == "nearest":
                preference_intro = "Зрозуміла, хочете найближче. "
            elif preference == "any":
                preference_intro = "Добре, можна будь-яке. "
            intro = (
                f"Поки не бачу в {city_text} відділення {requested_branch}. "
                if city_text and requested_branch
                else "Поки не бачу точного збігу по відділенню. "
            )
            return (
                f"{intro}{preference_intro}Можу запропонувати варіанти: {options_text}. "
                "Скажіть, будь ласка: перше чи друге (або назвіть інший номер/населений пункт)."
            )
        lowered_city_text = str(city_text or "").strip().lower()
        is_small_settlement = lowered_city_text.startswith(("село ", "селище ", "смт ", "пгт "))
        if language == "ru":
            intro = (
                f"Пока не вижу в {city_text} отделения {requested_branch}. "
                if city_text and requested_branch
                else "Пока не вижу точного совпадения по отделению. "
            )
            if suggestions:
                suggestions_text = ", ".join(suggestions)
                return (
                    f"{intro}Вижу, например, {suggestions_text}. "
                    "Чтобы быстро подобрать удобное отделение и не перечислять весь список, подскажите, пожалуйста: "
                    "вам лучше ближе к центру, к вашему адресу или можете назвать другой номер?"
                )
            if is_small_settlement:
                return (
                    f"{intro}Если в этом населенном пункте нет нужного отделения, назовите, пожалуйста, другой номер "
                    "или ближайший населенный пункт, где вам удобно получить посылку."
                )
            return (
                f"{intro}Чтобы быстро подобрать удобное отделение и не перечислять весь список, подскажите, пожалуйста: "
                "вам лучше ближе к центру, к вашему адресу или можете назвать другой номер?"
            )
        intro = (
            f"Поки не бачу в {city_text} відділення {requested_branch}. "
            if city_text and requested_branch
            else "Поки не бачу точного збігу по відділенню. "
        )
        if suggestions:
            suggestions_text = ", ".join(suggestions)
            return (
                f"{intro}Бачу, наприклад, {suggestions_text}. "
                "Щоб швидко підібрати зручне відділення і не перелічувати весь список, підкажіть, будь ласка: "
                "вам зручніше ближче до центру, до вашої адреси чи можете назвати інший номер?"
            )
        if is_small_settlement:
            return (
                f"{intro}Якщо в цьому населеному пункті немає потрібного відділення, назвіть, будь ласка, інший номер "
                "або найближчий населений пункт, де вам зручно отримати посилку."
            )
        return (
            f"{intro}Щоб швидко підібрати зручне відділення і не перелічувати весь список, підкажіть, будь ласка: "
            "вам зручніше ближче до центру, до вашої адреси чи можете назвати інший номер?"
        )

    def _raw_message_mentions_delivery_method(self, user_message: str) -> bool:
        lowered = str(user_message or "").lower()
        has_poshta = any(token in lowered for token in ("пошт", "почт", "poshta", "posht"))
        has_nova = "нов" in lowered or "nova" in lowered or "nava" in lowered
        has_ukr = "укр" in lowered or "ukr" in lowered
        return bool(has_poshta and (has_nova or has_ukr))

    def _message_mentions_pickup_machine_fuzzy(self, normalized_message: str) -> bool:
        return bool(
            re.search(
                rf"\b(?:{PICKUP_MACHINE_PATTERN})\b",
                normalized_message,
                flags=re.IGNORECASE,
            )
        )

    def _recover_pickup_machine_candidate_from_transcript(
        self,
        *,
        state: ConversationState,
        transcript: list[str],
        limit: int = 6,
    ) -> str | None:
        if not transcript or limit <= 0:
            return None
        language = state.language.lower() if state.language.lower() in {"uk", "ru"} else "uk"
        normalized_user_messages: list[str] = []
        for entry in reversed(transcript):
            if not isinstance(entry, str) or not entry.startswith("user:"):
                continue
            message = entry.split(":", maxsplit=1)[1].strip()
            if not message:
                continue
            normalized_user_messages.append(normalize_transcript_text(message, language).lower())
            if len(normalized_user_messages) >= limit:
                break
        if not normalized_user_messages:
            return None
        for index in range(len(normalized_user_messages)):
            window = normalized_user_messages[index]
            if index + 1 < len(normalized_user_messages):
                window = f"{window} {normalized_user_messages[index + 1]}"
            if not self._message_mentions_pickup_machine_fuzzy(window):
                continue
            candidates = [
                candidate
                for candidate in self._pickup_machine_numeric_candidates_from_segment(window)
                if candidate.isdigit() and len(candidate) == 5
            ]
            if candidates:
                return candidates[0]
        return None

    def _collect_pickup_machine_candidate_numbers(
        self,
        *,
        normalized_message: str,
        previous_state: ConversationState,
        interpreted: InterpretedTurn,
        state: ConversationState,
    ) -> list[str]:
        candidates: list[str] = []

        def add_candidate(value: str | int | None) -> None:
            if value is None:
                return
            text = str(value).strip()
            if not re.fullmatch(r"\d{2,5}", text):
                return
            if text not in candidates:
                candidates.append(text)

        for explicit_digit in re.findall(r"\b(\d{2,5})\b", normalized_message):
            add_candidate(explicit_digit)
        add_candidate(interpreted.delivery_info.branch)
        add_candidate(state.delivery_branch)
        if previous_state.delivery_branch and previous_state.delivery_branch != state.delivery_branch:
            add_candidate(previous_state.delivery_branch)

        candidate_segments = [normalized_message]
        pickup_prefix_match = re.search(
            rf"(.+?)\s+(?:це|это)\s+(?:{PICKUP_MACHINE_PATTERN})\b",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if pickup_prefix_match:
            candidate_segments.insert(0, pickup_prefix_match.group(1).strip())
        pickup_suffix_match = re.search(
            rf"(?:{PICKUP_MACHINE_PATTERN})\b[\s,.:-]*(.+)$",
            normalized_message,
            flags=re.IGNORECASE,
        )
        if pickup_suffix_match:
            candidate_segments.insert(0, pickup_suffix_match.group(1).strip())

        for segment in candidate_segments:
            for parsed_candidate in self._pickup_machine_numeric_candidates_from_segment(segment):
                add_candidate(parsed_candidate)
        return sorted(candidates, key=lambda value: (-len(value), candidates.index(value)))

    def _pickup_machine_numeric_candidates_from_segment(self, segment: str) -> list[str]:
        if not segment:
            return []
        candidates: list[str] = []
        cleaned = re.sub(
            rf"^(?:{PICKUP_MACHINE_PATTERN})\b(?:\s+(?:це|то))?[\s,.:-]*",
            "",
            segment,
            flags=re.IGNORECASE,
        ).strip()
        segment_variants = [cleaned]
        for part in re.split(r"[,:;.!?\-]+", cleaned):
            normalized_part = part.strip()
            if normalized_part:
                segment_variants.append(normalized_part)
        if len(segment_variants) > 1:
            tail_variant = segment_variants[-1]
            if tail_variant:
                segment_variants.append(tail_variant)
        seen_variants: set[str] = set()
        for variant in segment_variants:
            if variant in seen_variants:
                continue
            seen_variants.add(variant)
            variant = self._normalize_malformed_branch_hundreds(variant)
            spaced_delivery_number = self._extract_spaced_delivery_number(variant)
            if spaced_delivery_number is not None and spaced_delivery_number not in candidates:
                candidates.append(spaced_delivery_number)
            split_pickup_machine_number = self._extract_split_pickup_machine_number(variant)
            if split_pickup_machine_number is not None and split_pickup_machine_number not in candidates:
                candidates.append(split_pickup_machine_number)
            compound_spoken_pickup_number = self._extract_compound_spoken_pickup_machine_number(variant)
            if compound_spoken_pickup_number is not None and compound_spoken_pickup_number not in candidates:
                candidates.append(compound_spoken_pickup_number)
            for explicit_digit in re.findall(r"\b(\d{2,5})\b", variant):
                if explicit_digit not in candidates:
                    candidates.append(explicit_digit)
            for parser_language in ("uk", "ru"):
                numeric_value = parse_spoken_digit_sequence(variant, parser_language)
                if numeric_value is not None:
                    text_value = str(numeric_value)
                    if text_value not in candidates:
                        candidates.append(text_value)
            for parser_language in ("uk", "ru"):
                numeric_value = parse_spoken_number(variant, parser_language)
                if numeric_value is not None and 1 <= numeric_value <= 9999:
                    text_value = str(numeric_value)
                    if text_value not in candidates:
                        candidates.append(text_value)
                    phone_form_candidate = self._rewrite_thousands_phone_form_candidate(variant, numeric_value)
                    if phone_form_candidate is not None and phone_form_candidate not in candidates:
                        candidates.append(phone_form_candidate)
        return candidates

    def _extract_compound_spoken_pickup_machine_number(self, segment: str) -> str | None:
        cleaned_tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", segment.lower()).split()
        if len(cleaned_tokens) < 2:
            return None

        thousand_indexes = [
            index
            for index, token in enumerate(cleaned_tokens)
            if "тисяч" in token or "тысяч" in token
        ]
        if thousand_indexes:
            thousand_index = thousand_indexes[0]
            prefix_tokens = cleaned_tokens[:thousand_index]
            suffix_tokens = cleaned_tokens[thousand_index + 1 :]
            if prefix_tokens and suffix_tokens:
                prefix_text = " ".join(prefix_tokens).strip()
                if re.fullmatch(r"\d{1,2}", prefix_text):
                    for parser_language in ("uk", "ru"):
                        suffix_value = parse_spoken_number(" ".join(suffix_tokens), parser_language)
                        if suffix_value is not None and 0 <= suffix_value <= 999:
                            return f"{int(prefix_text)}{suffix_value:03d}"
            return None

        def parse_chunk(chunk_tokens: list[str]) -> str | None:
            chunk = " ".join(chunk_tokens).strip()
            if not chunk:
                return None
            if re.fullmatch(r"\d{1,3}", chunk):
                return chunk.lstrip("0") or "0"
            for parser_language in ("uk", "ru"):
                numeric_value = parse_spoken_number(chunk, parser_language)
                if numeric_value is not None and 1 <= numeric_value <= 999:
                    return str(numeric_value)
            return None

        candidates: list[tuple[str, int]] = []

        def walk(index: int, parts: list[str]) -> None:
            if index >= len(cleaned_tokens):
                candidate = "".join(parts)
                if re.fullmatch(r"\d{4,5}", candidate):
                    if len(candidate) == 5:
                        if len(parts) == 2 and any(len(part) == 3 for part in parts):
                            candidates.append((candidate, len(parts)))
                    else:
                        candidates.append((candidate, len(parts)))
                return
            for width in range(1, min(3, len(cleaned_tokens) - index) + 1):
                parsed = parse_chunk(cleaned_tokens[index : index + width])
                if parsed is None:
                    continue
                walk(index + width, [*parts, parsed])

        walk(0, [])
        if not candidates:
            return None
        candidates.sort(key=lambda item: (len(item[0]), -item[1], item[0]), reverse=True)
        return candidates[0][0]

    def _extract_spaced_delivery_number(self, segment: str) -> str | None:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", segment).strip()
        if not cleaned:
            return None
        for left, right in re.findall(r"\b(\d{1,3})\s+(\d{1,3})\b", cleaned):
            combined = f"{left}{right}"
            if len(combined) in {4, 5}:
                return combined
        return None

    def _extract_split_pickup_machine_number(self, segment: str) -> str | None:
        cleaned = re.sub(r"[^\w\s'’іїєґ-]+", " ", segment).strip()
        if not cleaned:
            return None
        match = re.search(
            rf"(?:{PICKUP_MACHINE_PATTERN})\b[\s,.:-]*(\d{{4}})\s+(\d{{1,2}})\b",
            cleaned,
            flags=re.IGNORECASE,
        )
        if not match:
            match = re.search(r"\b(\d{4})\s+(\d{1,2})\b", cleaned)
            if not match:
                return None
        base = str(match.group(1) or "").strip()
        tail = str(match.group(2) or "").strip()
        if not base.endswith("00"):
            return None
        if not tail.isdigit() or len(tail) > 2:
            return None
        combined = f"{base[:-2]}{tail.zfill(2)}"
        if re.fullmatch(r"\d{4}", combined):
            return combined
        return None

    def _rewrite_thousands_phone_form_candidate(self, segment: str, numeric_value: int) -> str | None:
        cleaned = segment.lower()
        if "тисяч" not in cleaned and "тысяч" not in cleaned:
            return None
        if numeric_value < 2000 or numeric_value > 9999:
            return None
        rewritten = f"1{numeric_value % 1000:03d}"
        if rewritten == str(numeric_value):
            return None
        return rewritten

    def _normalize_malformed_branch_hundreds(self, segment: str) -> str:
        normalized = segment
        replacements = (
            (r"\bдесять\s+(двадцять|тридцять|сорок|п'?ятдесят|шістдесят|сімдесят|вісімдесят|дев'?яносто)\b", r"сто \1"),
            (r"\bдесять\s+(двадцать|тридцать|сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто)\b", r"сто \1"),
        )
        for pattern, replacement in replacements:
            normalized = re.sub(pattern, replacement, normalized, flags=re.IGNORECASE)
        return normalized

    def _extract_hybrid_delivery_branch_number(self, segment: str) -> str | None:
        cleaned_tokens = re.sub(r"[^\w\s'’іїєґ-]+", " ", segment).split()
        if len(cleaned_tokens) < 2:
            return None
        ordinal_value = ORDINAL_BRANCH_MAP.get(cleaned_tokens[-1].lower())
        if ordinal_value is None:
            return None
        prefix = " ".join(cleaned_tokens[:-1]).strip()
        if not prefix:
            return None
        base_value: int | None = None
        if re.fullmatch(r"\d{1,4}", prefix):
            base_value = int(prefix)
        else:
            for parser_language in ("uk", "ru"):
                base_value = parse_spoken_number(prefix, parser_language)
                if base_value is not None:
                    break
        if base_value is None:
            return None
        if base_value % 10 == 0 and 1 <= ordinal_value <= 9:
            return str(base_value + ordinal_value)
        if base_value % 100 == 0 and 10 <= ordinal_value <= 99:
            return str(base_value + ordinal_value)
        return None

    def _extract_delivery_address_candidate(self, normalized_message: str, city: str | None) -> str | None:
        if "?" in normalized_message and not re.search(r"\d", normalized_message):
            return None
        has_address_markers = any(marker in normalized_message for marker in ADDRESS_MARKERS)
        address: str | None = None
        if not has_address_markers:
            if city is None:
                return None
            if not re.search(r"\d", normalized_message):
                return None
            if re.search(
                rf"\b(?:{DELIVERY_BRANCH_PATTERN}|{PICKUP_MACHINE_PATTERN})\b",
                normalized_message,
                flags=re.IGNORECASE,
            ):
                return None
            normalized_city = str(city or "").strip().lower()
            if not normalized_city:
                return None
            lowered_message = normalized_message.lower()
            remainder: str | None = None
            if lowered_message.startswith(normalized_city):
                remainder = lowered_message[len(normalized_city) :]
            else:
                city_match = re.search(
                    rf"(?<!\w){re.escape(normalized_city)}(?!\w)",
                    lowered_message,
                    flags=re.IGNORECASE,
                )
                if city_match is not None:
                    remainder = lowered_message[city_match.end() :]
            remainder = str(remainder or "").strip(" ,.-")
            if not remainder:
                return None
            if not re.search(r"[a-zа-яіїєґё]", remainder, flags=re.IGNORECASE):
                return None
            if not re.search(r"\d", remainder):
                return None
            if re.match(r"^\d", remainder):
                return None
            address = remainder
        address_start = -1
        for marker in ADDRESS_MARKERS:
            candidate_start = normalized_message.find(marker)
            if candidate_start != -1 and (address_start == -1 or candidate_start < address_start):
                address_start = candidate_start
        if address_start != -1:
            address = normalized_message[address_start:].strip(" ,.")
        if not address:
            return None
        address = re.sub(rf"\b(?:{DELIVERY_BRANCH_PATTERN}|{PICKUP_MACHINE_PATTERN})\b.*$", "", address, flags=re.IGNORECASE).strip(" ,.")
        if not address:
            return None
        if city is None and not re.search(r"\d", address):
            return None
        normalized_address = self._normalize_address_text(address, city)
        if normalized_address and normalized_address == normalized_address.lower():
            titled = normalized_address.title()
            return titled[:1].lower() + titled[1:]
        return normalized_address

    def _extract_ukrposhta_address_parts(self, value: str) -> dict[str, str]:
        text = str(value or "").strip()
        lowered = text.lower()
        normalized = re.sub(r"[;]+", ",", lowered)
        normalized = re.sub(r"\s{2,}", " ", normalized).strip()
        parts: dict[str, str] = {}

        oblast_match = re.search(
            r"\b([a-zа-яіїєґ'’-]+(?:ська|цька))\s+(?:область|обл)\b",
            normalized,
            flags=re.IGNORECASE,
        )
        if oblast_match:
            oblast = oblast_match.group(1).strip(" ,.-")
            parts["oblast"] = f"{oblast[:1].upper() + oblast[1:]} область"

        settlement_match = re.search(
            r"\b(смт|пгт|село|селище|місто|город|м\.)\s+([a-zа-яіїєґ'’-]+(?:[\s-]+[a-zа-яіїєґ'’-]+){0,2})",
            normalized,
            flags=re.IGNORECASE,
        )
        if settlement_match:
            prefix = settlement_match.group(1).strip().lower()
            name = settlement_match.group(2).strip(" ,.-")
            name = " ".join(part[:1].upper() + part[1:] for part in re.split(r"[\s-]+", name) if part)
            if prefix in {"м.", "місто", "город"}:
                parts["settlement"] = name
            elif prefix == "пгт":
                parts["settlement"] = f"смт {name}"
            else:
                parts["settlement"] = f"{prefix} {name}"
        else:
            head = text.split(",")[0].strip()
            head_lower = head.lower()
            if head and not any(
                token in head_lower for token in ("вулиц", "улиц", "просп", "пров", "бул", "буд", "дом", "кварт", "кв")
            ):
                if re.search(r"\b(?:укрпошта|укрпочта|нова\s+пошта|новая\s+почта|пошта|почта)\b", head_lower):
                    return parts
                candidate = re.sub(r"[^\w\s'’іїєґ-]+", " ", head).strip()
                if candidate and not any(char.isdigit() for char in candidate):
                    parts["settlement"] = self._titlecase_phrase(candidate)

        street_match = re.search(
            r"\b(вулиця|улица|вул\.?|ул\.?|проспект|просп\.?)\s+([a-zа-яіїєґ0-9'’-]+(?:[\s-]+[a-zа-яіїєґ0-9'’-]+){0,4})"
            r"(?:,|\s+(?:будинок|дом|д\.?|квартира|кв\.?)\b|\s+\d)",
            normalized,
            flags=re.IGNORECASE,
        )
        if street_match:
            name = street_match.group(2)
            name = re.sub(r"\b(?:будинок|дом|д\.?|квартира|кв\.?)\b.*$", "", name, flags=re.IGNORECASE).strip(" ,.-")
            if name:
                title_name = " ".join(part[:1].upper() + part[1:] for part in re.split(r"[\s-]+", name) if part)
                parts["street"] = title_name
        if not parts.get("street"):
            street_only_match = re.search(
                r"\b(вулиця|улица|вул\.?|ул\.?|проспект|просп\.?)\s+([a-zа-яіїєґ0-9'’-]+(?:[\s-]+[a-zа-яіїєґ0-9'’-]+){0,6})\s*$",
                normalized,
                flags=re.IGNORECASE,
            )
            if street_only_match:
                name = street_only_match.group(2).strip(" ,.-")
                if name and not any(char.isdigit() for char in name):
                    parts["street"] = " ".join(
                        part[:1].upper() + part[1:] for part in re.split(r"[\s-]+", name) if part
                    )

        house_match = re.search(r"\b(?:будинок|дом|д\.?)\s*([0-9]{1,5}[a-zа-я]?)\b", normalized, flags=re.IGNORECASE)
        if not house_match and parts.get("street"):
            house_match = re.search(
                r"\b(?:вулиця|улица|вул\.?|ул\.?|проспект|просп\.?)\s+[a-zа-яіїєґ0-9'’-]+(?:[\s-]+[a-zа-яіїєґ0-9'’-]+){0,6}\s+([0-9]{1,5}[a-zа-я]?)\b",
                normalized,
                flags=re.IGNORECASE,
            )
        if house_match:
            parts["house"] = house_match.group(1).strip()
        if not parts.get("street") and not parts.get("house"):
            simple_street_house = re.fullmatch(
                r"\s*([a-zа-яіїєґ'’-]+(?:[\s-]+[a-zа-яіїєґ'’-]+){0,4})\s+([0-9]{1,5}[a-zа-я]?)\s*",
                normalized,
                flags=re.IGNORECASE,
            )
            if simple_street_house and not re.search(
                r"\b(?:область|обл|смт|пгт|село|селище|місто|город|м\.|вулиця|вул|улица|ул|просп|пров|бул|будинок|дом|д\.|квартира|кв)\b",
                normalized,
                flags=re.IGNORECASE,
            ):
                name = simple_street_house.group(1).strip(" ,.-")
                house = simple_street_house.group(2).strip()
                if name and house:
                    parts["street"] = " ".join(
                        part[:1].upper() + part[1:] for part in re.split(r"[\s-]+", name) if part
                    )
                    parts["house"] = house

        apartment_match = re.search(r"\b(?:квартира|кв\.?)\s*([0-9]{1,5}[a-zа-я]?)\b", normalized, flags=re.IGNORECASE)
        if apartment_match:
            parts["apartment"] = apartment_match.group(1).strip()

        return parts

    def _format_ukrposhta_address_parts(self, language: str, parts: dict[str, str]) -> str | None:
        segments: list[str] = []
        oblast = str(parts.get("oblast") or "").strip()
        settlement = str(parts.get("settlement") or "").strip()
        street = str(parts.get("street") or "").strip()
        house = str(parts.get("house") or "").strip()
        apartment = str(parts.get("apartment") or "").strip()
        if oblast:
            segments.append(oblast)
        if settlement:
            segments.append(settlement)
        if street:
            segments.append(("улица " if language == "ru" else "вулиця ") + street)
        if house:
            segments.append(("дом " if language == "ru" else "будинок ") + house)
        if apartment:
            segments.append(("квартира " if language == "ru" else "квартира ") + apartment)
        combined = ", ".join(segment.strip(" ,.-") for segment in segments if segment.strip(" ,.-")).strip(" ,.-")
        return combined or None

    def _merge_ukrposhta_address_candidate(
        self,
        *,
        language: str,
        previous_address: str | None,
        extracted_address: str | None,
        normalized_message: str,
    ) -> str | None:
        extracted = str(extracted_address or "").strip(" ,.-")
        previous = str(previous_address or "").strip(" ,.-")
        message = str(normalized_message or "").strip()

        if extracted:
            extracted_lower = extracted.lower()
            if extracted_lower in {"укрпошта", "укрпочта"}:
                return None
            return extracted

        if not previous:
            return None

        lowered_message = message.lower()
        if not re.search(r"\d", lowered_message):
            return None

        fragment: str | None = None
        for marker in ("будинок", "буд.", "дом", "д.", "квартира", "кв."):
            index = lowered_message.find(marker)
            if index != -1:
                fragment = message[index:].strip(" ,.-")
                break
        if not fragment:
            return None

        candidate = f"{previous}, {fragment}"
        candidate = re.sub(r"\s{2,}", " ", candidate).strip(" ,.-")
        return candidate or None

    def _should_use_short_order_reanchor(self, state: ConversationState) -> bool:
        assistant_turns = [line for line in state.transcript if line.startswith("assistant:")]
        return len(assistant_turns) >= 2

    def _text(self, language: str, uk_text: str, ru_text: str) -> str:
        return ru_text if language == "ru" else uk_text

    def _parse_model_payload(self, raw_text: str) -> dict[str, Any]:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)

        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{[\s\S]*\}", cleaned)
            if not match:
                raise
            payload = json.loads(match.group(0))

        if not isinstance(payload, dict):
            raise ValueError("Model payload must be a JSON object")
        return payload

    def _is_valid_action(self, action: str) -> bool:
        return action in {
            "acknowledge_greeting",
            "clarify_order",
            "reassure_customer",
            "confirm_order",
            "ask_delivery",
            "ask_delivery_correction",
            "ask_delivery_branch_criteria",
            "review_delivery_details",
            "await_delivery_confirmation",
            "explain_delivery_options",
            "confirm_delivery",
            "offer_upsell",
            "explain_upsell",
            "explain_upsell_short",
            "handle_objection:price",
            "handle_objection:need_time",
            "handle_objection:need_details",
            "handle_objection:not_needed",
            "accept_upsell",
            "cancel_order",
            "close_without_upsell",
        } or action.startswith("confirm_delivery:")


def price_tail(language: str, price_reassurance: str) -> str:
    if not price_reassurance:
        return ""
    if language == "ru":
        return f"То есть смысл доплаты именно в том, что {price_reassurance}."
    return f"Тобто сенс доплати саме в тому, що {price_reassurance}."
