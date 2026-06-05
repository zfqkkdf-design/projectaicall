## Live Backend Cutover Checklist

Чеклист для безопасного переключения live backend на runtime LLM provider без дополнительных изменений логики.

### 1. Обновить `.env`

- Открыть `project/.env`.
- Выставить:

```env
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...
ANTHROPIC_MODEL=claude-sonnet-4-5
```

- Не копировать ключи из чата или временных заметок.
- Использовать только новый перевыпущенный секрет, сохранённый в локальном `project/.env`.
- Не удалять существующие `OPENAI_*`, если они ещё нужны для других не-runtime контуров; для runtime cutover достаточно, чтобы `LLM_PROVIDER=anthropic`.

### 2. Проверить Runtime Значения

- Убедиться, что в `project/.env`:
  - `LLM_PROVIDER=anthropic`
  - `ANTHROPIC_API_KEY` непустой
  - `ANTHROPIC_MODEL=claude-sonnet-4-5`
- Убедиться, что файл сохранён на диске перед рестартом backend.

### 3. Restart Backend 8002

- Остановить текущий backend на `127.0.0.1:8002`.
- Запустить заново из `project/`:

```bash
./.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8002
```

- После рестарта не менять код и не вносить новые логические правки до HTTP acceptance.

### 4. Проверить `/health`

- Выполнить:

```bash
curl -s http://127.0.0.1:8002/health
```

- Ожидаемый минимум в ответе:

```json
{
  "status": "ok",
  "llm_provider": "anthropic",
  "llm_configured": true
}
```

- Поле `openai_configured` может быть как `true`, так и `false`; для cutover это не является блокером, если `llm_provider=anthropic`.

### 5. Gate Перед HTTP Acceptance

- Если `/health` не показывает `llm_provider=anthropic`, cutover не считать завершённым.
- Если `/health` показывает `llm_configured=false`, acceptance не запускать.
- До прохождения HTTP acceptance больше не трогать логику `dialogue_engine` и runtime flow.

### 6. Exit Criteria

- `.env` обновлён
- `ANTHROPIC_MODEL=claude-sonnet-4-5`
- backend `8002` перезапущен
- `/health` возвращает:
  - `status=ok`
  - `llm_provider=anthropic`
  - `llm_configured=true`
