# Product Listening Check After Narrow Rollout

Дата: 2026-05-25
Owner: Разработчик 4

## Scope

Слушались только три участка:

- first reply after `Так, актуально`
- delivery prompt
- correction around `поштомат`

Разметка только по фактам:

- `dead air`
- `late response`
- `scripted wording`
- `delivery misunderstanding`

Правило тайминга:

- `dead air` = больше `15s`
- `late response` = `8-15s`

## Review Sheet

### 1. sip-gc-live-1779873069967

- first reply
  - user: `Так.`
  - reply: `Чудово. Далі коротко по доставці: вам зручніше Нова пошта чи Укрпошта?`
  - delay: `2.40s`
  - defect: none
- delivery prompt
  - user: `Нова пошта.`
  - reply: `Добре, Нова пошта зафіксувала. Підкажіть, будь ласка, місто й відділення або номер поштомата.`
  - delay: `4.04s`
  - defect: none
- correction around `поштомат`
  - user: `Одеса.`
  - reply: `Добре, Нова пошта зафіксувала (Одеса). Підкажіть, будь ласка, номер відділення або поштомата.`
  - delay: `3.41s`
  - defect: none

### 2. sip-ab-elevenlabs-001

- first reply
  - user: `Так, актуально.`
  - reply: `Чудово. Далі коротко по доставці: вам зручніше Нова пошта чи Укрпошта?`
  - delay: `8.39s`
  - defect: `late response`
- delivery prompt
  - user: `Нова пошта.`
  - reply: `Добре, Нова пошта зафіксувала. Підкажіть, будь ласка, місто й відділення або номер поштомата.`
  - delay: `3.10s`
  - defect: none
- correction around `поштомат`
  - user: `А-а-а, Київ, пошта МАТ 1010.`
  - reply: `Поки зафіксувала Нова пошта (Київ). Номер відділення не зловила, підкажіть, будь ласка, тільки номер окремо.`
  - delay: `3.44s`
  - defect: `delivery misunderstanding`
- correction follow-up
  - user: `Три тисячі десять — це поштомат.`
  - reply: `Добре, Нова пошта зафіксувала (Київ). Підкажіть, будь ласка, номер поштомата.`
  - delay: `2.98s`
  - defect: `delivery misunderstanding`
- extra repair
  - user: `90-90-50-50.`
  - reply: `Правильно зрозуміла поки так: Нова пошта (Київ). Підкажіть, будь ласка, номер поштомата. Якщо ні, підкажіть, будь ласка, місто та номер поштомата окремо`
  - delay: `3.57s`
  - defect: `scripted wording`

### 3. sip-ab-deepgram-001

- first reply
  - user: `Так.`
  - reply: `Добре, дякую. Тоді коротко по доставці: Нова пошта чи Укрпошта?`
  - delay: `2.43s`
  - defect: none
- delivery prompt
  - not reached
- correction around `поштомат`
  - not reached

### 4. sip-obs-live-manual-check-001

- first reply
  - user: `Так.`
  - reply: `Добре, підтверджую замовлення. Коротко підкажіть, будь ласка, доставка буде Нова пошта чи Укрпошта?`
  - delay: `8.41s`
  - defect: `late response`
- delivery prompt
  - user: `Укрпошта.`
  - reply: `Добре, Укрпошта зафіксувала. Підкажіть, будь ласка, повну адресу або місто й відділення.`
  - delay: `4.80s`
  - defect: none
- correction around `поштомат`
  - not applicable on this call

### 5. sip-gc-live-1779867515493

- first reply
  - user: `Так.`
  - reply: `Добре, підтверджую замовлення. Коротко підкажіть, будь ласка, доставка буде Нова пошта чи Укрпошта?`
  - delay: `7.83s`
  - defect: none
- delivery prompt
  - user: `Мало пошта.`
  - reply: `Добре, Нова пошта зафіксувала. Підкажіть, будь ласка, місто й відділення або номер поштомата.`
  - delay: `9.23s`
  - defect: `late response`
- correction around `поштомат`
  - user: `Сергіївка, друге відділення.`
  - reply: `Добре, Нова пошта зафіксувала (відділення 2). Підкажіть, будь ласка, місто.`
  - delay: `6.00s`
  - defect: `delivery misunderstanding`
- correction follow-up
  - user: `Сергіївна.`
  - reply: `Добре, Нова пошта зафіксувала (відділення 2). Підкажіть, будь ласка, місто.`
  - delay: `6.35s`
  - defect: `delivery misunderstanding`

## Acceptance Verdict

### 1. Ослабла ли жалоба на "огромные паузы" хотя бы на первом ответе

Да, частично.

По reviewed set первый ответ теперь:

- `2.40s`
- `8.39s`
- `2.43s`
- `8.41s`
- `7.83s`

В этом наборе нет first-reply пауз уровня старых `20s+`, поэтому customer complaint по первому ответу действительно ослабла.

### 2. Не стало ли хуже по delivery usability

Нет, это acceptance пока не выполняется.

В reviewed set есть повторяющийся pattern:

- бот неустойчиво различает `поштомат` и `відділення`
- бот преждевременно фиксирует `відділення 2`
- бот уходит в repair around `номер` вместо надёжного capture `поштомат`

То есть latency на первом ответе улучшилась, но delivery usability по correction around `поштомат` остаётся хрупкой и местами хуже ожидаемого.

## Short Verdict

- first reply: лучше по паузам, без `20s+ dead air` в reviewed set
- delivery prompt: в целом быстрый и usable
- correction around `поштомат`: остаётся главным product-risk из-за `delivery misunderstanding`
