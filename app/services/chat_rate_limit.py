from redis.exceptions import RedisError

from app.core.chat_limits import (
    CHAT_RATE_WINDOW_SECONDS,
    CHAT_REQUEST_MESSAGE_LIMIT,
    CHAT_USER_MESSAGE_LIMIT,
)

from app.core.redis_async import redis_async_client


# we have combined Python with a tiny Lua script that runs directly inside Redis.
async def check_fixed_window_limit(
    key: str,
    limit: int,
) -> bool:

    script = """
    local count = redis.call("INCR", KEYS[1])

    if count == 1 then
        redis.call("EXPIRE", KEYS[1], ARGV[2])
        end

    if count > tonumber(ARGV[1]) then
        return 0
    end

    return 1
    """

    result = await redis_async_client.eval(
        script,
        1,
        key,
        limit,
        CHAT_RATE_WINDOW_SECONDS,
    )

    return bool(result)


"""we are using Fixed Window Rate Limiting but this is just a basic we can upfate it to Sliding Window or Token Bucket,
The issue with this implementations is :boundary burst problem:

If your limit is 10 messages per minute, a user could send 10 messages at 12:00:59 (end of window 1)
and another 10 messages at 12:01:01 (start of window 2)—effectively sending 20 messages in 2 seconds."""


async def check_chat_rate_limits(
    request_id: int,
    user_id: int,
) -> tuple[bool, str | None]:

    user_key = f"chat:rate:user:{user_id}"

    request_key = f"chat:rate:request:{request_id}"

    try:
        user_allowed = await check_fixed_window_limit(
            key=user_key,
            limit=CHAT_USER_MESSAGE_LIMIT,
        )

        if not user_allowed:
            return (
                False,
                "You are sending messages too quickly.",
            )

        request_allowed = await check_fixed_window_limit(
            key=request_key,
            limit=CHAT_REQUEST_MESSAGE_LIMIT,
        )

        if not request_allowed:
            return (
                False,
                "This conversation is receiving messages " "too quickly.",
            )

    except RedisError:
        return (
            False,
            "Chat rate limiting is temporarily unavailable.",
        )

    return True, None
