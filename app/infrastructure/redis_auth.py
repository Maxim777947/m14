"""Хранилище запросов на вход с атомарными переходами в Redis."""

from redis.asyncio import Redis

_CREATE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('HSET', KEYS[1], 'exchange', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""
_CLAIM = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HEXISTS', KEYS[1], 'user_id') == 1 then return 0 end
local owner = redis.call('HGET', KEYS[1], 'telegram_id')
if owner then return owner == ARGV[1] and 1 or 0 end
redis.call('HSET', KEYS[1], 'telegram_id', ARGV[1])
return 1
"""
_CONFIRM = """
if redis.call('HGET', KEYS[1], 'telegram_id') ~= ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 'user_id', ARGV[2])
return 1
"""
_EXCHANGE = """
if redis.call('HGET', KEYS[1], 'exchange') ~= ARGV[1] then return {'missing'} end
local user_id = redis.call('HGET', KEYS[1], 'user_id')
if not user_id then return {'pending'} end
redis.call('DEL', KEYS[1])
return {'confirmed', user_id}
"""


class RedisLoginStore:
    """Хранит секрет обмена, привязку к Telegram и результат регистрации."""

    def __init__(self, client: Redis) -> None:
        """Подготовить скрипты для атомарного изменения состояния."""
        self._create = client.register_script(_CREATE)
        self._claim = client.register_script(_CLAIM)
        self._confirm = client.register_script(_CONFIRM)
        self._exchange = client.register_script(_EXCHANGE)

    async def create(self, token: str, exchange_digest: str, ttl: int) -> bool:
        """Установить ключ с TTL без перезаписи существующего запроса."""
        return bool(await self._create(keys=[f"auth:telegram:{token}"], args=[exchange_digest, ttl]))

    async def claim(self, token: str, telegram_id: int) -> bool:
        """Закрепить запрос за первым отправителем и разрешить ему повтор."""
        return bool(await self._claim(keys=[f"auth:telegram:{token}"], args=[telegram_id]))

    async def confirm(self, token: str, telegram_id: int, user_id: int) -> bool:
        """Сохранить результат без продления TTL."""
        return bool(await self._confirm(keys=[f"auth:telegram:{token}"], args=[telegram_id, user_id]))

    async def exchange(self, token: str, exchange_digest: str) -> tuple[str, int | None]:
        """Прочитать и удалить подтверждённый запрос одной операцией."""
        status, *result = await self._exchange(keys=[f"auth:telegram:{token}"], args=[exchange_digest])
        return status, int(result[0]) if result else None
