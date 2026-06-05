# Handoff Dev2

Дата: 2026-05-28
Owner: Разработчик 3
Адресат: Разработчик 2
Текущий stop-state: first reply больше не главный blocker; следующий root blocker уже на delivery slot-capture path.

## Что по моей ветке уже зелёное

- Закрыт класс `short first meaningful confirm -> short_utterance_waiting`.
- Закрыт класс `first-turn greeting/listening ack -> unsafe confirm_order`.
- Сужен и переведён в safe path класс `mixed yes + listening ack`, например `Да, я вас слушаю.`:
  - realtime replay по тому же real WAV всё ещё слышит mixed ack;
  - guardrail теперь считает его unsafe;
  - current worker path на том же WAV уже не фиксирует это как финальный confirm и доводит до `Так.`.
- Controlled-live runner теперь сам отбрасывает `UA=0` transport-пустышки и capped-retry делает только по invalid media sample.

## Важная поправка по метрике

Не использовать `session_reply_done -> audible_start` как полный first-reply SLA.

На свежем валидном controlled live:

- `rtp-0002 = Так.` принят корректно;
- но `1.4439s` в артефакте - это только хвост после готового session reply;
- честный интервал от customer audio до слышимого ответа на этом прогоне около `4.66s`.

Доказательства:

- `rtp-0002 audio_mtime = 1779978762.4811523`
- `assistant_audible_start_est_at = 1779978767.1429474`
- разница `~4.66s`

Артефакты:

- `quality/first_reply_post_hygiene_controlled_live_proof.json`
- `.runtime/binotel-media-bridge-controlled-live-post-hygiene-proof/sip-obs-live-controlled-rollout-post-hygiene-proof-c7dd33/segment-journal.jsonl`
- `.runtime/binotel-media-bridge-controlled-live-post-hygiene-proof/sip-obs-live-controlled-rollout-post-hygiene-proof-c7dd33/runtime-audio-delivery.json`

## Новый главный blocker для тебя

Класс: `carrier mention + postomat number without city -> repeated ask_delivery loop instead of delivery slot progress`.

Симптом на свежем валидном live после уже зелёного first confirm:

- `rtp-0003 -> "Нова пошта."`
- `rtp-0004 -> "40 223."`
- `rtp-0007 -> "Post omat номер 40 223."`

Но бот остаётся в одном и том же delivery follow-up:

- `Добре, Нова пошта зафіксувала. Підкажіть, будь ласка, місто й відділення або номер поштомата.`

То есть first reply уже не блокирует проход, а delivery path не собирает полезный прогресс даже после:

- carrier captured;
- numeric candidate surfaced;
- alias `post omat` surfaced.

## Почему это уже твоя ветка

Это больше не latency-класс и не first-turn ingest-класс.

Это класс delivery semantics / slot-capture:

- carrier mention уже есть;
- postomat alias уже есть;
- numeric candidate уже есть;
- но state не переходит в полезный delivery extraction / clarify state.

## Что именно проверить

1. Инвариант slot-capture

- Если клиент сказал carrier и postomat alias с numeric candidate, бот не должен повторять generic `ask_delivery` как будто ничего не понял.
- Если city отсутствует и branch нельзя подтверждать безопасно, бот должен уйти в более узкий clarify:
  - признать carrier;
  - признать, что услышан номер/поштомат;
  - спросить только недостающий city/settlement.

2. Нормализация класса

- `post omat`
- `пошта мат`
- `поштомат`
- spaced digits вида `40 223`

Это должно сводиться к одному candidate path, а не обратно в общий delivery prompt.

3. Safe/unsafe правило

- Не подтверждать branch/postomat без city, если Nova Poshta source-of-truth не даёт надёжного exact match.
- Но и не терять уже захваченные carrier + postomat-number hints.

## Exact evidence

Fresh controlled live proof:

- `quality/first_reply_post_hygiene_controlled_live_proof.json`
- `.runtime/binotel-media-bridge-controlled-live-post-hygiene-proof/sip-obs-live-controlled-rollout-post-hygiene-proof-c7dd33/worker-turns.jsonl`

Mixed-ack replay proof:

- `quality/first_reply_mixed_ack_replay_api_proof.json`
- `quality/first_reply_mixed_ack_worker_replay_proof.json`

Runtime hygiene warning:

- `quality/runtime_hygiene_8002.json`
- `parity_ok=false`
- это не сломало текущий first-reply proof, но как стендовый риск держать в уме.

## Практический next step

Взять именно этот live и чинить не кейс, а класс:

- `carrier + postomat alias + numeric candidate -> generic ask_delivery loop`

Минимальный acceptance для следующего фикса:

- после `Нова пошта` + `40 223` + `postomat` бот больше не повторяет общий delivery prompt;
- либо канонизирует candidate и спрашивает только город;
- либо уходит в узкий safe fallback по city/postomat validation, сохраняя уже услышанный carrier и номер.
