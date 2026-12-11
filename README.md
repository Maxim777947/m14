# M14

Каркас сервиса для работы с магазинами и отзывами. Пользователь входит через Telegram и при первой регистрации получает подписку `trial` на пять дней.

## Запуск локально

1. Скопируйте `.env.example` в `.env`.
2. Заполните `POSTGRES_PASSWORD`, `BOT_USERNAME` (без `@`) и `BOT_TOKEN`. При необходимости поменяйте `POSTGRES_USER` и `POSTGRES_DB`. Задайте пароль администратора и два независимых секрета для `JWT_SECRET` и `ADMIN_SESSION_SECRET`. Каждый секрет можно сгенерировать командой `openssl rand -hex 32`.
3. Выполните `docker compose up --build`.

API применяет миграции при запуске. Swagger доступен по адресу [localhost:8000/docs](http://localhost:8000/docs), SQLAdmin — по адресу [localhost:8000/admin](http://localhost:8000/admin). В админ-панели доступны поиск пользователей, просмотр подписок, изменение тарифа и срока действия. Даты в форме подписки вводятся по UTC. При размещении за HTTPS выставьте `ADMIN_HTTPS_ONLY=true`.

PostgreSQL и Redis доступны внутри сети Compose. PostgreSQL использует `POSTGRES_DB`, `POSTGRES_USER` и `POSTGRES_PASSWORD` для инициализации пустого тома. Из этих значений в `.env` собирается `DATABASE_URL` для API, бота и Alembic. При повторном запуске используйте учётные данные существующей базы. Если имя пользователя или пароль содержат зарезервированные символы URL, укажите в `DATABASE_URL` их percent-encoded значения. `worker-reviews` слушает очередь `reviews` и выполняет импорт карточек.

## Магазины и каталог

Для подключения магазинов сгенерируйте ключ командой
`uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
и задайте его в `SHOP_FERNET_KEY` для API и Taskiq. Храните этот ключ вместе с остальными секретами окружения
и используйте то же значение после перезапуска, чтобы сохранялась возможность расшифровать ключи магазинов.

- `/api/v1/shops` управляет подключениями Wildberries и Ozon. Для Ozon нужен Client ID.
  Песочница WB выбирается при подключении и требует тестового токена.
- API проверяет доступ к каталогу при подключении и замене ключа. Первичный импорт выполняет Taskiq,
  а `POST /api/v1/shops/{shop_id}/sync` запускает повторный импорт.
- `GET /api/v1/products` выдаёт каталог владельца с фильтрами `q` по артикулу и `shop_id` по магазину.
  `PATCH /api/v1/products/{product_id}` сохраняет `seo_keywords`. Повторный импорт сохраняет эти фразы.

### Локальный деморежим

Добавьте `MARKETPLACE_MOCK_MODE=true` в `m14/.env` и перезапустите FastAPI и Taskiq.
При запуске вне Compose базе нужна миграция `0002` (`uv run alembic upgrade head`).
При работе через Compose соберите и обновите сервисы `api` и `worker-reviews`.

Войдите в кабинет и в разделе «Магазины» добавьте демомагазин WB или Ozon. Достаточно выбрать площадку
и указать название. Taskiq импортирует три тестовые карточки. В разделе «Товары» можно искать, например,
`WB-DEMO-001` или `OZON-DEMO-001`, открывать редактор SEO-фраз и проверять повторную синхронизацию.

Режим использует обычный вход и PostgreSQL. В Redis задачи идут в отдельную очередь `catalog-mock`.
Ключи маркетплейсов и `SHOP_FERNET_KEY` для деморежима не требуются. Демоданные видны только при
включённом режиме и сохраняются между перезапусками. По умолчанию режим выключен.

## Вход через Telegram

1. `POST /auth/telegram/start` возвращает `token`, `exchange_secret`, `telegram_url` и `expires_in` (по умолчанию 300 секунд). Клиент сохраняет `token` и `exchange_secret` у себя и открывает `telegram_url`.
2. В личном чате пользователь нажимает **Start**. Бот привязывает запрос к Telegram ID, регистрирует пользователя при первом входе и подтверждает запрос. Повторный вход обновляет профиль и сохраняет действующую подписку.
3. Клиент отправляет `POST /auth/telegram/exchange` с JSON `{"token":"…","exchange_secret":"…"}`. Ответ `202` означает, что подтверждение ещё не поступило. Ответ `200` содержит `access_token` и `token_type`. Ответ `404` означает, что запрос недоступен. Успешный обмен погашает запрос.
4. `GET /auth/me` с заголовком `Authorization: Bearer <access_token>` возвращает профиль. Срок JWT по умолчанию составляет один час.
5. `GET /account/usage` с тем же заголовком возвращает тариф, срок подписки, остаток дней и число ответов с начала месяца UTC. Поле `replies_limit` содержит `null`, пока лимиты тарифов не заданы.

## Разработка

Нужны Python 3.12 и `uv`.

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
```

Длина строки в Python — до 120 символов. Добавляйте docstring к модулям, классам и функциям. Дерево файлов в README можно обновить командой `uv run python scripts/update_readme_tree.py`.

Для запуска Python-процессов вне Compose передайте `DATABASE_URL` и `REDIS_URL` с адресами доступных баз. Используйте драйвер `postgresql+asyncpg` в `DATABASE_URL`.

Сначала примените миграции командой `uv run alembic upgrade head`. Затем запустите процессы в отдельных терминалах.

- FastAPI — `uv run uvicorn app.main:create_app --factory --reload`
- Telegram-бот — `uv run python -m app.bot`. Этот процесс принимает команды `/start` и подтверждает вход.
- Taskiq — `uv run taskiq worker app.worker:broker --workers 1`

Номера миграций идут последовательно. Для следующей миграции используйте `uv run alembic revision --autogenerate --rev-id 0003 -m "Description"` и проверьте сгенерированный SQL.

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
