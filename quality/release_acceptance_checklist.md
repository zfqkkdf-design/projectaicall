## Release Acceptance Checklist

Чеклист для controlled production handoff по текущему состоянию проекта.

### 1. Код И Регрессии

- Прогнать целевые unit-тесты voice/Binotel CLI:

```bash
./.venv/bin/python -m unittest \
  tests.test_binotel_baresip_transport \
  tests.test_binotel_baresip_media_bridge \
  tests.test_binotel_first_call_preflight \
  tests.test_binotel_baresip_live_call
```

- Прогнать text/dialogue regression:

```bash
./.venv/bin/python eval_runner.py
```

- Прогнать voice regression при наличии реальных аудиокейсов:

```bash
./.venv/bin/python scripts/voice_regression_runner.py \
  --base-url http://127.0.0.1:8002 \
  --cases quality/voice_regression_cases.jsonl
```

### 2. Backend Readiness

- `GET /health` возвращает `status=ok`.
- `GET /api/binotel/status` показывает:
  - `sip_ready=true`
  - `webhook_base_url_configured=true`
- `GET /api/binotel/sip-runtime-config` показывает:
  - `ready=true`
  - `transport=UDP`
  - `sip_port=5060`
  - пустой `blockers`

### 3. Обязательные Внешние Условия

- Сервер находится в Украине и использует украинский IP.
- Заполнены `BINOTEL_SIP_*` переменные для линии `1000`.
- Для REST/webhook части получены `BINOTEL_API_KEY` и `BINOTEL_API_SECRET`.
- Выпущен боевой SSL-сертификат под новый домен клиента.
- У Binotel подтверждены:
  - webhook URLs
  - registration-based trunk для линии `1000`
  - тестовый номер для controlled pilot

### 4. SIP Registration

- Сгенерировать или обновить профиль:

```bash
BINOTEL_SIP_PASSWORD="..." ./.venv/bin/python scripts/binotel_baresip_transport.py \
  --base-url http://127.0.0.1:8002 \
  --output-dir .runtime/baresip-binotel-1000-udp5060 \
  --dry-run
```

- Проверить `accounts`: пароль встроен как реальный `auth_pass`, а не шаблон.
- Проверить `transport-state.json`: `status=OK`, `expires=300s`.
- В SIP trace видна цепочка `401 -> Digest auth -> 200 OK`.

### 5. Боевой Voice Call

- Предпочтительный единый запуск:

```bash
BINOTEL_SIP_PASSWORD="..." ./.venv/bin/python scripts/binotel_baresip_live_call.py \
  --base-url http://127.0.0.1:8002 \
  --dial-target 0662315413 \
  --order-id order-smoke-001 \
  --general-call-id gc-live-001
```

- В accepted run должны подтвердиться:
  - `CALL_ESTABLISHED`
  - `CALL_RTPESTAB`
  - opening assistant reply слышен в звонке
  - worker создаёт хотя бы один `assistant-turn-XX.wav`
  - `worker_error=null`

### 6. Артефакты Для Сдачи

- Сохранить:
  - `transport-supervisor/transport-state.json`
  - `transport-supervisor/ctrl-events.jsonl`
  - `transport-supervisor/baresip-stdout.log`
  - `transport-supervisor/baresip-stderr.log`
  - `worker-state.json`
  - `worker-turns.jsonl`
  - `media/assistant-opening.wav`
  - `media/assistant-turn-*.wav`
  - `baresip-dumps/*.wav`

### 6.1 Strict Live Gate

```bash
./.venv/bin/python quality/live_gate_strict.py \
  --runtime-root .runtime/binotel-media-bridge
```

### 7. Критерий Приёмки

- Минимум:
  - backend healthy
  - registration стабильна
  - controlled call устанавливается
  - opening TTS воспроизводится

- Хороший результат:
  - проходит хотя бы один цикл `STT -> session-reply -> TTS`
  - есть полный лог и voice artifacts для разбора

- Полная controlled readiness:
  - все регрессии зелёные
  - live-call run проходит по runbook
  - внешние секреты, SSL и Binotel-side разрешения зафиксированы
