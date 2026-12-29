import asyncio
from secrets import token_urlsafe
import logging
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from redis.exceptions import RedisError

from app.core.chat_limits import (
    CHAT_CONNECTION_LEASE_SECONDS,
    CHAT_CONNECTION_RENEW_SECONDS,
    CHAT_MAX_CONNECTIONS_PER_USER,
)
from app.core.redis_async import redis_async_client

logger = logging.getLogger(__name__)


def get_connection_key(user_id: int) -> str:
    return f"chat:connections:{user_id}"


async def acquire_chat_connection(user_id: int) -> str | None:
    connection_id = token_urlsafe(16)
    key = get_connection_key(user_id)

    script = """
    local redis_time = redis.call("TIME")
    local now_ms = (
        tonumber(redis_time[1]) * 1000
        + math.floor(tonumber(redis_time[2]) / 1000)
    )
    local expires_at = now_ms + tonumber(ARGV[2]) * 1000

    redis.call(
        "ZREMRANGEBYSCORE",
        KEYS[1],
        "-inf",
        now_ms
    )

    local active_connections = redis.call("ZCARD", KEYS[1])

    if active_connections >= tonumber(ARGV[1]) then
        return 0
    end

    redis.call("ZADD", KEYS[1], expires_at, ARGV[3])
    redis.call("EXPIRE", KEYS[1], ARGV[2])

    return 1
    """

    result = await redis_async_client.eval(
        script,
        1,
        key,
        CHAT_MAX_CONNECTIONS_PER_USER,
        CHAT_CONNECTION_LEASE_SECONDS,
        connection_id,
    )

    if not bool(result):
        return None

    return connection_id


async def refresh_chat_connection(
    user_id: int,
    connection_id: str,
    websocket: WebSocket,
) -> None:
    key = get_connection_key(user_id)

    script = """
    local redis_time = redis.call("TIME")
    local now_ms = (
        tonumber(redis_time[1]) * 1000
        + math.floor(tonumber(redis_time[2]) / 1000)
    )
    local expires_at = now_ms + tonumber(ARGV[2]) * 1000

    redis.call(
        "ZREMRANGEBYSCORE",
        KEYS[1],
        "-inf",
        now_ms
    )

    if redis.call("ZSCORE", KEYS[1], ARGV[1]) then
        redis.call("ZADD", KEYS[1], expires_at, ARGV[1])
        redis.call("EXPIRE", KEYS[1], ARGV[2])
        return 1
    end

    return 0
    """

    while True:
        await asyncio.sleep(CHAT_CONNECTION_RENEW_SECONDS)

        try:
            renewed = await redis_async_client.eval(
                script,
                1,
                key,
                connection_id,
                CHAT_CONNECTION_LEASE_SECONDS,
            )
        except RedisError:
            # earlier it was just return statement here but we needed connection-lease renewal failure handling
            logger.exception(
                "Could not renew chat connection lease", extra={"user_id": user_id}
            )

            try:
                await websocket.close(
                    code=1013,
                    reason="Chat service temporarily unavailable.",
                )

            except (RuntimeError, WebSocketDisconnect):
                pass

            return

        if not renewed:
            logger.warning(
                "Chat connection lease was missing",
                extra={"user_id": user_id},
            )

            try:
                await websocket.close(
                    code=1013,
                    reason="Chat connection lease expired.",
                )

            except (RuntimeError, WebSocketDisconnect):
                pass

            return


async def release_chat_connection(
    user_id: int,
    connection_id: str,
) -> None:
    key = get_connection_key(user_id)

    try:
        await redis_async_client.zrem(
            key,
            connection_id,
        )

        if await redis_async_client.zcard(key) == 0:
            await redis_async_client.delete(key)
    except RedisError:
        return
