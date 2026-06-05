# ТЗ для разработчика на сервере клиента

## Контекст

Проект — голосовой AI-бот для подтверждения заказов интернет-магазина, консультации по товару, предложения улучшенной версии товара и сбора данных по доставке.

Текущий код уже содержит:

- `FastAPI` backend;
- web UI для text / turn-based voice / realtime тестов;
- сценарный движок диалога;
- интеграции с `OpenAI`, `Deepgram`, `ElevenLabs`;
- стартовый backend-слой под `Binotel` webhook-интеграцию;
- регрессии для text / browser / voice-path.

Работа переносится на сервер клиента, потому что для `Binotel` нужны публичные `HTTPS` webhook URL на инфраструктуре заказчика.

## Главная задача

Развернуть проект на сервере клиента и довести серверную интеграцию до рабочего состояния без деградации уже реализованной логики диалога.

## Что уже есть в коде

### Основной backend

- `app/main.py` — entrypoint приложения и HTTP API.
- `app/services/dialogue_engine.py` — логика диалога.
- `app/services/deepgram_service.py` — транскрипция аудио через `Deepgram`.
- `app/services/elevenlabs_service.py` — синтез голоса через `ElevenLabs`.
- `app/services/realtime_proxy.py` — `OpenAI Realtime`.
- `app/services/conversation_store.py` — серверное хранение логов диалога.

### Binotel

В проекте уже реализован первый серверный слой:

- `GET /api/binotel/status`
- `GET /api/binotel/webhook-urls`
- `GET /api/binotel/setup-guide`
- `GET /api/binotel/orders/{order_id}/statuses`
- `POST /api/binotel/webhooks/push`
- `POST /api/binotel/webhooks/call-settings`
- `POST /api/binotel/webhooks/call-completed`

Что уже делает backend:

- принимает webhook-события `Binotel`;
- пишет raw payload в `data/binotel_webhooks`;
- пишет нормализованный `callCompleted` результат в `data/binotel_call_results`;
- пытается связывать звонок с `order_id` по номеру телефона через `conversation_logs`;
- пишет статусы звонков по заказу в `data/order_call_statuses`.

### Тесты и регрессии

- `tests/test_binotel_service.py`
- `tests/test_asr_language.py`
- `tests/test_dialogue_smoke.py`
- `quality/golden_set.jsonl`
- `quality/browser_smoke_cases.jsonl`
- `quality/voice_regression_cases.jsonl`
- `scripts/voice_regression_runner.py`
- `browser_smoke_runner.py`
- `eval_runner.py`

## Что нужно сделать на сервере

### 1. Развернуть backend

Нужно:

- развернуть проект на `Ubuntu`;
- создать `.venv`;
- установить зависимости;
- настроить `.env`;
- поднять `systemd`-сервис;
- повесить `nginx`;
- выдать рабочий `HTTPS` домен/поддомен.

Ориентир по развертыванию: `DEPLOY_VPS.md`.

### 2. Подключить публичный URL для Binotel

Нужно задать:

- `BINOTEL_WEBHOOK_BASE_URL=https://<боевой-домен>`

После этого проверить:

- `GET /api/binotel/webhook-urls`
- `GET /api/binotel/setup-guide`

И передать в поддержку `Binotel` адреса:

- `/api/binotel/webhooks/push`
- `/api/binotel/webhooks/call-settings`
- `/api/binotel/webhooks/call-completed`

### 3. Подключить реальные ключи и инфраструктуру клиента

Под сервером клиента должны быть подключены:

- `OpenAI`
- `Deepgram`
- `ElevenLabs`
- `Binotel`

Если часть ключей временно остаётся тестовой, это должно быть явно зафиксировано в `.env`.

### 4. Проверить рабочий прод-контур

Нужно подтвердить:

- backend отвечает по `HTTPS`;
- web UI открывается;
- микрофон работает через браузер;
- `Deepgram` принимает аудио;
- `ElevenLabs` возвращает аудио;
- `OpenAI` и rule-based диалог работают;
- `Binotel` webhook-и реально доходят до backend;
- `callCompleted` пишет логи и статусы заказа.

## Что нельзя ломать

При серверной интеграции нельзя ухудшить уже реализованные классы поведения:

- `cancel / not-actual order`
- `answer-first -> return-to-current-step`
- `price/payment questions inside active funnel`
- `low-confidence repair-turn`
- `unknown_branch_number graceful fallback`
- `upsell decline sticky`
- `mixed-intent inside funnel`
- `safe fallback without invented improved-model details`
- `sticky RU/UA render`
- `ASR` first-turn Russian detection

Если для серверной интеграции понадобится править логику диалога, правки должны идти только через тесты и ручную регрессию.

## Что ещё нужно довести, чтобы закрыть проект

### Серверная часть

- закончить боевое развёртывание на сервере клиента;
- подключить реальные `Binotel` webhook-и;
- убедиться, что реальные payload пишутся и корректно нормализуются;
- при необходимости допилить маппинг живых `Binotel` событий под внутреннюю модель звонка.

### Голосовой контур

- проверить живой `voice-path` уже на сервере клиента;
- убедиться, что русский / украинский / mixed-path не деградировали;
- прогнать `voice_regression_runner.py` на реальных аудиофайлах клиента, если они будут даны.

### Качество и приёмка

- прогнать unit/smoke регрессии;
- отдельно проверить живые browser/text сценарии;
- отдельно проверить живые голосовые сценарии;
- пройти `quality/release_acceptance_checklist.md`;
- зафиксировать итоговые артефакты для сдачи.

## Доступы, которые нужны разработчику

- прямой серверный доступ к `Ubuntu` машине клиента;
- права на деплой и изменение конфигов `nginx` и `systemd`;
- домен или поддомен под сервис;
- доступы к `OpenAI`, `Deepgram`, `ElevenLabs`;
- доступ в `Binotel` и данные для интеграции;
- тестовый номер для звонков;
- при необходимости — записи/примеры живых звонков.

## Команды минимальной проверки

После деплоя нужно проверить:

```bash
curl https://<домен>/health
curl https://<домен>/api/binotel/status
curl https://<домен>/api/binotel/webhook-urls
curl https://<домен>/api/binotel/setup-guide
```

## Ожидаемый результат

Разработчик должен передать рабочий серверный стенд, где:

- backend доступен по `HTTPS`;
- UI и API работают на сервере клиента;
- `Binotel` webhook-и реально подключены;
- события звонков логируются и связываются с заказами;
- базовые голосовые и текстовые сценарии проходят без регрессии;
- проект готов к финальной доводке и закрытию второго этапа.
