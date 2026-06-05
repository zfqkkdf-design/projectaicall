# Binotel Outbound Operations

## Что уже можно делать на сервере

- Поднять backend локально или через `systemd`/`nginx`.
- Получать рабочие webhook URL через:
  - `GET /api/binotel/webhook-urls`
  - `GET /api/binotel/setup-guide`
- Загружать базу клиентов на обзвон через:
  - `POST /api/binotel/campaigns/import`
- Смотреть подготовленную кампанию и путь к `CSV`:
  - `GET /api/binotel/campaigns/{campaign_id}`
- Принимать webhook-и `Binotel` и сохранять результаты по `order_id`.

## Временный публичный URL без собственного домена

Если у сервера есть публичный IP, временно можно использовать хост вида:

```text
https://<server-ip>.sslip.io
```

Пример для этого сервера:

```text
https://185.203.116.12.sslip.io
```

Такой URL подходит как временный `BINOTEL_WEBHOOK_BASE_URL`, но для боевого контура лучше получить отдельный домен или поддомен клиента.

## Формат загрузки базы клиентов

Пример запроса:

```json
{
  "campaign_name": "smoke-binotel-batch",
  "source": "manual-smoke",
  "customers": [
    {
      "order_id": "order-smoke-001",
      "language": "uk",
      "full_name": "Тестовий Клієнт",
      "phone": "+380931660713",
      "product_name": "Фен AirStyle Basic",
      "price_uah": 1999,
      "product_description": "Базова модель для домашнього користування",
      "improved_model_name": "AirStyle Pro",
      "improved_model_description": "має потужніший мотор і кращу укладку",
      "improved_model_price_uah": 2499,
      "city": "Київ",
      "delivery_method": "nova_poshta",
      "delivery_branch": "15",
      "delivery_address": null,
      "payment_method": "cod"
    }
  ]
}
```

## Что сохраняется после импорта

- Манифест кампании:
  - `data/binotel_outbound_campaigns/<campaign_id>/campaign.json`
- `CSV`-экспорт:
  - `data/binotel_outbound_campaigns/<campaign_id>/customers.csv`
- Контекст по каждому заказу:
  - `data/conversation_logs/<order_id>.jsonl`

Это позволяет заранее привязать телефон к `order_id`, чтобы `Binotel webhook` после звонка автоматически нашёл нужный заказ.

## Где смотреть результаты звонков

- Raw webhook payload:
  - `data/binotel_webhooks`
- Нормализованный `call-completed`:
  - `data/binotel_call_results`
- История статусов по заказу:
  - `data/order_call_statuses/<order_id>.jsonl`
- API-выдача по заказу:
  - `GET /api/binotel/orders/{order_id}/statuses`

## Что нужно отправить в поддержку Binotel

Минимум:

1. Включить webhook-и:
   - `API PUSH`
   - `API CALL SETTINGS`
   - `API CALL COMPLETED`
2. Выдать:
   - `BINOTEL_API_KEY`
   - `BINOTEL_API_SECRET`
3. Подтвердить, какой реальный механизм исходящего обзвона доступен именно в аккаунте клиента:
   - REST/API для автосоздания исходящего звонка;
   - штатная очередь/кампания исходящего обзвона;
   - маршрутизация на SIP endpoint / внешнюю линию / бота;
   - ограничения по IP whitelist, форматам номеров и required caller ID.

## Критичное ограничение текущего проекта

Сейчас backend уже умеет:

- готовить базу на обзвон;
- хранить контекст заказа;
- принимать реальные webhook-и `Binotel`;
- сохранять результаты звонка по `order_id`.

Но backend пока не содержит telephony/media-моста, который позволил бы самому AI-боту говорить с клиентом именно через линию `Binotel`.

Для этого нужен ещё один подтверждённый контур:

- либо `Binotel` должен уметь запускать исходящий звонок на SIP/внешнюю telephony-точку, куда будет подключён AI-бот;
- либо нужен отдельный провайдер phone-call уровня `Retell`/аналог, а `Binotel` остаётся в роли CRM/логирующего слоя;
- либо поддержка `Binotel` должна дать точную схему автодозвона, совместимую с внешним AI voice runtime.
