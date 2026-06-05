# Git Deploy To Server

## Что настроено на сервере

- bare-repo: `/var/www/git/ai-sales-call.git`
- рабочая папка: `/var/www/ai-sales-call`
- автодеплой: `post-receive` hook
- сервис: `ai-sales-call`

После `git push` в ветку `main` сервер:

1. выкладывает код в `/var/www/ai-sales-call`
2. запускает `pip install -r requirements.txt` в существующем `.venv`
3. перезапускает `systemd` сервис `ai-sales-call`

## Команды на локальном компьютере

Если проект еще не git-репозиторий:

```bash
cd /path/to/your/project
git init -b main
git add .
git commit -m "Initial commit"
git remote add production root@45.10.154.116:/var/www/git/ai-sales-call.git
git push production main
```

Если git уже инициализирован:

```bash
cd /path/to/your/project
git remote add production root@45.10.154.116:/var/www/git/ai-sales-call.git
git push production main
```

Для следующих обновлений:

```bash
git add .
git commit -m "Update"
git push production main
```

## Важно

- `.env` и `.venv` не должны быть в git
- деплой реагирует только на ветку `main`
- после push сервер автоматически перезапускает `ai-sales-call`
