import uuid
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, EmailStr, Field, ConfigDict

# Common base schema properties
class UserBase(BaseModel):
    email: EmailStr
    name: str
    subscription_plan: Optional[str] = "free"

# Inbound creation schema
class UserCreate(BaseModel):
    # No subscription_plan here: new accounts always start on Free, upgrades go through checkout.
    email: EmailStr
    name: str
    password: str = Field(..., min_length=8, description="User password (min 8 characters)")

# Inbound update schema
class UserUpdate(BaseModel):
    email: Optional[EmailStr] = None
    name: Optional[str] = None
    password: Optional[str] = None
    subscription_plan: Optional[str] = None

# Outbound database model representation
class UserResponse(UserBase):
    user_id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    is_verified: bool
    is_admin: bool = False

    model_config = ConfigDict(from_attributes=True)

# Token structures
class Token(BaseModel):
    access_token: str
    token_type: str
    user: Optional[UserResponse] = None

class TokenData(BaseModel):
    user_id: Optional[uuid.UUID] = None

# New Verification and Password Reset Schemas
class EmailVerifyRequest(BaseModel):
    # The code is only checked against this account, so it can't be brute-forced globally.
    email: EmailStr
    token: str

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    token: str
    new_password: str = Field(..., min_length=8, description="New password (min 8 characters)")

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8, description="New password (min 8 characters)")
    confirm_password: str

class GoogleAuthRequest(BaseModel):
    id_token: str


