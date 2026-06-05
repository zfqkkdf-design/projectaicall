# Delivery -> Upsell Reference

Дата: 2026-05-25
Роль: Разработчик 4
Стенд: live backend `http://127.0.0.1:8002`
Provider: `anthropic`
Модель: `claude-sonnet-4-5`

## Назначение

Этот файл фиксирует reference-матрицу успешных сценариев `delivery -> upsell` на live backend `8002`.

Если Разработчик 5 поймает расхождение, сравнивать нужно сначала с этой матрицей:

1. `action`
2. `stage`
3. `delivery_confirmed / delivery_confirmation_pending`
4. `upsell_offered / upsell_accepted / upsell_declined`
5. смысл reply, а не дословную формулировку

## Базовые инварианты

- После `confirm_order` стадия обязана стать `delivery`.
- `delivery` не должен short-circuit’иться в `upsell` до `confirm_delivery:*`.
- Для `nova_poshta` путь должен быть: `review_delivery_details -> confirm_delivery:nova_poshta -> upsell`.
- Для `ukrposhta + address` путь должен быть: `ask_delivery -> review_delivery_details -> confirm_delivery:ukrposhta -> upsell`.
- Сразу после `confirm_delivery:*` должны выполняться:
  - `stage = upsell`
  - `delivery_confirmed = true`
  - `delivery_confirmation_pending = false`
  - `upsell_offered = true`
- После принятия upsell:
  - `action = accept_upsell`
  - `stage = closing`
  - `selected_variant = pro`
- После отказа от upsell:
  - `action = close_without_upsell`
  - `stage = closing`
  - `selected_variant = basic`

## Матрица

| Scenario | User turn | Expected action | Expected stage after turn | Key state |
| --- | --- | --- | --- | --- |
| `nova_accept` | `Так` | `confirm_order` | `delivery` | `delivery_confirmed=false`, `upsell_offered=false` |
| `nova_accept` | `Нова пошта, Львів, відділення 12` | `review_delivery_details` | `delivery` | `delivery_confirmation_pending=true`, `delivery_method=nova_poshta`, `delivery_city=Львів`, `delivery_branch=12` |
| `nova_accept` | `Так, все вірно` | `confirm_delivery:nova_poshta` | `upsell` | `delivery_confirmed=true`, `delivery_confirmation_pending=false`, `upsell_offered=true` |
| `nova_accept` | `Так, давайте pro` | `accept_upsell` | `closing` | `upsell_accepted=true`, `upsell_declined=false`, `selected_variant=pro` |
| `nova_reject` | `Так` | `confirm_order` | `delivery` | `delivery_confirmed=false` |
| `nova_reject` | `Нова пошта, Львів, відділення 12` | `review_delivery_details` | `delivery` | `delivery_confirmation_pending=true` |
| `nova_reject` | `Так, все вірно` | `confirm_delivery:nova_poshta` | `upsell` | `delivery_confirmed=true`, `upsell_offered=true` |
| `nova_reject` | `Ні, залишаємо базову` | `close_without_upsell` | `closing` | `upsell_accepted=false`, `upsell_declined=true`, `selected_variant=basic` |
| `ukr_accept` | `Так` | `confirm_order` | `delivery` | `delivery_confirmed=false` |
| `ukr_accept` | `Укрпошта` | `ask_delivery` | `delivery` | `delivery_method=ukrposhta`, `delivery_confirmation_pending=false` |
| `ukr_accept` | `Київ, вулиця Січових Стрільців 10` | `review_delivery_details` | `delivery` | `delivery_confirmation_pending=true`, `delivery_city=Київ`, `delivery_address=вулиця Січових Стрільців 10` |
| `ukr_accept` | `Так, все вірно` | `confirm_delivery:ukrposhta` | `upsell` | `delivery_confirmed=true`, `upsell_offered=true` |
| `ukr_accept` | `Так, давайте pro` | `accept_upsell` | `closing` | `upsell_accepted=true`, `selected_variant=pro` |
| `ukr_reject` | `Так` | `confirm_order` | `delivery` | `delivery_confirmed=false` |
| `ukr_reject` | `Укрпошта` | `ask_delivery` | `delivery` | `delivery_method=ukrposhta` |
| `ukr_reject` | `Київ, вулиця Січових Стрільців 10` | `review_delivery_details` | `delivery` | `delivery_confirmation_pending=true`, `delivery_address` заполнен |
| `ukr_reject` | `Так, все вірно` | `confirm_delivery:ukrposhta` | `upsell` | `delivery_confirmed=true`, `upsell_offered=true` |
| `ukr_reject` | `Ні, залишаємо базову` | `close_without_upsell` | `closing` | `upsell_declined=true`, `selected_variant=basic` |

## Дополнительный sanity-case

Scenario: `upsell_question`

| User turn | Expected action | Expected stage after turn | Key state |
| --- | --- | --- | --- |
| `Так` | `confirm_order` | `delivery` | `delivery_confirmed=false` |
| `Нова пошта, Львів, відділення 12` | `review_delivery_details` | `delivery` | `delivery_confirmation_pending=true` |
| `Так, все вірно` | `confirm_delivery:nova_poshta` | `upsell` | `delivery_confirmed=true`, `upsell_offered=true` |
| `А яка різниця?` | `handle_objection:need_details` | `upsell` | `delivery_confirmed=true`, `upsell_accepted=false`, `upsell_declined=false` |

## Что считать нормой в reply

- На `confirm_order` reply должен вернуть разговор к способу доставки.
- На `review_delivery_details` reply должен пересказать уже собранные delivery details и попросить подтвердить.
- На `confirm_delivery:*` reply должен:
  - зафиксировать доставку;
  - сразу предложить improved version;
  - не оставаться на `delivery`.
- На `accept_upsell` reply должен подтвердить замену на `AirStyle Pro`.
- На `close_without_upsell` reply должен оставить базовую модель без повторного возврата в `upsell`.

## Быстрый compare-playbook для Dev 5

Если поймано расхождение на `8002`, сравнивать в таком порядке:

1. Совпадает ли `llm_provider` и модель в `/health` и `.env`.
2. Совпадает ли сценарий с одной из reference-веток выше.
3. На каком именно turn впервые ушли:
   - не тот `action`;
   - не тот `stage`;
   - не тот флаг в `delivery_*` или `upsell_*`.
4. Есть ли в live log:
   - `fallback`
   - `WARNING`
   - `ERROR`
   - `Traceback`
5. Если `action` другой, но `stage` и business state совпали, сначала считать это soft-diff, а не blocker.

## Reference Verdict

На `8002` подтверждены успешные ветки:

- `nova_poshta + accept upsell`
- `nova_poshta + reject upsell`
- `ukrposhta + address + accept upsell`
- `ukrposhta + address + reject upsell`
- `upsell question keeps upsell stage`

Эта матрица является текущим reference для сравнения всех новых расхождений по `delivery -> upsell` на live backend `8002`.
