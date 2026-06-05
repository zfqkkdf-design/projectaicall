# Downstream Offline Acceptance

Дата: 2026-05-25
Роль: Разработчик 4
Область ownership: downstream flow после подтверждённого `delivery_capture`

## Scope

Проверяем офлайн/replay только хвост после того, как доставка уже поймана:

- `review_delivery_details`
- `confirm_delivery`
- `upsell`
- `closing`
- `goodbye`

Live-звонки в этот acceptance не входят.

## Что Прогнано

### 1. Deterministic replay по golden базе

Команда:

```bash
./.venv/bin/python eval_runner.py --dataset golden --mode deterministic
```

Итог:

- `52 passed / 5 failed / 57 total`
- `upsell.intent_hit = 11/11`
- `closing.intent_hit = 3/3`
- `full_call.intent_hit = 5/5`
- артефакт: `eval_golden_report.json`

### 2. Deterministic replay по confusion/control базе

Команда:

```bash
./.venv/bin/python eval_runner.py --dataset confusion --mode deterministic
```

Итог:

- `50 passed / 0 failed / 50 total`
- `delivery_confirmation.intent_hit = 4/4`
- `delivery_confirmation.confirmation_pass = 4/4`
- артефакт: `eval_confusion_report.json`

### 3. Unit acceptance по downstream хвосту

Команда:

```bash
./.venv/bin/python -m unittest \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_delivery_stage_completes_as_business_step_for_nova_poshta \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_delivery_stage_completes_as_business_step_for_ukrposhta_address \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_confirm_delivery_immediately_offers_improved_version \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_accept_upsell_after_confirm_delivery_closes_from_upsell_stage \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_accept_upsell_with_try_it_phrase_closes_from_upsell_stage \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_reject_upsell_after_confirm_delivery_closes_from_upsell_stage \
  tests.test_dialogue_smoke.DialogueSmokeTests.test_upsell_question_after_confirm_delivery_keeps_upsell_stage \
  -v
```

Итог:

- `7/7 OK`

### 4. Session-level offline replay через SIP bridge service

Команда:

```bash
./.venv/bin/python -m unittest \
  tests.test_binotel_sip_bridge_service.BinotelSipBridgeServiceTests.test_continue_session_full_path_survives_openai_quota_errors \
  tests.test_binotel_sip_bridge_service.BinotelSipBridgeServiceTests.test_continue_session_full_path_with_llm_provider_none \
  -v
```

Итог:

- `2/2 OK`
- downstream path проходит даже при quota-error на LLM за счёт template/rule fallback

## Матрица

| Segment | Статус | Доказательство |
| --- | --- | --- |
| `review_delivery_details` после `delivery_capture` | Стабильно проходит | `golden-002`, `004`, `025`, `027`, `032`; `confusion-003`, `017`, `029`, `050`; smoke и bridge tests |
| `confirm_delivery` после review | Стабильно проходит | `golden-006`, `039`; smoke `confirm_delivery:*`; bridge full-path tests |
| Переход `confirm_delivery -> upsell` | Стабильно проходит | `golden-006`, `020`, `021`, `022`, `040`; smoke tests на immediate upsell offer |
| `accept_upsell -> closing` | Стабильно проходит | smoke tests на `accept_upsell` и `try it` phrase |
| `reject_upsell -> closing` | Стабильно проходит | `golden-007`, `023`, `024`, `033`, `034`, `035`; smoke tests |
| `closing -> goodbye` | Стабильно проходит в украинском типовом flow | `golden-023`, `024`, `033`, `034`, `035` дают мягкий финальный close с отправкой/накладной/благодарностью |
| Replay/control база на noisy delivery tail | Стабильно проходит | `confusion` dataset: `50/50`, включая `delivery_confirmation 4/4` |

## Что Ещё Рвётся

Оставшиеся детерминированные падения по downstream хвосту не связаны с потерей stage или слотов.

Падают только русскоязычные рендеры после входа в downstream:

- `golden-039`: после `confirm_delivery:nova_poshta` stage правильно уходит в `upsell`, но reply рендерится по-украински вместо русского
- `golden-050`: на `review_delivery_details` с русским вопросом про послеоплату stage и action правильные, но reply снова рендерится по-украински

Дополнительно есть соседние RU-render сбои до хвоста, но они не являются blocker именно после подтверждённого `delivery_capture`:

- `golden-036`
- `golden-049`

## Один Текущий Blocker

`ru_render_language_switch` в downstream хвосте.

Практически это означает:

- state progression корректная;
- `review_delivery_details`, `confirm_delivery`, `upsell`, `closing` достигаются;
- но в русскоязычном хвосте после delivery bot теряет sticky Russian и отвечает украинским текстом.

Это сейчас единственный честный blocker именно по downstream хвосту на offline/replay базе.

## Verdict

Типовой downstream flow без live-звонков подтверждён.

Подтверждено офлайн:

- `review_delivery_details`
- `confirm_delivery`
- `upsell`
- `closing`
- `goodbye`

В украинском типовом сценарии хвост проходит стабильно.

Текущий нерешённый blocker ровно один:

- `ru_render_language_switch` в русскоязычном downstream после уже успешного `delivery_capture`
