# Acceptance Report

Дата: 2026-05-25
Роль: Разработчик 5
Область ownership: end-to-end acceptance и единый продуктовый verdict

## Verdict

NO-GO

## Что проверено

1. Deterministic text regression:
   - Команда: `./.venv/bin/python eval_runner.py --dataset golden --mode deterministic`
   - Результат: `56 passed / 1 failed / 57 total`
2. Полный happy-path сценарий полного звонка:
   - Сценарий соответствует `golden-008`
   - Маршрут: подтверждение заказа -> сбор доставки -> upsell улучшенной версии -> отказ от upsell -> логическое завершение звонка
3. Backend readiness:
   - `GET /health`
   - `GET /api/binotel/status`
   - `GET /api/binotel/sip-runtime-config`
4. Реальный backend e2e path через HTTP API:
   - `POST /api/conversation/start`
   - `POST /api/conversation/reply`

## Где прошли

- Backend health:
  - `/health` вернул `status=ok`
  - `/api/binotel/status` вернул `sip_ready=true`
  - `/api/binotel/sip-runtime-config` вернул `ready=true`
- Product full-call в deterministic режиме прошёл полностью:
  - `confirm_order`
  - `review_delivery_details`
  - `confirm_delivery:nova_poshta`
  - `explain_upsell`
  - `close_without_upsell`
- Финальное состояние full-call корректное:
  - заказ подтверждён
  - доставка подтверждена
  - upsell отклонён
  - выбран `basic`
  - стадия завершилась в `closing`
- Stage breakdown в `eval_golden_report.json` для `full_call`:
  - `intent_hit = 5/5 (100%)`

## Где упали

- Общий golden regression не полностью зелёный:
  - упал `golden-005`
  - класс сбоя: `ru_render_language_switch`
  - симптом: после уточнения товара бот ушёл в `clarify_order` вместо `explain_product`
- Критический реальный e2e через backend API не проходит:
  - `POST /api/conversation/start` проходит
  - первый `POST /api/conversation/reply` на сообщении `Так, актуально` зависает/падает по live OpenAI path
  - в server log зафиксирован `openai.RateLimitError: 429 insufficient_quota`

## Один корневой блокер

Боевой backend path зависит от live OpenAI без гарантированного graceful fallback при недоступности или исчерпанной квоте.

Практический эффект:

- offline/deterministic acceptance показывает, что продуктовая логика сценария в целом собрана;
- но реальный end-to-end путь через рабочий backend не является надёжно проходимым;
- значит честный продуктовый verdict сейчас не может быть `GO`.

## Доказательства

- `eval_golden_report.json`:
  - `summary.failed = 1`
  - `stage_breakdown.full_call.intent_hit = 5/5`
- Реальный backend readiness:
  - `/health -> ok`
  - `/api/binotel/status -> sip_ready=true`
  - `/api/binotel/sip-runtime-config -> ready=true`
- Реальный backend failure:
  - `POST /api/conversation/reply` приводит к `openai.RateLimitError: 429 insufficient_quota`

## Итоговая продуктовая оценка

- Логика полного сценария подтверждена в deterministic acceptance.
- Боевой backend e2e на текущем стенде не подтверждён.
- Один корневой блокер определён: live OpenAI dependency без надёжного деградационного пути.
- Финальный verdict: NO-GO.
