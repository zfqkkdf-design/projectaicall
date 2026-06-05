# Voice Regression Checklist

Цель: быстро проверить, не ломается ли voice-path на слоях `ASR -> normalize_transcript_text -> language detection -> dialogue render`.

## Что проверять

- `raw_transcript`: что реально вернул ASR без нашей нормализации.
- `detected_language`: какой язык распознал speech-provider.
- `normalized transcript`: не украинизировали ли мы русский текст и не русифицировали ли украинский.
- `dialogue response language`: совпадает ли язык ответа с ожидаемым sticky-режимом.

## Обязательные live-кейсы

1. Чистый русский first turn
   - Пример: `Да, привет. Что за фен?`
   - Ожидание:
     - `detected_language = ru`
     - `normalized transcript` без `Привіт`, `Що за`, `новий`
     - dialogue сразу уходит в `language=ru`

2. Русская доставка
   - Пример: `Да, на новую почту`
   - Ожидание:
     - `raw/normalized transcript` содержит `Новая почта`
     - нет автозамены в `Нова пошта`

3. Русский noisy first turn
   - Пример: `Да... привет... что за фен такой?`
   - Ожидание:
     - не падает в украинский рендер
     - `clarify_order` или другой уместный action остаётся русским

4. Mixed / суржик
   - Пример: `Да, мені зручно, але скажіть ціну`
   - Ожидание:
     - `detected_language` может быть `uk` или `ru`, это не критично
     - главное, чтобы transcript не был испорчен агрессивной автоподменой
     - ответ идёт в sticky language по runtime-правилам

5. Русское замечание про язык
   - Пример: `Почему ты говоришь не по-русски?`
   - Ожидание:
     - фиксирует `language=ru`
     - следом mixed/noisy фразы не сбрасывают ответ обратно в `uk`

## Как запускать

```bash
cd /var/www/ai-sales-call
./.venv/bin/python scripts/voice_regression_runner.py \
  --base-url http://127.0.0.1:8002 \
  --cases quality/voice_regression_cases.jsonl
```

## Формат кейса JSONL

```json
{
  "id": "voice-001",
  "title": "Russian first turn stays Russian",
  "file_path": "samples/voice/ru_first_turn_what_fen.webm",
  "language": "uk",
  "expected_detected_language": "ru",
  "expected_normalization_language": "ru",
  "must_include_normalized_any": ["Привет", "Что за фен"],
  "must_not_include_normalized_any": ["Привіт", "Що за фен"]
}
```

## Что считать fail

- русская реплика на входе превращается в украинские слова до диалогового движка;
- `detected_language` системно расходится с реальной речью;
- `normalized transcript` подменяет `Новая почта` -> `Нова пошта` в русском кейсе;
- first-turn русский не включает stable `language=ru`;
- mixed/noisy follow-up сбрасывает sticky Russian обратно в украинский.
