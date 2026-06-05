# AI Sales Call Prototype

Локальный прототип без интеграций с `1С` и SIP, но уже с двумя рабочими голосовыми контурами и стартовым backend-слоем под `Binotel`:

- `Human Voice Prototype`: `Deepgram` для STT + сценарный движок + `ElevenLabs` для живого TTS;
- `OpenAI Realtime`: браузерный `WebRTC`-контур для проверки realtime-поведения.

Обе ветки позволяют тестировать:

- подтверждение заказа;
- предложение улучшенной модели;
- обработку типовых возражений;
- структуру диалога на украинском и русском языках.

## Что уже есть

- `FastAPI` backend c API для старта и продолжения диалога;
- rule-based / `OpenAI` движок сценария;
- `Deepgram` транскрипция записанной микрофонной реплики;
- `ElevenLabs` озвучка ответов менеджера живым голосом;
- backend для выдачи `ephemeral token` под `OpenAI Realtime WebRTC`;
- базовый `Retell` bootstrap endpoint для чтения доступных агентов;
- backend endpoints для приема `Binotel` webhook-событий и выдачи URL для подключения;
- единый веб-интерфейс для текстового, turn-based voice и realtime тестирования.

## Структура

```text
app/
  main.py
  config.py
  models.py
  prompts.py
  services/
    deepgram_service.py
    dialogue_engine.py
    elevenlabs_service.py
    realtime_proxy.py
    retell_service.py
  static/
    index.html
```

## Запуск

1. Создать и активировать виртуальное окружение.
2. Установить зависимости:

```bash
pip install -r requirements.txt
```

3. Скопировать `.env.example` в `.env` и указать ключи:

- `LLM_PROVIDER=openai|anthropic`
- `OPENAI_API_KEY`
- `ANTHROPIC_API_KEY`, если `LLM_PROVIDER=anthropic`
- `ANTHROPIC_MODEL`, если нужен non-default `Claude` runtime
- `DEEPGRAM_API_KEY`
- `ELEVENLABS_API_KEY`
- `RETELL_API_KEY` опционально, если нужен bootstrap `Retell`
- `BINOTEL_API_KEY` и `BINOTEL_API_SECRET` опционально, если включаем REST / webhook-контур `Binotel`
- `BINOTEL_WEBHOOK_BASE_URL` обязателен для реального подключения `Binotel` webhook-ов

Для `Claude-backed` runtime установи минимум:

```env
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...
ANTHROPIC_MODEL=claude-3-5-sonnet-latest
```

4. Запустить приложение:

```bash
uvicorn app.main:app --reload
```

5. Открыть в браузере:

```text
http://127.0.0.1:8000
```

## API

- `GET /health` - статус приложения
- `POST /api/conversation/start` - старт звонка
- `POST /api/conversation/reply` - следующая реплика
- `GET /api/voices` - список голосов `ElevenLabs`
- `POST /api/audio/transcribe` - распознавание реплики через `Deepgram`
- `POST /api/audio/speak` - озвучка текста через `ElevenLabs`
- `POST /api/realtime/token` - выдача `ephemeral token` для `OpenAI Realtime`
- `GET /api/binotel/status` - статус конфигурации `Binotel`
- `GET /api/binotel/webhook-urls` - webhook URL, которые нужно передать в поддержку `Binotel`
- `GET /api/binotel/setup-guide` - готовый checklist и шаблон письма в поддержку `Binotel`
- `GET /api/binotel/sip-runtime-config` - runtime-конфиг для Registration-based SIP trunk Binotel
- `POST /api/binotel/sip-bridge/bootstrap` - bootstrap заказа и первого assistant turn для внешнего SIP runtime
- `POST /api/binotel/sip-bridge/session-reply` - продолжение живой SIP-сессии по `session_id` без передачи полного state
- `POST /api/binotel/sip-bridge/events` - прием событий от внешнего SIP runtime
- `POST /api/binotel/campaigns/import` - загрузить базу клиентов и сохранить серверный контекст обзвона
- `GET /api/binotel/campaigns/{campaign_id}` - посмотреть подготовленную кампанию и путь к CSV-экспорту
- `POST /api/binotel/campaigns/{campaign_id}/start` - инициировать обзвон подготовленной кампании через `Binotel REST`
- `POST /api/binotel/calls/start` - запустить отдельный исходящий звонок через `Binotel REST`
- `GET /api/binotel/calls/{general_call_id}` - получить `callDetails` по `generalCallID`
- `POST /api/binotel/calls/{general_call_id}/hangup` - завершить активный звонок через `Binotel REST`
- `GET /api/binotel/orders/{order_id}/statuses` - привязанные к заказу статусы звонков из `Binotel`
- `POST /api/binotel/webhooks/push` - прием `Binotel API Push`
- `POST /api/binotel/webhooks/call-settings` - прием `Binotel API CALL SETTINGS`
- `POST /api/binotel/webhooks/call-completed` - прием `Binotel API CALL COMPLETED`
- `GET /api/retell/agents` - список доступных `Retell` агентов
- `GET /api/retell/phone-numbers` - список доступных `Retell` номеров
- `POST /api/retell/call` - создать исходящий звонок через `Retell`

## Human Voice Prototype

- Нажми `Завантажити голоси`, чтобы получить список голосов `ElevenLabs`.
- Нажми `Старт живого голосу`, чтобы бот сам озвучил первую реплику менеджера.
- Нажми `Записати репліку`, скажи ответ клиента в микрофон и останови запись.
- Браузер отправит аудио в backend, backend прогонит его через `Deepgram`, затем сценарий сгенерирует следующую реплику, а `ElevenLabs` озвучит её обратно.

Это turn-based прототип, но он уже позволяет проверять:

- живое звучание;
- ясность реплик;
- силу апсейла;
- реакцию на типовые возражения.

### Voice Regression

Для проверки `ASR -> normalized transcript -> detected_language` есть отдельный runner:

```bash
cd /var/www/ai-sales-call
./.venv/bin/python scripts/voice_regression_runner.py \
  --base-url http://127.0.0.1:8002 \
  --cases quality/voice_regression_cases.jsonl
```

Checklist живых voice-кейсов лежит в `quality/voice_regression_checklist.md`.

## OpenAI Realtime

- В браузере доступен отдельный запуск живого голосового теста через кнопку `Запустити Voice Realtime`.
- Используется микрофон браузера и `OpenAI Realtime` по `WebRTC`.
- Backend выдает короткоживущий `client secret`, после чего браузер напрямую создает сессию в `OpenAI /v1/realtime/calls`.
- В интерфейсе показываются логи соединения и текстовые транскрипты реплик, если они приходят в событиях сессии.

## Retell Phone Call

- В интерфейсе есть отдельный блок `Retell Phone Call`.
- Он подгружает номера и агентов из аккаунта `Retell`.
- Для реального звонка нужен хотя бы один `Retell phone number` и опубликованный `agent`.
- После этого можно нажать `Подзвонити через Retell` и создать исходящий звонок на тестовый номер.

## Binotel Integration

- Для старта интеграции `Binotel` backend теперь умеет:
  - отдавать готовые webhook URL для `push`, `callSettings`, `callCompleted`;
  - отдавать готовый runtime-конфиг для Registration-based `SIP trunk` линии `1000`;
  - отдавать bootstrap-сессию для внешнего `SIP/media runtime`, чтобы он мог получить `order_id`, контекст клиента и первый assistant turn;
  - принимать технические события от внешнего `SIP/media runtime` в отдельный лог;
  - принимать серверную базу клиентов на обзвон и сохранять нормализованный call-контекст по каждому `order_id`;
  - выгружать подготовленную кампанию в `CSV` для операционного запуска;
  - инициировать исходящие звонки через `Binotel REST API`;
  - сохранять явную связку `generalCallID -> order_id` в `data/binotel_call_tracking`;
  - принимать и логировать входящие webhook-события в `data/binotel_webhooks`;
  - сохранять нормализованный `callCompleted` результат в `data/binotel_call_results`;
  - писать привязанные к `order_id` статусы звонков в `data/order_call_statuses`;
  - отвечать на `API CALL SETTINGS` Binotel-совместимым JSON с `customerData` и `variables`;
  - показывать, настроены ли `BINOTEL_API_KEY`, `BINOTEL_API_SECRET` и `BINOTEL_WEBHOOK_BASE_URL`.
- По доступной публичной информации для CRM-интеграции `Binotel` обычно нужно передать в поддержку три webhook-адреса и запросить `API Key` + `API Secret`.
- Текущая реализация закрывает именно этот первый технический слой, чтобы можно было подключить `Binotel` к backend и диагностировать реальные webhook-события.
- Для phone-layer через `Binotel SIP` backend теперь готов держать server-managed SIP session:
  - runtime получает `session_id` через `bootstrap`;
  - дальше шлёт только `user_message` в `session-reply`;
  - backend сам хранит текущий state и пишет conversation logs.
- Сам RTP/media bridge всё ещё должен жить отдельным процессом или отдельным сервисом.
- Для отладки этого контура без живого SIP уже есть CLI runtime-клиент:

```bash
./.venv/bin/python scripts/binotel_sip_runtime.py \
  --base-url http://127.0.0.1:8002 \
  --order-id order-smoke-001 \
  --general-call-id gc-simulated-001 \
  --external-number +380931660713 \
  --utterance "Так, актуально" \
  --utterance "Нова пошта, Київ, відділення 15"
```

- Этот CLI не реализует SIP сам по себе, но прожигает backend-контур так, как это будет делать внешний runtime: `bootstrap -> session-reply -> optional TTS -> runtime events`.
- Для реального transport bring-up теперь есть генератор `baresip` профиля:

```bash
./.venv/bin/python scripts/binotel_baresip_transport.py \
  --base-url http://127.0.0.1:8002 \
  --output-dir .runtime/baresip-binotel-1000 \
  --dry-run \
  --print-runtime-config \
  --print-command
```

- Он пишет живой `baresip` профиль регистрации для линии `1000` и launch-команду, но сам по себе ещё не решает RTP->STT/TTS bridge.
- Актуальная рабочая конфигурация для линии `1000`:
  - transport: `UDP`
  - port: `5060`
  - registration: `401 Unauthorized -> Digest auth -> 200 OK`
  - для `baresip` пароль нужно встраивать в `accounts` на этапе генерации профиля.
- Для следующего практического media-step теперь есть bridge-kit генератор:

```bash
./.venv/bin/python scripts/binotel_baresip_media_bridge.py \
  --base-url http://127.0.0.1:8002 \
  --order-id order-smoke-001 \
  --general-call-id gc-media-001 \
  --external-number +380931660713
```

- Этот скрипт делает полезный промежуточный этап:
  - bootstraps SIP session на backend;
  - синтезирует opening assistant reply;
  - конвертирует его в `8k mono wav` для `aufile`;
  - генерирует `baresip` профиль с `sndfile` dump directory;
  - указывает `audio_source` на `playback-spool/latest-assistant.wav`, чтобы opening и последующие TTS-реплики шли через один playback-файл.
- То есть теперь уже готов честный `TX media spool + WAV dump capture` набор для controlled live-call.

- Для следующего этапа уже есть polling audio worker:

```bash
./.venv/bin/python scripts/binotel_baresip_audio_worker.py \
  --base-url http://127.0.0.1:8002 \
  --session-dir .runtime/binotel-media-bridge/sip-gc-media-live-001 \
  --max-iterations 1
```

- Он берёт новый `decode` WAV dump, отправляет его в `transcribe`, продолжает диалог через `session-reply`, генерирует следующий assistant WAV и кладёт его в `playback-spool/latest-assistant.wav`.
- Это уже первый рабочий `RX -> STT -> reply -> TTS` loop worker для controlled live-call.

- Для единого боевого прогона теперь есть orchestrator:

```bash
BINOTEL_SIP_PASSWORD="..." ./.venv/bin/python scripts/binotel_baresip_live_call.py \
  --base-url http://127.0.0.1:8002 \
  --dial-target 0662315413 \
  --order-id order-smoke-001 \
  --general-call-id gc-live-001
```

- Он делает `bootstrap -> opening TTS -> baresip dial -> worker polling -> artifact collection` одним запуском.
- Для controlled pilot это основной CLI entrypoint.

- Для transport control теперь есть `ctrl_tcp` клиент:

```bash
./.venv/bin/python scripts/binotel_baresip_ctrl_tcp.py \
  --host 127.0.0.1 \
  --port 4444 \
  --command reginfo \
  --listen-seconds 1
```

- И есть lightweight supervisor над `baresip`:

```bash
./.venv/bin/python scripts/binotel_baresip_supervisor.py \
  --profile-dir .runtime/binotel-media-bridge/sip-gc-media-live-001/baresip-profile \
  --session-dir .runtime/binotel-media-bridge/sip-gc-media-live-001 \
  --password "$BINOTEL_SIP_PASSWORD" \
  --command reginfo \
  --run-seconds 5
```

- Supervisor стартует `baresip`, ждёт `ctrl_tcp`, пишет transport messages в JSONL и отдельно пишет обновления `playback-spool/latest-assistant.wav`.
- Дополнительно supervisor теперь пишет нормализованный state в `transport-state.json`, включая распарсенный `reginfo` и последние transport messages.

- Для безопасной оценки готовности к реальному дозвону теперь есть `call probe`:

```bash
./.venv/bin/python scripts/binotel_baresip_call_probe.py \
  --state-path .runtime/binotel-media-bridge/sip-gc-media-live-001/transport-supervisor/transport-state.json \
  --dial-target 0931660713
```

- По умолчанию он только оценивает readiness и строит план команды `dial`.
- Реальный `dial` не отправляется без явного `--execute`.

- Для быстрого `go/no-go` перед первым live-call теперь есть автоматический preflight:

```bash
./.venv/bin/python scripts/binotel_first_call_preflight.py \
  --base-url http://127.0.0.1:8002 \
  --session-dir .runtime/binotel-media-bridge/sip-gc-media-live-001
```

- Он проверяет backend health, `Binotel` status, SIP runtime config, `transport-state.json` и базовые media artifacts.
- Формальный runbook приёмки лежит в `quality/release_acceptance_checklist.md`.

## Следующий этап

После подтверждения качества диалога можно добавлять:

- `voice clone` лучшего менеджера в `ElevenLabs`;
- web-call / phone-call контур через `Retell`;
- интеграцию с `1С`;
- расширение `Binotel` до полного исходящего/входящего call-flow или SIP-контура, если клиентский аккаунт и поддержка подтвердят конкретный способ маршрутизации звонка на AI-контур;
- хранение транскриптов, результатов звонка и аналитики.
