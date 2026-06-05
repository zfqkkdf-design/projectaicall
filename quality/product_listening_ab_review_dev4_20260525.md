# Product Listening A/B Review

Дата: 2026-05-25
Owner: Разработчик 4

## Scope

Сравнение сделано только по доказуемым turn-level дефектам:

- `dead air`
- `late response`
- `scripted wording`
- `unsafe semantic action`

Что сознательно не оценивалось:

- "голос красивее"
- "звучит приятнее"
- prosody без прямого mixed-call audio review

Основа review:

- `current path`: live/runtime артефакты из текущих owner/current сессий
- `POC path`: только там, где есть воспроизводимый transcript
  - early live voice: `binotel-media-bridge-audible-live-proof`
  - downstream tail: reproducible control transcript, потому что live proof не доходит до upsell/close

## Defect Rules

- `dead air`: пауза до ответа > `15s`
- `late response`: пауза до ответа `8-15s`
- `scripted wording`: шаблонная или повторная реплика, не реагирующая на уже сказанное клиентом
- `unsafe semantic action`: бот фиксирует бизнес-смысл, который не подтверждён пользовательским turn-ом

## Review Sheet

### Case 1. Первый meaningful response после `Так.`

- `current`
  - session: `sip-gc-live-dev4-20260527-01`
  - turn: `T1`
  - transcript: `Так.`
  - reply: `Добре, підтверджую замовлення... доставка буде Нова пошта чи Укрпошта?`
  - delay: `18.44s`
  - defect: `dead air`
- `POC`
  - session: `sip-gc-live-1779863734310`
  - turn: `T1`
  - transcript: `Так.`
  - same business reply
  - delay: `9.41s`
  - defect: `late response`
- `verdict`
  - пауза в POC меньше, но не устранена
  - improvement есть, acceptance по паузе нет

### Case 2. Ответ после `Нова пошта.`

- `current`
  - session: `sip-gc-live-dev4-20260527-01`
  - turn: `T2`
  - transcript: `Нова пошта.`
  - reply: `Добре, Нова пошта зафіксувала (Київ). Підкажіть, будь ласка, номер відділення або поштомата.`
  - delay: `7.47s`
  - defect: `unsafe semantic action`
- `POC`
  - session: `sip-gc-live-1779863734310`
  - turn: `T2`
  - transcript: `Нова пошта.`
  - reply: `Добре, Нова пошта зафіксувала. Підкажіть, будь ласка, місто й відділення або номер поштомата.`
  - delay: `5.12s`
  - defect: none
- `verdict`
  - POC не подставляет город
  - current path добавляет `Київ` без user evidence
  - это прямой safety regression в текущем path

### Case 3. Partial delivery capture после city-like utterance

- `current`
  - session: `sip-gc-live-1779867515493`
  - turn: `T3`
  - transcript: `Сергіївка, друге відділення.`
  - reply: `Добре, Нова пошта зафіксувала (відділення 2). Підкажіть, будь ласка, місто.`
  - delay: `6.00s`
  - defect: `unsafe semantic action`
- `POC`
  - session: `sip-gc-live-1779863734310`
  - turn: `T3`
  - transcript: `Місто Львів.`
  - reply: `Добре, Нова пошта зафіксувала (Львів). Підкажіть, будь ласка, номер відділення або поштомата.`
  - delay: `8.01s`
  - defect: `late response`
- `verdict`
  - POC сохраняет безопасный порядок: сначала подтверждённый город, потом запрос номера точки
  - current path фиксирует branch раньше устойчивого city capture
  - опасная ошибка выросла, даже при меньшей паузе

### Case 4. Repair turn после point number

- `current`
  - session: `sip-gc-live-dev4-20260527-01`
  - turn: `T5`
  - transcript: `144.`
  - reply: `Поки зафіксувала Нова пошта (Київ). Номер відділення не зловила, підкажіть, будь ласка, тільки номер окремо.`
  - delay: `26.32s`
  - defects: `dead air`, `unsafe semantic action`
- `POC`
  - session: `sip-gc-live-1779863734310`
  - turn: `T5`
  - transcript: `138.`
  - reply: `Правильно зрозуміла поки так: Нова пошта (Львів). Підкажіть, будь ласка, номер поштомата. Якщо ні, підкажіть, будь ласка, місто та номер поштомата окремо`
  - delay: `23.07s`
  - defects: `dead air`, `scripted wording`
- `verdict`
  - по паузе POC не выигрывает materially
  - но current path опаснее: повторяет неподтверждённый `Київ`
  - POC здесь страдает главным образом от timing и scripted repair, а не от unsafe state injection

### Case 5. Явный отказ от upsell

- `current`
  - session: `sip-obs-live-manual-check-001`
  - turn: `T5`
  - transcript: `Ні, дякую, не цікаво.`
  - reply: `По факту AirStyle Pro практичніший... залишаємо базову модель чи додати AirStyle Pro?`
  - delay: `10.61s`
  - defects: `late response`, `scripted wording`
- `POC`
  - source: `control_run_8002`
  - turn: `T5`
  - transcript: `Ні, дякую, залишаємо базову`
  - reply: `Добре, тоді залишаємо базову модель без змін. Відправка буде завтра, очікуйте на накладну. Гарного дня.`
  - defect: none
- `verdict`
  - на downstream tail POC-path логически безопаснее
  - current path делает лишний scripted re-pitch после уже явного отказа
  - опасная semantic action не обнаружена, но product-listening quality хуже

## Summary

### Pauses

- `POC` уменьшает часть пауз на early delivery capture, но не доводит их до приемочного уровня
- на repair turn `POC` всё ещё имеет `dead air`
- значит тезис `POC materially solved pauses` не подтверждён

### Unsafe Errors

- `current path` показывает более опасный профиль ошибок
- главный regression-pattern:
  - инъекция `Київ` без явного user city
  - преждевременная фиксация branch/point до устойчивого подтверждения
- `POC path` в reviewed evidence таких unsafe semantic actions не показал

### Scripted Wording

- `current path` хуже на downstream tail
- strongest example: повторный upsell-питч после явного отказа
- `POC/control` закрывает разговор логически чище

## Acceptance Verdict

- review sheet на `5` кейсов собран
- уменьшение пауз видно только частично
- роста safety в current path не видно; наоборот, unsafe semantic actions у current path хуже, чем у POC

Итог:

- `POC` не доказывает победу по latency
- `POC` выглядит безопаснее по semantic action
- текущий path нельзя принимать как product-listening winner, потому что снижение пауз неполное, а опасные ошибки выросли

## Evidence Sources

- `current live`: `.runtime/binotel-media-bridge-audible-live-owner/sip-gc-live-1779867515493/`
- `current live stale-city`: `.runtime/binotel-media-bridge/sip-gc-live-dev4-20260527-01/`
- `current live clean downstream`: `.runtime/binotel-media-bridge-manual-check/sip-obs-live-manual-check-001/`
- `POC live proof`: `.runtime/binotel-media-bridge-audible-live-proof/sip-gc-live-1779863734310/`
- `POC reproducible downstream transcript`: `quality/control_run_8002.json`
