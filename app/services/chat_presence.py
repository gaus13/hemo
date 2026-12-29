import asyncio
import logging

from redis.exceptions import RedisError

from app.core.redis_async import redis_async_client
from app.services.chat_pubsub import publish_chat_event

logger = logging.getLogger(__name__)

PRESENCE_TTL_SECONDS = 60
PRESENCE_REFRESH_SECONDS = 25

def get_presence_key(request_id: int, user_id: int) -> str:
    return f"chat:presence:{request_id}:{user_id}"


async def mark_chat_user_online(
    request_id: int,
    user_id: int,
) -> None:
    try:
        await redis_async_client.set(
            get_presence_key(request_id, user_id),
            "online",
            ex=PRESENCE_TTL_SECONDS,
        )
    except RedisError:
        logger.exception(
            "Could not set chat presence online",
            extra={
                "request_id": request_id,
                "user_id": user_id,
            },
        )
        return

    published = await publish_chat_event(
        request_id=request_id,
        event={
            "type": "presence",
            "request_id": request_id,
            "user_id": user_id,
            "status": "online",
        },
    )

    if not published:
        logger.warning(
           "Could not publish chat presence event",
           extra={
               "request_id": request_id,
                "user_id": user_id,
                "status": "online",
           },
        )


async def refresh_chat_user_presence(
    request_id: int,
    user_id: int,
) -> None:
    try:
        await redis_async_client.expire(
            get_presence_key(request_id, user_id),
            PRESENCE_TTL_SECONDS,
        )

    except RedisError:
        logger.debug(
            "Could not refresh chat presence",
            extra={
                "request_id": request_id,
                "user_id": user_id,
            },
        )



async def mark_chat_user_offline(
    request_id: int,
    user_id: int,
) -> None:
    try:
        await redis_async_client.delete(
            get_presence_key(request_id, user_id)
        )

    except RedisError:
        logger.exception(
            "Could not remove chat presence",
            extra={
                "request_id": request_id,
                "user_id": user_id,
            },
        )
        return

    published = await publish_chat_event(
        request_id=request_id,
        event={
            "type": "presence",
            "request_id": request_id,
            "user_id": user_id,
            "status": "offline"
        },
    )

    if not published:
        logger.warning(
            "Could not publish chat presence event",
            extra={
                "request_id": request_id,
                "user_id": user_id,
                "status": "offline",
            },
        )


async def presence_heartbeat(
    request_id: int,
    user_id: int,
) -> None:
    while True:
        await asyncio.sleep(PRESENCE_REFRESH_SECONDS)
        await refresh_chat_user_presence(
            request_id=request_id,
            user_id=user_id,
        )