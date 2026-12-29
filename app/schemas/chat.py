from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.core.chat_limits import (
    MAX_CHAT_CLIENT_ID_CHARS,
    MAX_CHAT_MESSAGE_CHARS,
    MAX_CHAT_FRAME_BYTES
)
import json


class ChatMessageCreate(BaseModel):
    client_message_id: str = Field(..., min_length=1, max_length=MAX_CHAT_CLIENT_ID_CHARS)
    message_text: str = Field(..., min_length=1, max_length=MAX_CHAT_MESSAGE_CHARS)

    model_config = ConfigDict(from_attributes=True)


    @field_validator("client_message_id", "message_text")
    @classmethod
    def validate_text_fields(cls, value:str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("This field cannot be empty or whitespace only.")

        return value


class ChatMessageResponse(BaseModel):
    id: int
    request_id: int
    sender_user_id: int
    message_text: str
    client_message_id: str
    created_at: datetime
    read_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ChatTicketResponse(BaseModel):
    ticket: str
    expires_in: int


class ChatUnreadConversationCount(BaseModel):
    request_id: int
    unread_count: int


class ChatUnreadCountsResponse(BaseModel):
    total_unread: int
    conversations: list[ChatUnreadConversationCount]


class ChatReadReceiptResponse(BaseModel):
    request_id: int
    reader_user_id: int
    messages_marked_read: int
    read_through_message_id: Optional[int] = None
    read_at: Optional[datetime] = None

    
