from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha1


REAL_CALL_STYLE_NOTES_UK = [
    "Починай коротко: 'Доброго дня, це інтернет-магазин...'",
    "Тримай м'який живий тон без канцеляриту: 'вам зручно?', 'давайте коротко уточню', 'тоді підкажіть'",
    "Доставку та оплату уточнюй просто і предметно: 'Нова пошта чи Укрпошта', 'оплата при отриманні, так?'",
    "Апсейл подавай м'яко, через користь і практичність, а не як тиск продажем",
    "Якщо клієнт сумнівається в ціні, спочатку визнай сумнів, потім коротко поясни користь або знижку",
    "Чергуй близькі формулювання, щоб сусідні репліки не звучали як один і той самий скрипт",
    "Закривай розмову чітко: 'відправка буде завтра', 'очікуйте на накладну', 'гарного дня'",
]


REAL_CALL_STYLE_NOTES_RU = [
    "Начинай коротко и по делу: 'Добрый день, это интернет-магазин...'",
    "Держи спокойный живой тон без канцелярита: 'вам удобно?', 'давайте коротко уточню', 'тогда подскажите'",
    "Уточняй доставку и оплату простыми вопросами",
    "Апсейл объясняй мягко, через качество, удобство и практичность, без давления",
    "Если клиент упирается в цену, сначала признай сомнение, потом коротко объясни выгоду",
    "Чередуй близкие формулировки, чтобы соседние реплики не звучали как один и тот же шаблон",
    "Закрывай разговор предметно: 'отправка будет завтра', 'ожидайте накладную', 'хорошего дня'",
]


@dataclass(frozen=True)
class ProductProfile:
    category: str
    keywords: tuple[str, ...]
    improved_benefits_uk: str
    improved_benefits_ru: str
    price_reassurance_uk: str
    price_reassurance_ru: str
    detail_summary_uk: str
    detail_summary_ru: str


PRODUCT_PROFILES = (
    ProductProfile(
        category="styler",
        keywords=("стайлер", "фен-щітка", "фен щітка", "one step", "hot air styler", "щітка"),
        improved_benefits_uk="має більше насадок, зручніший для різних типів укладки і практичніший у щоденному користуванні",
        improved_benefits_ru="имеет больше насадок, удобнее для разных типов укладки и практичнее в ежедневном использовании",
        price_reassurance_uk="там доплата саме за універсальність, бо один прилад закриває і сушку, і укладку",
        price_reassurance_ru="там доплата именно за универсальность, потому что один прибор закрывает и сушку, и укладку",
        detail_summary_uk="у покращеній моделі більше насадок і вона дає більше варіантів укладки без окремих приладів",
        detail_summary_ru="в улучшенной модели больше насадок и она дает больше вариантов укладки без отдельных приборов",
    ),
    ProductProfile(
        category="tonometer",
        keywords=("тонометр", "давлен", "pressure"),
        improved_benefits_uk="зручніший для постійного домашнього контролю, простіший у використанні і краще читається",
        improved_benefits_ru="удобнее для постоянного домашнего контроля, проще в использовании и лучше читается",
        price_reassurance_uk="доплата тут за комфорт щоденного користування, особливо якщо міряти тиск регулярно",
        price_reassurance_ru="доплата здесь за комфорт ежедневного использования, особенно если измерять давление регулярно",
        detail_summary_uk="покращена модель простіша у користуванні вдома і комфортніша для регулярних вимірювань",
        detail_summary_ru="улучшенная модель проще в использовании дома и комфортнее для регулярных измерений",
    ),
    ProductProfile(
        category="vacuum",
        keywords=("пилосос", "пылесос", "vacuum"),
        improved_benefits_uk="зручніший для щоденного прибирання, має практичніший формат і більше насадок",
        improved_benefits_ru="удобнее для ежедневной уборки, имеет более практичный формат и больше насадок",
        price_reassurance_uk="різниця в ціні тут невелика, зате користуватися ним по дому реально зручніше",
        price_reassurance_ru="разница в цене здесь небольшая, зато пользоваться им по дому реально удобнее",
        detail_summary_uk="покращений варіант практичніший у квартирі чи будинку, особливо коли прибираєте часто",
        detail_summary_ru="улучшенный вариант практичнее в квартире или доме, особенно если убираться часто",
    ),
    ProductProfile(
        category="grill",
        keywords=("гриль", "grill"),
        improved_benefits_uk="потужніший, стабільніше готує і краще підходить для частого користування",
        improved_benefits_ru="мощнее, стабильнее готовит и лучше подходит для частого использования",
        price_reassurance_uk="тут доплата за потужність і більш впевнену роботу, якщо плануєте користуватися не один раз",
        price_reassurance_ru="тут доплата за мощность и более уверенную работу, если планируете пользоваться не один раз",
        detail_summary_uk="покращена модель швидше прогрівається і комфортніша для м'яса, овочів та сендвічів",
        detail_summary_ru="улучшенная модель быстрее прогревается и комфортнее для мяса, овощей и сэндвичей",
    ),
    ProductProfile(
        category="gas_stove",
        keywords=("плита", "плитка", "газова", "газовая", "stove"),
        improved_benefits_uk="практичніша як резервний варіант, зручніша в користуванні і краще підходить для дачі чи поїздок",
        improved_benefits_ru="практичнее как резервный вариант, удобнее в использовании и лучше подходит для дачи или поездок",
        price_reassurance_uk="тут сенс у тому, що покращений варіант комфортніший, якщо плита потрібна не на один раз",
        price_reassurance_ru="тут смысл в том, что улучшенный вариант комфортнее, если плита нужна не на один раз",
        detail_summary_uk="покращена плита зручніша для реального використання, а не просто як разовий дешевий варіант",
        detail_summary_ru="улучшенная плита удобнее для реального использования, а не просто как разовый дешевый вариант",
    ),
    ProductProfile(
        category="hair_dryer",
        keywords=("фен", "dryer", "air style"),
        improved_benefits_uk="потужніший, швидше сушить волосся і краще підходить для регулярної укладки",
        improved_benefits_ru="мощнее, быстрее сушит волосы и лучше подходит для регулярной укладки",
        price_reassurance_uk="доплата тут за швидкість сушіння і комфорт, якщо користуватися феном регулярно",
        price_reassurance_ru="доплата здесь за скорость сушки и комфорт, если пользоваться феном регулярно",
        detail_summary_uk="покращений фен відчутно зручніший по швидкості сушіння і по самій укладці",
        detail_summary_ru="улучшенный фен ощутимо удобнее по скорости сушки и по самой укладке",
    ),
)


REAL_PHRASE_BANK = {
    "uk": {
        "opening": [
            "Доброго дня, це інтернет-магазин щодо вашого замовлення на {product_name}. Вам зараз зручно хвилинку?",
            "Доброго дня. Телефоную по вашому замовленню на {product_name}. Зараз зручно коротко уточнити?",
            "Доброго дня, це інтернет-магазин. Підкажіть, будь ласка, можете зараз коротко підтвердити замовлення на {product_name}?",
            "Доброго дня. Це інтернет-магазин по замовленню на {product_name}. Вам зручно зараз кілька секунд?",
        ],
        "reassure_customer": [
            "Розумію. Там буквально хвилина: швидко уточню замовлення і все.",
            "Добре, тоді зовсім коротко: підтвердимо замовлення і я вас не затримую.",
            "Зрозуміла. Давайте стисло: уточню замовлення і відпущу вас.",
        ],
        "confirm_order": [
            "Добре, дякую. Тоді коротко по доставці: Нова пошта чи Укрпошта{delivery_suffix}?",
            "Чудово. Далі коротко по доставці: вам зручніше Нова пошта чи Укрпошта{delivery_suffix}?",
            "Домовились. Ще буквально коротко по доставці: Нова пошта чи Укрпошта{delivery_suffix}?",
            "Добре, тоді одразу коротко уточню доставку{delivery_suffix}: Нова пошта чи Укрпошта?",
        ],
        "delivery_reminder": [
            "Добре. Куди вам зручніше відправити{city_suffix}: Новою поштою чи Укрпоштою?",
            "Підкажіть, будь ласка, по доставці{city_suffix}: Нова пошта чи Укрпошта?",
            "Ще уточню доставку{city_suffix}: вам зручніше Нова пошта чи Укрпошта?",
        ],
        "delivery_options": [
            "Можу відправити Новою поштою або Укрпоштою{city_suffix}. Як вам зручніше?",
            "По доставці є два варіанти{city_suffix}: Нова пошта або Укрпошта. Що оберемо?",
            "Підкажіть, будь ласка, що вам зручніше{city_suffix}: Нова пошта чи Укрпошта?",
        ],
        "review_delivery_details": [
            "Звірю доставку: {method_text}{summary}. Все правильно?",
            "Перевіряю: {method_text}{summary}. Якщо все вірно, скажіть, будь ласка, так.",
            "Поки записала так: {method_text}{summary}. Підтверджуєте?",
        ],
        "review_delivery_uncertain": [
            "Почула поки так: {method_text}{summary}. Якщо не так, {correction_prompt}",
            "Попередньо записала так: {method_text}{summary}. Якщо щось не те, {correction_prompt}",
        ],
        "offer_upsell": [
            "До речі, є ще {improved_name}: він {improved_desc}, і {price_delta_phrase}.",
            "Можу ще коротко підказати по покращеній версії {improved_name}: вона {improved_desc}, а {price_delta_phrase}.",
            "Якщо хочете, одразу скажу по кращій версії: {improved_name} {improved_desc}, і {price_delta_phrase}.",
        ],
        "explain_upsell": [
            "Є ще {improved_name}: він {improved_desc}, {price_delta_phrase}. Цікавий такий варіант?",
            "Можу коротко підказати ще кращу версію: {improved_name}, вона {improved_desc}, {price_delta_phrase}. Розказати?",
            "Якщо хочете, є ще {improved_name}: {improved_desc}, {price_delta_phrase}. Додаємо чи ні?",
        ],
        "safe_upsell_no_details": [
            "До речі, є ще {improved_name}: це оновлена версія, але точних відмінностей зараз у картці не бачу. {price_delta_phrase_capitalized}.",
            "Можу ще запропонувати {improved_name}: це оновлена версія, деталей у картці зараз небагато, але {price_delta_phrase}.",
        ],
        "confirm_delivery_with_upsell": [
            "Добре, доставку записала {delivery_text}{delivery_summary}. Є ще {improved_name}: це покращена версія, вона {improved_desc}, {price_delta_phrase}. Якщо хочете — заміню замовлення. Показати коротко?",
            "Чудово, доставку зафіксувала {delivery_text}{delivery_summary}. Ще можу запропонувати {improved_name}: це покращена версія, вона {improved_desc}, {price_delta_phrase}. Якщо хочете — заміню замовлення. Цікавить?",
            "Все, по доставці записала {delivery_text}{delivery_summary}. Є ще {improved_name}: це покращена версія, вона {improved_desc}, {price_delta_phrase}. Якщо хочете — заміню замовлення. Цікаво коротко?",
        ],
        "confirm_delivery_no_details": [
            "Добре, доставку записала {delivery_text}{delivery_summary}. Ще підкажу: є {improved_name}, це оновлена версія. {price_delta_phrase_capitalized}. Показати коротко?",
            "Все, доставку зафіксувала {delivery_text}{delivery_summary}. Також є {improved_name}, це оновлена версія. {price_delta_phrase_capitalized}. Цікавить коротко?",
        ],
        "upsell_decision_question": [
            "Коротко підказати по ньому чи лишаємо ваш варіант?",
            "Додаємо його чи залишаємо базову модель?",
            "Цікавить краща версія чи фіксуємо ваш варіант?",
        ],
        "accept_upsell": [
            "Добре, тоді ставлю вам {improved_name}. Завтра передамо на відправку. Гарного дня.",
            "Чудово, тоді в замовленні буде {improved_name}. Завтра передамо на відправку. Дякую.",
            "Домовились, фіксую {improved_name}. Відправка завтра. Гарного дня.",
        ],
        "close_without_upsell": [
            "Добре, тоді залишаємо ваш варіант. Завтра передамо на відправку. Гарного дня.",
            "Домовились, фіксую базову модель. Відправка завтра. Дякую вам.",
            "Зрозуміла, тоді лишаємо все без змін. Очікуйте повідомлення по відправці. Гарного дня.",
        ],
        "objection_price": [
            "Розумію вас. Якщо питання саме в ціні, то тут доплата йде за те, що {improved_name} {improved_desc}.",
            "Так, розумію. Просто {improved_name} по якості кращий, і по ньому зазвичай нема скарг чи повернень.",
            "Якщо у вас питання по вартості, можу коротко підказати: різниця тут саме за якість і зручність у користуванні.",
        ],
        "objection_need_time": [
            "Добре, без проблем. Я тоді просто коротко зафіксую: {improved_name} - це варіант, де {improved_desc}.",
            "Звісно, можете подумати. Я лише підказала варіант, який кращий по якості і службі.",
        ],
        "objection_need_details": [
            "Коротко різниця така: {improved_name} {improved_desc}. Тобто він просто надійніший і практичніший.",
            "Основний плюс у тому, що {improved_name} {improved_desc}. Через це його і беруть частіше.",
        ],
        "objection_not_needed": [
            "Добре, не наполягаю. Тоді залишаємо ваш варіант без змін.",
            "Зрозуміла вас. Тоді фіксую основну модель, без заміни.",
        ],
    },
    "ru": {
        "opening": [
            "Добрый день, это интернет-магазин по вашему заказу на {product_name}. Вам сейчас удобно минутку?",
            "Добрый день. Звоню по вашему заказу на {product_name}. Сейчас удобно коротко уточнить?",
            "Добрый день, это интернет-магазин. Подскажите, пожалуйста, можете сейчас коротко подтвердить заказ на {product_name}?",
        ],
        "reassure_customer": [
            "Понимаю. Там буквально минута: быстро уточню заказ и всё.",
            "Хорошо, тогда совсем коротко: подтверждаем заказ и я вас не задерживаю.",
            "Поняла. Давайте быстро уточню заказ и сразу отпущу вас.",
        ],
        "confirm_order": [
            "Хорошо, спасибо. Тогда коротко по доставке: Новой почтой или Укрпочтой{delivery_suffix}?",
            "Отлично. Дальше коротко по доставке: вам удобнее Новой почтой или Укрпочтой{delivery_suffix}?",
            "Договорились. Ещё буквально коротко по доставке: Новой почтой или Укрпочтой{delivery_suffix}?",
        ],
        "delivery_reminder": [
            "Хорошо. Куда вам удобнее отправить{city_suffix}: Новой почтой или Укрпочтой?",
            "Подскажите, пожалуйста, по доставке{city_suffix}: Новой почтой или Укрпочтой?",
            "Ещё уточню доставку{city_suffix}: вам удобнее Новой почтой или Укрпочтой?",
        ],
        "delivery_options": [
            "Могу отправить Новой почтой или Укрпочтой{city_suffix}. Как вам удобнее?",
            "По доставке есть два варианта{city_suffix}: Новой почтой или Укрпочтой. Что выбираем?",
            "Подскажите, пожалуйста, что вам удобнее{city_suffix}: Новой почтой или Укрпочтой?",
        ],
        "review_delivery_details": [
            "Сверю доставку: {method_text}{summary}. Всё правильно?",
            "Проверяю: {method_text}{summary}. Если всё верно, скажите, пожалуйста, да.",
            "Пока записала так: {method_text}{summary}. Подтверждаете?",
        ],
        "review_delivery_uncertain": [
            "Пока услышала так: {method_text}{summary}. Если не так, {correction_prompt}",
            "Предварительно записала так: {method_text}{summary}. Если что-то не то, {correction_prompt}",
        ],
        "offer_upsell": [
            "Кстати, есть ещё {improved_name}: он {improved_desc}, и {price_delta_phrase}.",
            "Могу ещё коротко подсказать по улучшенной версии {improved_name}: она {improved_desc}, а {price_delta_phrase}.",
            "Если хотите, сразу скажу по лучшей версии: {improved_name} {improved_desc}, и {price_delta_phrase}.",
        ],
        "explain_upsell": [
            "Есть ещё {improved_name}: он {improved_desc}, {price_delta_phrase}. Интересен такой вариант?",
            "Могу коротко подсказать ещё лучшую версию: {improved_name}, она {improved_desc}, {price_delta_phrase}. Рассказать?",
            "Если хотите, есть ещё {improved_name}: {improved_desc}, {price_delta_phrase}. Добавляем или нет?",
        ],
        "safe_upsell_no_details": [
            "Кстати, есть ещё {improved_name}: это обновлённая версия, но точных отличий сейчас в карточке не вижу. {price_delta_phrase_capitalized}.",
            "Могу ещё предложить {improved_name}: это обновлённая версия, деталей в карточке сейчас немного, но {price_delta_phrase}.",
        ],
        "confirm_delivery_with_upsell": [
            "Хорошо, доставку записала {delivery_text}{delivery_summary}. Ещё есть {improved_name}: он {improved_desc}, {price_delta_phrase}. Показать коротко?",
            "Отлично, доставку зафиксировала {delivery_text}{delivery_summary}. Ещё могу предложить {improved_name}: он {improved_desc}, {price_delta_phrase}. Интересно?",
            "Всё, по доставке записала {delivery_text}{delivery_summary}. Есть ещё {improved_name}: {improved_desc}, {price_delta_phrase}. Интересно коротко?",
        ],
        "confirm_delivery_no_details": [
            "Хорошо, доставку записала {delivery_text}{delivery_summary}. Ещё подскажу: есть {improved_name}, это обновлённая версия. {price_delta_phrase_capitalized}. Показать коротко?",
            "Всё, доставку зафиксировала {delivery_text}{delivery_summary}. Также есть {improved_name}, это обновлённая версия. {price_delta_phrase_capitalized}. Интересно коротко?",
        ],
        "upsell_decision_question": [
            "Коротко подсказать по нему или оставляем ваш вариант?",
            "Добавляем его или оставляем базовую модель?",
            "Интересует лучшая версия или фиксируем ваш вариант?",
        ],
        "accept_upsell": [
            "Хорошо, тогда ставлю вам {improved_name}. Завтра передадим на отправку. Хорошего дня.",
            "Отлично, тогда в заказе будет {improved_name}. Завтра передадим на отправку. Спасибо.",
            "Договорились, фиксирую {improved_name}. Отправка завтра. Хорошего дня.",
        ],
        "close_without_upsell": [
            "Хорошо, тогда оставляем ваш вариант. Завтра передадим на отправку. Хорошего дня.",
            "Договорились, фиксирую базовую модель. Отправка завтра. Спасибо вам.",
            "Поняла, тогда оставляем всё без изменений. Ожидайте сообщение по отправке. Хорошего дня.",
        ],
        "objection_price": [
            "Понимаю вас. Если вопрос именно в цене, то доплата здесь идёт за то, что {improved_name} {improved_desc}.",
            "Да, понимаю. Просто {improved_name} по качеству лучше, и по нему обычно нет жалоб или возвратов.",
        ],
        "objection_need_time": [
            "Хорошо, без проблем. Я тогда просто коротко зафиксирую: {improved_name} - это вариант, где {improved_desc}.",
            "Конечно, можете подумать. Я просто подсказала вариант, который лучше по качеству и сроку службы.",
        ],
        "objection_need_details": [
            "Коротко разница такая: {improved_name} {improved_desc}. То есть он просто надёжнее и практичнее.",
            "Основной плюс в том, что {improved_name} {improved_desc}. Поэтому его и берут чаще.",
        ],
        "objection_not_needed": [
            "Хорошо, не настаиваю. Тогда оставляем ваш вариант без изменений.",
            "Поняла вас. Тогда фиксирую основную модель без замены.",
        ],
    },
}


def pick_phrase(language: str, bucket: str, seed: str, **kwargs: str) -> str:
    phrases = REAL_PHRASE_BANK.get(language, REAL_PHRASE_BANK["uk"]).get(bucket, [])
    if not phrases:
        return ""
    phrase = phrases[_stable_index(seed, len(phrases))]
    return phrase.format(**kwargs)


def get_style_notes(language: str) -> list[str]:
    return REAL_CALL_STYLE_NOTES_RU if language == "ru" else REAL_CALL_STYLE_NOTES_UK


def detect_product_profile(product_name: str, improved_name: str = "") -> ProductProfile | None:
    haystack = f"{product_name} {improved_name}".lower()
    for profile in PRODUCT_PROFILES:
        if any(keyword in haystack for keyword in profile.keywords):
            return profile
    return None


def get_product_benefit_text(language: str, product_name: str, improved_name: str, fallback: str) -> str:
    profile = detect_product_profile(product_name, improved_name)
    if not profile:
        return fallback
    return profile.improved_benefits_ru if language == "ru" else profile.improved_benefits_uk


def get_product_price_reassurance(language: str, product_name: str, improved_name: str, fallback: str) -> str:
    profile = detect_product_profile(product_name, improved_name)
    if not profile:
        return fallback
    return profile.price_reassurance_ru if language == "ru" else profile.price_reassurance_uk


def get_product_detail_summary(language: str, product_name: str, improved_name: str, fallback: str) -> str:
    profile = detect_product_profile(product_name, improved_name)
    if not profile:
        return fallback
    return profile.detail_summary_ru if language == "ru" else profile.detail_summary_uk


def _stable_index(seed: str, count: int) -> int:
    digest = sha1(seed.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % count
