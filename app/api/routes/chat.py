from typing import Optional
import asyncio
import json
from pydantic import ValidationError
from fastapi import APIRouter, Depends, Path, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from fastapi.exceptions import WebSocketRequestValidationError

from app.core.deps import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.chat import (
    ChatMessageResponse,
    ChatTicketResponse,
    ChatMessageCreate,
    ChatReadReceiptResponse,
    ChatUnreadCountsResponse,
)
from app.services.chat_service import (
    get_chat_messages,
    create_chat_message,
    get_unread_chat_counts,
    mark_chat_messages_as_read,
)
from app.services.chat_ticket_service import (
    create_chat_ticket,
    verify_and_consume_chat_ticket,
)
from app.services.chat_connection_manager import chat_manager
from app.services.chat_pubsub import publish_chat_event
from app.services.chat_reliability import (
    HEARTBEAT_TIMEOUT_SECONDS,
    send_heartbeat,
)
from app.services.chat_presence import (
    mark_chat_user_offline,
    mark_chat_user_online,
    presence_heartbeat,
)
from app.services.chat_connection_limit import (
    acquire_chat_connection,
    refresh_chat_connection,
    release_chat_connection,
)
from app.core.chat_limits import MAX_CHAT_FRAME_BYTES
from app.services.chat_rate_limit import (
    check_chat_rate_limits,
)

router = APIRouter(prefix="/chat", tags=["Chat"])


@router.get(
    "/requests/{request_id}/messages",
    response_model=list[ChatMessageResponse],
)
def read_chat_messages(
    request_id: int = Path(..., gt=0, description="Blood request ID"),
    limit: int = Query(50, ge=1, le=100, description="Number of messages to return"),
    before_id: Optional[int] = Query(
        None, gt=0, description="Return messages older than this message ID"
    ),
    after_id: Optional[int] = Query(
        None, gt=0, description="Return messages newer than this message ID"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return get_chat_messages(
        db=db,
        request_id=request_id,
        current_user=current_user,
        limit=limit,
        before_id=before_id,
        after_id=after_id,
    )


@router.post(
    "/requests/{request_id}/ticket",
    response_model=ChatTicketResponse,
)
def create_websocket_ticket(
    request_id: int = Path(
        ...,
        gt=0,
        description="Blood request ID",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return create_chat_ticket(
        db=db,
        request_id=request_id,
        current_user=current_user,
    )


@router.websocket("/requests/{request_id}")
async def chat_websocket(
    websocket: WebSocket,
    request_id: int,
    ticket: str = Query(..., min_length=20),
    db: Session = Depends(get_db),
):
    pubsub_ready = getattr(
        websocket.app.state,
        "chat_pubsub_ready",
        None,
    )

    if pubsub_ready is None or not pubsub_ready.is_set():
        await websocket.close(
            code=1013,
            reason="Chat delivery is temporarily unavailable.",
        )
        return

    try:
        current_user = verify_and_consume_chat_ticket(
            db=db,
            request_id=request_id,
            ticket=ticket,
        )
    except Exception:
        await websocket.close(code=1008, reason="Unauthorized chat connection")
        return

    try:
        connection_id = await acquire_chat_connection(current_user.id)
    except Exception:
        await websocket.close(
            code=1013,
            reason="Chat connections are temporarily unavailable.",
        )
        return

    if connection_id is None:
        await websocket.close(
            code=1008,
            reason="Maximum chat connections reached.",
        )
        return

    # added after creation of chat manager
    await chat_manager.connect(
        request_id=request_id, user_id=current_user.id, websocket=websocket
    )

    # added while creating is user online feature
    await mark_chat_user_online(
        request_id=request_id,
        user_id=current_user.id,
    )

    presence_task = asyncio.create_task(
        presence_heartbeat(
            request_id=request_id,
            user_id=current_user.id,
        )
    )
    # after improvement we added: Pass the WebSocket to the renewal task
    connection_lease_task = asyncio.create_task(
        refresh_chat_connection(
            user_id=current_user.id,
            connection_id=connection_id,
            websocket=websocket,
        )
    )

    # checks health
    heartbeat_task = asyncio.create_task(send_heartbeat(websocket))

    try:
        await websocket.send_json(
            {"type": "connected", "request_id": request_id, "user_id": current_user.id}
        )

        while True:

            received = await asyncio.wait_for(
                websocket.receive(),
                timeout=HEARTBEAT_TIMEOUT_SECONDS,
            )
            if received["type"] == "websocket.disconnect":
                break

            if received["type"] != "websocket.receive":
                continue

            raw_text = received.get("text")
            # below is added to check if frame size is correct.
            if raw_text is None:
                await websocket.send_json(
                    {
                        "type": "error",
                        "detail": "Binary WebSocket frames are not supported.",
                    }
                )
                continue

            if len(raw_text.encode("utf-8")) > (MAX_CHAT_FRAME_BYTES):
                await websocket.send_json(
                    {
                        "type": "error",
                        "detail": "Chat frame is too large.",
                    }
                )
                continue

            try:
                raw_message = json.loads(raw_text)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "detail": "Invalid JSON"})
                continue

            if not isinstance(raw_message, dict):
                await websocket.send_json(
                    {
                        "type": "error",
                        "detail": "Message must be a JSON object.",
                    }
                )
                continue

            if raw_message.get("type") == "pong":
                continue

            if raw_message.get("type") == "typing":
                await publish_chat_event(
                    request_id=request_id,
                    event={
                        "type": "typing",
                        "request_id": request_id,
                        "user_id": current_user.id,
                        "is_typing": bool(raw_message.get("is_typing", False)),
                    },
                )
                continue

            try:
                message_data = ChatMessageCreate.model_validate(raw_message)
            except ValidationError:
                await websocket.send_json(
                    {
                        "type": "error",
                        "detail": "Invalid chat message.",
                    }
                )
                continue

            allowed, rate_limit_error = await check_chat_rate_limits(
                request_id=request_id,
                user_id=current_user.id,
            )

            if not allowed:
                await websocket.send_json(
                    {
                        "type": "error",
                        "detail": rate_limit_error,
                        "code": "RATE_LIMITED",
                    }
                )
                continue

            saved_message, was_created = create_chat_message(
                db=db,
                request_id=request_id,
                current_user=current_user,
                message_data=message_data,
            )

            await websocket.send_json(
                {
                    "type": "message_ack",
                    "request_id": request_id,
                    "client_message_id": message_data.client_message_id,
                    "message_id": saved_message.id,
                    "status": "saved",
                }
            )

            if not was_created:
                continue

            message_payload = ChatMessageResponse.model_validate(
                saved_message
            ).model_dump(mode="json")

            # below await part added after pubsub application, earlier it was chat_manager.broadcast()
            published = await publish_chat_event(
                request_id=request_id,
                event={
                    "type": "message",
                    "request_id": request_id,
                    "message": message_payload,
                },
            )

            if not published:
                await websocket.send_json(
                    {
                        "type": "delivery_pending",
                        "message_id": saved_message.id,
                        "detail": (
                            "Message was saved. Live delivery is delayed; "
                            "reload chat history."
                        ),
                    }
                )

    except WebSocketDisconnect:
        pass

    finally:
        heartbeat_task.cancel()
        presence_task.cancel()
        connection_lease_task.cancel()

        await asyncio.gather(
            heartbeat_task,
            presence_task,
            connection_lease_task,
            return_exceptions=True,
        )

        await release_chat_connection(
            user_id=current_user.id,
            connection_id=connection_id,
        )

        chat_manager.disconnect(
            request_id=request_id,
            user_id=current_user.id,
            websocket=websocket,
        )

        if not chat_manager.is_user_connected(
            request_id=request_id,
            user_id=current_user.id,
        ):
            await mark_chat_user_offline(
                request_id=request_id,
                user_id=current_user.id,
            )


"""
What this endpoint currently does: 
Receive ticket
  -> Verify ticket
  -> Consume ticket
  -> Validate user
  -> Validate request
  -> Validate chat authorization
  -> Accept WebSocket
  -> Send connected event
  This is the secure connection stage. It does not send chat messages yet.
  Message persistence and broadcasting come next with the connection manager.
"""

""" {These are the changes made later in improvement}
Heartbeat task starts when the socket connects
Pong messages are ignored as chat messages
No message for 60 seconds closes the connection
Heartbeat task is cancelled on disconnect
Socket is removed from the manager
"""


@router.get(
    "/unread-counts",
    response_model=ChatUnreadCountsResponse,
)
def read_unread_chat_counts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return get_unread_chat_counts(
        db=db,
        current_user=current_user,
    )


@router.post(
    "/requests/{request_id}/read",
    response_model=ChatReadReceiptResponse,
)
async def mark_messages_read(
    request_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    receipt = mark_chat_messages_as_read(
        db=db,
        request_id=request_id,
        current_user=current_user,
    )

    if receipt["messages_marked_read"] > 0:
        await publish_chat_event(
            request_id=request_id,
            event={
                "type": "read_receipt",
                **receipt,
                "read_at": receipt["read_at"].isoformat(),
            },
        )

    return receipt


"""The GET endpoint gives the frontend unread badges.
The POST endpoint marks the other person’s messages read and publishes a read_receipt event so their open chat can update immediately."""
