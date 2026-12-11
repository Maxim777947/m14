# M14

Каркас сервиса для работы с магазинами и отзывами. Пользователь входит через Telegram и при первой регистрации получает подписку `trial` на пять дней.

## Запуск локально

1. Скопируйте `.env.example` в `.env`.
2. Заполните `BOT_USERNAME` (без `@`) и `BOT_TOKEN`. Задайте пароль администратора и два независимых секрета для `JWT_SECRET` и `ADMIN_SESSION_SECRET`. Каждый секрет можно сгенерировать командой `openssl rand -hex 32`.
3. Выполните `docker compose up --build`.

API применяет миграции при запуске. Swagger доступен по адресу [localhost:8000/docs](http://localhost:8000/docs), SQLAdmin — по адресу [localhost:8000/admin](http://localhost:8000/admin). В админ-панели доступны поиск пользователей, просмотр подписок, изменение тарифа и срока действия. Даты в форме подписки вводятся по UTC. При размещении за HTTPS выставьте `ADMIN_HTTPS_ONLY=true`.

PostgreSQL и Redis доступны внутри сети Compose. `worker-reviews` слушает очередь `reviews`. Обработчики синхронизации и автоответов добавляются вместе с бизнес-логикой отзывов.

## Вход через Telegram

1. `POST /auth/telegram/start` возвращает `token`, `exchange_secret`, `telegram_url` и `expires_in` (по умолчанию 300 секунд). Клиент сохраняет `token` и `exchange_secret` у себя и открывает `telegram_url`.
2. В личном чате пользователь нажимает **Start**. Бот привязывает запрос к Telegram ID, регистрирует пользователя при первом входе и подтверждает запрос. Повторный вход обновляет профиль и сохраняет действующую подписку.
3. Клиент отправляет `POST /auth/telegram/exchange` с JSON `{"token":"…","exchange_secret":"…"}`. Ответ `202` означает, что подтверждение ещё не поступило. Ответ `200` содержит `access_token` и `token_type`. Ответ `404` означает, что запрос недоступен. Успешный обмен погашает запрос.
4. `GET /auth/me` с заголовком `Authorization: Bearer <access_token>` возвращает профиль. Срок JWT по умолчанию составляет один час.

## Разработка

Нужны Python 3.12 и `uv`.

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
```

Длина строки в Python — до 120 символов. Добавляйте docstring к модулям, классам и функциям. Дерево файлов в README можно обновить командой `uv run python scripts/update_readme_tree.py`.

Для запуска Python-процессов вне Compose укажите адреса доступных PostgreSQL и Redis через `DATABASE_URL` (с драйвером `postgresql+asyncpg`) и `REDIS_URL`.

```sh
uv run alembic upgrade head
uv run uvicorn app.main:create_app --factory --reload
uv run python -m app.bot
uv run taskiq worker app.worker:broker --workers 1
```

Номера миграций идут последовательно. Для следующей миграции используйте `uv run alembic revision --autogenerate --rev-id 0002 -m "Description"` и проверьте сгенерированный SQL.

### Структура проекта

```
app/
├── domain/           # Доменные данные, правила и порты
├── application/      # Сценарии авторизации
├── infrastructure/   # PostgreSQL, Redis и реализация JWT
├── adapters/         # FastAPI, SQLAdmin и Telegram
├── container.py      # Сборка зависимостей
├── main.py           # Точка входа API
├── bot.py            # Точка входа бота
└── worker.py         # Точка входа Taskiq
alembic/              # Миграции PostgreSQL
```

Сценарии приложения зависят от домена. Транспортные адаптеры получают сценарии при сборке в `app/container.py`. Репозитории и сервисы инфраструктуры реализуют доменные порты.
