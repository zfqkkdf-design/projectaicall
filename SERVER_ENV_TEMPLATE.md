# Переменные окружения для сервера

Используй `.env.example` как основу и создай новый `.env` уже на сервере клиента.

## Обязательные для рабочего стенда

```env
LLM_PROVIDER=openai
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
ANTHROPIC_MODEL=claude-3-5-sonnet-latest
DEEPGRAM_API_KEY=
ELEVENLABS_API_KEY=
BINOTEL_WEBHOOK_BASE_URL=https://voice.example.com
```

## Обязательные для полной Binotel-интеграции

```env
BINOTEL_API_KEY=
BINOTEL_API_SECRET=
BINOTEL_API_BASE_URL=https://api.binotel.com/api/4.0
BINOTEL_INTERNAL_NUMBER=1000
BINOTEL_EXTERNAL_LINE_NUMBER=
BINOTEL_CALL_START_METHOD=internal-number-to-external-number
BINOTEL_PHONE_FORMAT=ua_national
BINOTEL_OUTBOUND_CAMPAIGN_DIR=data/binotel_outbound_campaigns
BINOTEL_CALL_TRACKING_DIR=data/binotel_call_tracking
```

## Обязательные для SIP trunk линии 1000

```env
BINOTEL_SIP_LINE=1000
BINOTEL_SIP_HOST=45.91.130.59
BINOTEL_SIP_DOMAIN=sip9.binotel.com
BINOTEL_SIP_PORT=5060
BINOTEL_SIP_USERNAME=
BINOTEL_SIP_PASSWORD=
BINOTEL_SIP_TRANSPORT=UDP
BINOTEL_SIP_CODEC=G711A
BINOTEL_SIP_RTP_PORT_RANGE=10000-20000
BINOTEL_SIP_SERVER_COUNTRY=UA
BINOTEL_SIP_SERVER_IP=<ukrainian-server-ip>
BINOTEL_SIP_BRIDGE_EVENT_LOG_DIR=data/binotel_sip_bridge_events
```

## Обычно можно оставить дефолтами

```env
OPENAI_MODEL=gpt-4.1-mini
OPENAI_REALTIME_MODEL=gpt-realtime-2
OPENAI_REALTIME_VOICE=marin
OPENAI_REALTIME_TRANSCRIPTION_MODEL=gpt-realtime-whisper
DEEPGRAM_MODEL=nova-3
ELEVENLABS_MODEL_ID=eleven_multilingual_v2
ELEVENLABS_DEFAULT_VOICE_ID=EXAVITQu4vr4xnSDxMaL
BINOTEL_CALL_RESULT_LOG_DIR=data/binotel_call_results
BINOTEL_ORDER_STATUS_LOG_DIR=data/order_call_statuses
BINOTEL_CALL_SETTINGS_LINK_BASE_URL=
BINOTEL_ASSIGNED_EMPLOYEE_EMAIL=
DEMO_MODE=true
```

## Для Claude-backed runtime

```env
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=
ANTHROPIC_MODEL=claude-3-5-sonnet-latest
```

## Опционально

```env
RETELL_API_KEY=
```

## Важно

- Не копируй старый локальный `.env` на сервер.
- Создавай новый `.env` только из шаблона.
- Если ключи будут меняться с тестовых на боевые, фиксируй это отдельно.
- Для реального `Binotel` webhook-контура нужен публичный `HTTPS` URL; без домена можно временно использовать `sslip.io`/аналогичный DNS, указывающий на IP сервера.
- Для voice-контура через `Binotel SIP` сервер должен быть в Украине и с украинским IP.
- По текущей проверке рабочий registration transport для линии `1000` — `UDP:5060`.
- В проекте есть серверный bootstrap для внешнего SIP runtime:
  - `GET /api/binotel/sip-runtime-config`
  - `POST /api/binotel/sip-bridge/bootstrap`
  - `POST /api/binotel/sip-bridge/session-reply`
  - `POST /api/binotel/sip-bridge/events`
