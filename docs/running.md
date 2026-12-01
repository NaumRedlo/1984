# Запуск 1984: сервер, бот и сопутствующие сервисы

Краткая инструкция по всем режимам запуска — локально и на сервере через `systemd`. Архитектурные детали разделения описаны в [`docs/server.md`](server.md), миграция БД — в [`docs/postgres.md`](postgres.md), сервис pp — в [`assay-server/README.md`](../assay-server/README.md).

---

## Из чего состоит стек

| Сервис | Точка входа / бинарник | Порт (`127.0.0.1`) | Логи |
|---|---|---|---|
| **Сервер** (`1984-server`) | `python -m server.main` | `8080` (`OAUTH_SERVER_PORT`) | `logs/server.log`, `logs/server-errors.log` |
| **Бот** (`1984-bot`) | `BOT_ALONE=1 python -m bot.main` | — (Telegram polling) | `logs/bot.log`, `logs/errors.log` |
| **Assay** (`assay`, опционально) | `/opt/assay/Assay` | `5077` (`ASSAY_URLS`) | `journalctl -u assay` |
| **PostgreSQL** | `postgresql.service` | `5432` | `journalctl -u postgresql` |
| **Local Bot API** (опционально) | `telegram-bot-api` | `8081` (`TELEGRAM_BOT_API_URL`) | `journalctl -u telegram-bot-api` |
| **Caddy** (вход снаружи) | `caddy.service` | `80` / `443` → `127.0.0.1:8080` | `journalctl -u caddy` |

- **Сервер** обслуживает HTTP-маршруты Dossier (`/render/*`), OAuth (`/oauth/callback`), `/health`, WebSocket-соединения, дуэли (включая Bancho IRC) и фоновые циклы (`render_roster`, `profile_updater`, `live_tracker`, `map_checks`, `duels`). Он **не импортирует `aiogram`** и общается с Telegram через таблицу `telegram_tasks` в БД.
- **Бот** держит Telegram polling, команды, `Carrier` (выполняет задачи из `telegram_tasks`), обход участников чатов (`membership`), уведомления дуэлей (`duel_notices`) и приём/выдачу заказов рендера (`farm_orders`).

---

## 1. Подготовка окружения и `.env`

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

Файл `.env` в корне репозитория подхватывается автоматически (`config/settings.py`).

### Обязательные переменные

| Переменная | Нужна серверу | Нужна боту | Примечание |
|---|---|---|---|
| `OSU_CLIENT_ID` | да | да | osu! OAuth / API v2 |
| `OSU_CLIENT_SECRET` | да | да | osu! OAuth / API v2 |
| `OAUTH_ENCRYPTION_KEY` | да | да | Fernet-ключ для шифрования токенов (генерация ниже) |
| `TELEGRAM_BOT_TOKEN` | **нет** | да | Токен бота от `@BotFather` |

Генерация `OAUTH_ENCRYPTION_KEY`:

```bash
./venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Важные опциональные переменные

- **`RENDER_WORKER_TOKEN`** — **без него маршруты `/render/*` для Dossier вообще не подключаются** (сервер поднимет только `/health` и `/oauth/callback` и напишет в лог `no RENDER_WORKER_TOKEN: renders stay on this host`). Для работы с приложением Dossier задайте любую непустую секретную строку.
- **`RENDER_TESTER_IDS`** — список Telegram ID через запятую, кому разрешено спаривание (`*` — всем).
- **`DATABASE_URL`** — для раздельного запуска сервера и бота **нужен общий PostgreSQL**:
  ```env
  DATABASE_URL=postgresql+asyncpg://bot:PASSWORD@127.0.0.1:5432/botdata
  ```
  Если не задан, используется локальный SQLite `botdata.db` (подходит для локального одиночного запуска или тестов, но не для двух пишущих процессов сразу).
- **`OAUTH_SERVER_PORT`** — порт HTTP-сервера (по умолчанию `8080`, всегда биндится на `127.0.0.1`).
- **`OSU_OAUTH_REDIRECT_URI`** — по умолчанию `https://onenineeightfour.ignorelist.com/oauth/callback`.
- **`ASSAY_URL`** и **`ASSAY_TOKEN`** — адрес и токен `assay-server` (например, `http://127.0.0.1:5077`).
- **`TELEGRAM_BOT_API_URL`** — локальный Bot API сервер (например, `http://127.0.0.1:8081`, нужен для видео до 2 ГБ).
- **`ADMIN_IDS`** — Telegram ID администраторов через запятую.

---

## 2. Локальный запуск (ручной)

### Запустить только сервер (без бота)

```bash
./venv/bin/python -m server.main
```

Проверка, что сервер поднялся:

```bash
curl -s http://127.0.0.1:8080/health
```

Ожидаемый ответ:
- `{"ok": true, "database": true, "telegram": true}` — база доступна, запросов к боту ещё не было (или бот отвечает).
- `{"ok": true, "database": true, "telegram": false}` — сервер работает, но процесс бота не запущен (или не отвечает дольше 3 с); запросы, которым нужен Telegram, будут отдавать `503 bot asleep`, а всё остальное продолжит работать.
- HTTP `503` с `{"ok": false, "database": false}` — недоступна БД.

### Запустить раздельно сервер + бот (два терминала)

Оба процесса должны запускаться из **одного корня репозитория** (общие папки `data/render-orders`, `data/render-spool`, `data/telegram-fetch`, `data/app-videos`, `data/skins`) и смотреть в одну БД PostgreSQL. Таблицы и миграции защищены advisory-локом PostgreSQL, поэтому порядок старта не важен.

Терминал 1 — сервер:
```bash
DB_POOL_SIZE=6 DB_POOL_OVERFLOW=10 OSU_REQUEST_GAP=0.3 ./venv/bin/python -m server.main
```

Терминал 2 — бот:
```bash
BOT_ALONE=1 DB_POOL_SIZE=4 DB_POOL_OVERFLOW=6 OSU_REQUEST_GAP=0.3 ./venv/bin/python -m bot.main
```

### Запустить всё в одном процессе (старый режим / откат)

```bash
./venv/bin/python -m bot.main
```

Если нужно проверить работу очереди `telegram_tasks` внутри одного процесса перед разделением:
```bash
TELEGRAM_THROUGH_ROWS=1 ./venv/bin/python -m bot.main
```

---

## 3. Продакшен на Linux (`systemd` + `Caddy`)

Готовые конфиги лежат в [`deploy/`](../deploy/):
- [`deploy/1984-server.service`](../deploy/1984-server.service)
- [`deploy/1984-bot.service`](../deploy/1984-bot.service)
- [`deploy/Caddyfile.example`](../deploy/Caddyfile.example)
- [`assay-server/deploy/assay.service`](../assay-server/deploy/assay.service)

### Установка и переход с единого `1984.service` на два юнита

1. Обновить код и зависимости в `/root/1984` (если путь другой — поправьте `WorkingDirectory` и `ExecStart` в обоих `.service`-файлах).
2. Скопировать юниты:
   ```bash
   sudo cp deploy/1984-server.service deploy/1984-bot.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```
3. Обновить Caddy по `deploy/Caddyfile.example` — важно сохранить `lb_try_duration 20s` и `lb_try_interval 250ms`, чтобы короткий рестарт `1984-server` не ронял запросы от Dossier:
   ```caddyfile
   onenineeightfour.ignorelist.com {
       reverse_proxy 127.0.0.1:8080 {
           lb_try_duration 20s
           lb_try_interval 250ms
       }
   }
   ```
   Применить:
   ```bash
   sudo systemctl reload caddy
   ```
4. Остановить старый единый юнит (если он работал) и запустить раздельные:
   ```bash
   sudo systemctl disable --now 1984
   sudo systemctl enable --now 1984-server 1984-bot
   ```
5. Проверить статус и `/health`:
   ```bash
   sudo systemctl status 1984-server 1984-bot --no-pager
   curl -s http://127.0.0.1:8080/health
   ```

### Повседневное управление

```bash
# Перезапустить только сервер (бот и Telegram polling продолжают работать)
sudo systemctl restart 1984-server

# Перезапустить только бота (сокеты Dossier и дуэли не рвутся)
sudo systemctl restart 1984-bot

# Смотреть логи в реальном времени
tail -f logs/server.log
tail -f logs/bot.log
journalctl -u 1984-server -u 1984-bot -f
```

### Откат обратно на один процесс

```bash
sudo systemctl stop 1984-server 1984-bot
sudo systemctl enable --now 1984
```

---

## 4. Запуск `assay-server` (опционально, для pp и графиков сложности)

```bash
cd assay-server
dotnet publish src/Assay/Assay.csproj -c Release -r linux-x64 --self-contained false -o /opt/assay
/opt/assay/Assay --self-test
sudo cp deploy/assay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now assay
curl -s http://127.0.0.1:5077/health
```

В `.env` у `1984` указать `ASSAY_URL=http://127.0.0.1:5077` и (если задан в `/etc/assay.env`) `ASSAY_TOKEN=...`.

---

## 5. Диагностика и тесты

- **Дамп потребления памяти в лог** (без остановки процесса):
  ```bash
  kill -USR1 $(pgrep -f "server.main")
  kill -USR1 $(pgrep -f "bot.main")
  ```
  Отчёт по резидентной памяти, объектам и кешам запишется в `logs/server.log` или `logs/bot.log`.
- **Отключить ленивую сборку моделей `aiogram`** (если в логе бота проблемы со стартом): задать `AIOGRAM_EAGER_MODELS=1` для процесса бота.
- **Прогон тестов**:
  ```bash
  ./venv/bin/pip install -r requirements-dev.txt
  ./venv/bin/python -m pytest -q
  ```
  С PostgreSQL:
  ```bash
  TEST_DATABASE_URL=postgresql+asyncpg://bot@127.0.0.1:5432/bottest ./venv/bin/python -m pytest -q
  ```
