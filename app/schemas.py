from pydantic import BaseModel, EmailStr, ConfigDict
from datetime import datetime
from uuid import UUID


class UserCreate(BaseModel):
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    
    id: UUID
    email: str
    created_at: datetime


class Token(BaseModel):
    access_token: str
    token_type: str


class MessageCreate(BaseModel):
    body: str


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    
    id: UUID
    user_id: UUID
    body: str
    created_at: datetime
    updated_at: datetime


class FriendshipCreate(BaseModel):
    user_id: UUID


class FriendshipResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    
    id: UUID
    user_id: UUID
    friend_id: UUID
    created_at: datetime


class LikeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    
    id: UUID
    message_id: UUID
    user_id: UUID
    created_at: datetime
