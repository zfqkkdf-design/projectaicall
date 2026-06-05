# Release Memo: Narrow Rollout Verdict

Дата: 2026-05-25
Owner: Разработчик 5
Статус решения: pilot-only

## Основание verdict

- только свежий latency report;
- только свежий controlled live-proof delivery;
- только свежий listening review.

## Что уже закрыто

- `first reply` уже проходит как функциональный этап:
  - `fast_voice_latency_report_rollout.json` показывает `successful_case_count = 3/3` на `controlled_live_fresh`;
  - все свежие controlled live cases дают корректный `actual_action = confirm_order`;
  - `no_false_actions = true`.
- `delivery` как business-flow уже зелёный:
  - `release_gate_final_8002_report.json` проходит `review_delivery_details`;
  - свежий controlled live-proof больше не даёт основания держать старый красный вывод "delivery broken".
- `confirm_delivery -> upsell -> closing` тоже уже зелёные по свежему backend/live-proof:
  - `release_gate_final_8002_report.json` проходит `confirm_delivery:nova_poshta -> explain_upsell -> close_without_upsell`;
  - финальный state в том же отчёте: `stage = closing`, `delivery_confirmed = true`, `upsell_declined = true`.

## Что остаётся blocker-ом

- Не delivery flow как таковой.
- Текущий blocker: `voice usability` ещё не закрыт как release-level acceptance.
- Свежий `product_listening_rollout_check_dev4_20260525.md` подтверждает:
  - first reply стал лучше и без старых `20s+ dead air`;
  - delivery prompt в целом usable;
  - но reviewed set всё ещё содержит `late response` и `delivery misunderstanding` на живых пользовательских формулировках вокруг `поштомат` / `відділення`.
- Значит business-flow уже проходит, но продуктовая слышимость и устойчивость восприятия речи ещё не доказаны достаточно чисто для `GO`.

## Финальная матрица

- `first reply`: `PASS`
  - опора: `fast_voice_latency_report_rollout.json`, `controlled_live_fresh successful_case_count = 3/3`, все cases с корректным `confirm_order`
- `delivery`: `PASS`
  - опора: `release_gate_final_8002_report.json`, stage `review_delivery_details` зелёный
- `confirm_delivery`: `PASS`
  - опора: `release_gate_final_8002_report.json`, action `confirm_delivery:nova_poshta` зелёный
- `upsell`: `PASS`
  - опора: `release_gate_final_8002_report.json`, action `explain_upsell` зелёный
- `closing`: `PASS`
  - опора: `release_gate_final_8002_report.json`, action `close_without_upsell` и final state `stage = closing`
- `voice usability`: `FAIL`
  - опора: `product_listening_rollout_check_dev4_20260525.md`, reviewed set всё ещё держит `late response` и `delivery misunderstanding`

## Финальное решение

`pilot-only`

Что это значит:

- `ElevenLabs realtime` разрешён только на `first turn`;
- controlled usage допустим только как узкий пилот;
- business-flow больше не блокируется старым delivery verdict;
- расширение до полноценного `GO` пока запрещено;
- `GO` не разрешён;
- `NO-GO` сейчас не требуется, потому что свежие артефакты подтверждают зелёный flow до `closing`.

Причина решения в одной строке:

- свежие артефакты поддерживают `pilot-only`: `first reply`, `delivery`, `confirm_delivery`, `upsell` и `closing` уже зелёные, но `voice usability` как release-level критерий ещё не закрыт свежим listening review.
