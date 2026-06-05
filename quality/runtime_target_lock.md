## Runtime Target Lock

Текущий backend на `127.0.0.1:8002` зафиксирован как целевой Claude-backed runtime для дальнейшего HTTP acceptance.

### Locked Target

- target backend: `127.0.0.1:8002`
- runtime provider: `anthropic`
- runtime model: `claude-sonnet-4-5`
- config state: `llm_configured=true`

### Lock Rules

- Не откатывать `project/.env` обратно на `LLM_PROVIDER=openai`.
- Не менять `ANTHROPIC_MODEL` с `claude-sonnet-4-5` до завершения HTTP acceptance.
- Не обнулять и не подменять `ANTHROPIC_API_KEY` до завершения HTTP acceptance.
- Не трогать runtime-логику backend до завершения HTTP acceptance.

### Verified State

- `.env` подтверждает:
  - `LLM_PROVIDER=anthropic`
  - `ANTHROPIC_MODEL=claude-sonnet-4-5`
  - `ANTHROPIC_API_KEY` задан
- `GET /health` на `8002` подтверждает:
  - `status=ok`
  - `llm_provider=anthropic`
  - `llm_configured=true`

### Unlock Condition

- Любой rollback runtime-конфига допускается только после явного решения владельца acceptance или по отдельной команде.
