## Runtime Parity 8002 vs 8007

Артефакт сверки и cutover `8002` к тому же runtime-state, что и у `8007`, без изменений логики.

### 1. Process State

- старый lingering `8002` был снят
- новый `8002` поднят fresh
- новый PID `8002`: `1395323`
- свежий старт `8002`: `Tue May 26 00:28:27 2026`

### 2. Working Tree / Runtime Inputs

- рабочее дерево: `project/`
- backend запускался из того же дерева для `8002` и `8007`
- `.env` подтверждает:
  - `LLM_PROVIDER=anthropic`
  - `ANTHROPIC_MODEL=claude-sonnet-4-5`
  - `ANTHROPIC_API_KEY` задан
- версии runtime-зависимостей:
  - `anthropic=0.40.0`
  - `openai=1.97.1`
  - `httpx=0.28.1`
  - `pydantic=2.13.4`

### 3. Health State

На момент сверки оба инстанса возвращали:

```json
{
  "status": "ok",
  "demo_mode": true,
  "openai_configured": true,
  "llm_provider": "anthropic",
  "llm_configured": true
}
```

### 4. Same-Case Parity Run

Кейс:

- `Так, актуально`
- `Нова пошта, Львів, поштомат 245`
- `Так, все вірно`
- `Що ще є по цій моделі?`
- `Ні, дякую, залишаємо базову`

Обе стороны дали одинаковую цепочку действий:

- `confirm_order`
- `review_delivery_details`
- `confirm_delivery:nova_poshta`
- `explain_upsell`
- `close_without_upsell`

### 5. Important Finding

- после fresh restart `8002` больше не является старым lingering process
- `8002` и `8007` выровнены по:
  - рабочему дереву
  - `.env`
  - provider/model
  - зависимостям
  - action-level business flow на одном и том же кейсе
- при этом exact-text parity не подтверждена:
  - на шаге `explain_upsell` live Claude дал разные формулировки при одинаковом `suggested_action`

### 6. Interpretation

- если критерием считать product behavior на уровне `suggested_action/stage progression`, parity достигнута
- если критерием считать побайтно одинаковый текст live LLM reply, parity не гарантируется из-за nondeterministic runtime generation

### 7. Note

- git commit comparison не выполнен, потому что текущее дерево не инициализировано как git repository
- после parity-run `8007` не удержался как стабильный референс-процесс, поэтому финальный жёсткий вывод основан на:
  - fresh restart `8002`
  - health/config parity
  - зафиксированном same-case run, где business actions совпали
