# Deploy On VPS

Этот архив рассчитан на запуск приложения целиком на VPS: `FastAPI` backend + встроенный web UI.

## Что загрузить на сервер

Загрузи архив в папку проекта, например:

```bash
/var/www/ai-sales-call
```

В архив не включены:

- `.env`
- папка `calls`
- временные файлы и `__pycache__`

Поэтому после распаковки нужно отдельно создать `.env`.

## Что должно быть на сервере

- `Ubuntu 22.04` или `24.04`
- `Python 3.12` или `3.13`
- `nginx`
- домен или поддомен, направленный на VPS

## Быстрый запуск

```bash
sudo mkdir -p /var/www/ai-sales-call
cd /var/www/ai-sales-call
unzip ai-sales-call-vps.zip
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

После этого открой `.env` и вставь реальные ключи:

- `OPENAI_API_KEY`
- `DEEPGRAM_API_KEY`
- `ELEVENLABS_API_KEY`
- `RETELL_API_KEY` при необходимости

Если хочешь сразу зафиксировать дефолтный голос, укажи:

```env
ELEVENLABS_DEFAULT_VOICE_ID=yMBZR4SLoc24wOJLWAB2
```

Пробный запуск:

```bash
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8002
```

Проверка:

```bash
curl http://127.0.0.1:8002/health
```

## systemd

Создай файл:

```bash
sudo nano /etc/systemd/system/ai-sales-call.service
```

Содержимое:

```ini
[Unit]
Description=AI Sales Call Prototype
After=network.target

[Service]
User=www-data
Group=www-data
WorkingDirectory=/var/www/ai-sales-call
EnvironmentFile=/var/www/ai-sales-call/.env
ExecStart=/var/www/ai-sales-call/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8002
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Запуск:

```bash
sudo systemctl daemon-reload
sudo systemctl enable ai-sales-call
sudo systemctl start ai-sales-call
sudo systemctl status ai-sales-call
```

## nginx

Пример конфига для одного из уже существующих доменов:

```nginx
server {
    server_name voice.your-domain.com;

    location / {
        proxy_pass http://127.0.0.1:8002;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Дальше:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

## HTTPS

Для микрофона и голосового сценария нужен `HTTPS`.

После настройки домена выпусти сертификат:

```bash
sudo certbot --nginx -d voice.your-domain.com
```

## Обновление

Если позже будешь заливать новую версию:

```bash
cd /var/www/ai-sales-call
unzip -o ai-sales-call-vps.zip
source .venv/bin/activate
pip install -r requirements.txt
sudo systemctl restart ai-sales-call
```

## Важные замечания

- Не загружай на VPS локальный `.env` из рабочего ПК.
- Не обязательно загружать папку `calls`, если сервер нужен только для демонстрации.
- Если браузер не даёт доступ к микрофону, почти всегда причина в отсутствии `HTTPS`.
