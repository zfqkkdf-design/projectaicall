## Runtime Hygiene Protocol

Операционный протокол для live-run без изменения product logic.

### 1. Fresh 8002

- Перед каждым live-run запускать:

```bash
./.venv/bin/python scripts/runtime_hygiene_guard.py restart-8002
```

- Скрипт:
  - снимает lingering process на `8002`
  - поднимает fresh `8002` из `project/`
  - пишет runtime report в `quality/runtime_hygiene_8002.json`

### 2. Runtime Gate

- После рестарта сверить `quality/runtime_hygiene_8002.json`.
- Обязательный минимум:
  - `health.status=ok`
  - `health.llm_provider=anthropic`
  - `health.llm_configured=true`
  - `parity_ok=true`

### 3. Session Artifact Gate

- После live-run проверить последнюю session dir:

```bash
./.venv/bin/python scripts/runtime_hygiene_guard.py verify-session
```

- Или явно:

```bash
./.venv/bin/python scripts/runtime_hygiene_guard.py verify-session --session-dir /abs/path/to/session
```

### 4. Required Artifacts

- Session считается наблюдаемой только если присутствуют:
  - `runtime-audio-delivery.json`
  - `runtime-audio-delivery.jsonl`
  - `transport-supervisor/transport-state.json`
  - `worker-turns.jsonl`

- В `runtime-audio-delivery.json` должны быть ключи:
  - `assistant_reply_ready_at`
  - `spool_updated_at`
  - `ausrc_switch_requested_at`
  - `ausrc_switch_confirmed_at`
  - `call_closed_at`

### 5. Control Run

- Для воспроизводимого backend control run без живого человека запускать:

```bash
./.venv/bin/python scripts/runtime_hygiene_guard.py control-run
```

- Команда:
  - делает fresh restart `8002`
  - проверяет `health/provider parity`
  - seed-ит фиксированный order context через HTTP
  - прогоняет фиксированную цепочку `bootstrap -> session-reply`
  - пишет отчёт в `quality/control_run_8002.json`

- Control run считается валидным, если:
  - `runtime_report.parity_ok=true`
  - `ok=true`
  - expected `suggested_action` совпали с actual
  - появились backend artifacts session/log path

### 6. Rule

- Если fresh restart report невалиден, live-run не считать чистым.
- Если session artifacts отсутствуют, спор идёт со стендом, а не с продуктом.
