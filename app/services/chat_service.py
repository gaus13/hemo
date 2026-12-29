from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from datetime import datetime, timezone

from sqlalchemy import func, or_
from app.models.bloodrequest import BloodRequest
from app.models.donor import DonorProfile
from app.models.requester import RequesterProfile
from app.models.enums import RequestStatus
from app.models.chat_message import ChatMessage
from app.services.chat_access import get_authorized_chat_request, CHAT_ACCESS_STATUSES
from app.models.user import User
from app.schemas.chat import ChatMessageCreate
from fastapi import HTTPException


def get_chat_messages(
    db: Session,
    request_id: int,
    current_user: User,
    limit: int = 50,
    before_id: Optional[int] = None,
    after_id: Optional[int] = None,
) -> list[ChatMessage]:
    blood_request = get_authorized_chat_request(
        db=db,
        request_id=request_id,
        current_user=current_user,
    )

    query = db.query(ChatMessage).filter(ChatMessage.request_id == blood_request.id)

    if before_id is not None and after_id is not None:
        raise HTTPException(
            status_code=400, detail="Use either before_id or after_id not both"
        )
    if before_id is not None:
        query = query.filter(ChatMessage.id < before_id)

    if after_id is not None:
        query = query.filter(ChatMessage.id > after_id)

    messages = query.order_by(ChatMessage.id.desc()).limit(limit).all()

    return list(reversed(messages))


def create_chat_message(
    db: Session, request_id: int, current_user: User, message_data: ChatMessageCreate
) -> tuple[ChatMessage, bool]:

    get_authorized_chat_request(db=db, request_id=request_id, current_user=current_user)

    existing_message = (
        db.query(ChatMessage)
        .filter(
            ChatMessage.sender_user_id == current_user.id,
            ChatMessage.client_message_id == message_data.client_message_id,
        )
        .first()
    )

    if existing_message is not None:
        return existing_message, False

    message = ChatMessage(
        request_id=request_id,
        sender_user_id=current_user.id,
        message_text=message_data.message_text,
        client_message_id=message_data.client_message_id,
    )

    db.add(message)

    try:
        db.commit()
        db.refresh(message)
    except IntegrityError:
        db.rollback()

        existing_message = (
            db.query(ChatMessage)
            .filter(
                ChatMessage.sender_user_id == current_user.id,
                ChatMessage.client_message_id == message_data.client_message_id,
            )
            .first()
        )

        if existing_message is None:
            raise

        return existing_message, False

    return message, True
"""That bool matters on reconnect: if the client retries a message the server already saved, the server can acknowledge it without broadcasting it as a new message again."""


def get_unread_chat_counts(
    db: Session,
    current_user: User,
) -> dict:
    participant_requests = (
        db.query(ChatMessage.request_id, func.count(ChatMessage.id))
        .join(
            BloodRequest,
            ChatMessage.request_id == BloodRequest.id,
        )
        .outerjoin(
            RequesterProfile,
            BloodRequest.requester_id == RequesterProfile.id
        )
        .outerjoin(
            DonorProfile,
            BloodRequest.matched_donor_id == DonorProfile.id,
        )
        .filter(
            or_(
                RequesterProfile.user_id == current_user.id,
                DonorProfile.user_id == current_user.id,
            ),
            BloodRequest.status.in_(CHAT_ACCESS_STATUSES),
            ChatMessage.sender_user_id != current_user.id,
            ChatMessage.read_at.is_(None),
        )
        .group_by(ChatMessage.request_id)
        .all()
    )

    conversations = [
        {
            "request_id": request_id,
            "unread_count": unread_count,
        }
        for request_id, unread_count in participant_requests
    ]

    return {
        "total_unread": sum(
            item["unread_count"] for item in conversations
        ),
        "conversations": conversations,
    }


def mark_chat_messages_as_read(
    db: Session,
    request_id: int,
    current_user: User,
) -> dict:
    get_authorized_chat_request(
        db=db,
        request_id=request_id,
        current_user=current_user,
    )

    unread_messages = db.query(ChatMessage).filter(
        ChatMessage.request_id == request_id,
        ChatMessage.sender_user_id != current_user.id,
        ChatMessage.read_at.is_(None),
    )

    messages_marked_read = unread_messages.count()
    read_through_message_id = unread_messages.with_entities(
        func.max(ChatMessage.id)
    ).scalar()

    if messages_marked_read == 0:
        return {
            "request_id": request_id,
            "reader_user_id": current_user.id,
            "messages_marked_read": 0,
            "read_through_message_id": None,
            "read_at": None,
        }

    # The existing database column stores naive timestamps; store UTC.
    read_at_utc = datetime.now(timezone.utc)
    database_timestamp = read_at_utc.replace(tzinfo=None)

    unread_messages.update(
        {ChatMessage.read_at: database_timestamp},
        synchronize_session=False,
    )
    db.commit()

    return {
        "request_id": request_id,
        "reader_user_id": current_user.id,
        "messages_marked_read": messages_marked_read,
        "read_through_message_id": read_through_message_id,
        "read_at": read_at_utc,
    }