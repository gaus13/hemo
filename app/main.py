import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request

from app.api import api_router
from app.config import settings
from app.core.redis_async import redis_async_client
from app.services.chat_pubsub import run_chat_pubsub_listener
from app.services.chat_connection_manager import chat_manager


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.chat_pubsub_ready = asyncio.Event()

    # pubsub_ready = asyncio.Event()
    pubsub_task = asyncio.create_task(run_chat_pubsub_listener(app.state.chat_pubsub_ready))

    try:
        yield
    finally:
        pubsub_task.cancel()

        await asyncio.gather(pubsub_task, return_exceptions=True)

        # This prevents the server from abandoning active WebSocket connections during deployment or restart.
        await chat_manager.close_all()

        await redis_async_client.aclose()


app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(api_router)


@app.get("/")
def root():
    return {"message": "Blood Donation API is running"}


@app.get("/health")
def health(request: Request):
    pubsub_ready = request.app.state.chat_pubsub_ready.is_set()

    return {
        "status": "healthy" if pubsub_ready else "degraded",
         "chat_pubsub": "ready" if pubsub_ready else "unavailable",
        }


"WHAT IS THIS LIFESPAN AND WHY IS IT NEEDED????"
