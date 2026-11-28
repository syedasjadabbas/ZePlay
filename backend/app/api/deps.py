import uuid
from typing import Optional
from fastapi import Depends, HTTPException, status, Query
from fastapi.security import OAuth2PasswordBearer
from jose import jwt, JWTError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.config import settings
from app.core.security import ACCESS_SCOPE, PLAYBACK_SCOPE
from app.database import get_db
from app.models.user import User

reusable_oauth2 = OAuth2PasswordBearer(
    tokenUrl="/api/auth/login",
    auto_error=False
)


def _credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _decode_token(auth_token: str) -> dict:
    try:
        payload = jwt.decode(
            auth_token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
        uuid.UUID(str(payload.get("sub")))
    except (JWTError, ValueError, TypeError):
        raise _credentials_exception()
    return payload


async def _load_active_user(db: AsyncSession, user_id_str: str) -> User:
    result = await db.execute(select(User).filter(User.user_id == uuid.UUID(user_id_str)))
    user = result.scalars().first()
    if user is None:
        raise _credentials_exception()
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been disabled."
        )
    return user


async def get_current_user(
    header_token: Optional[str] = Depends(reusable_oauth2),
    db: AsyncSession = Depends(get_db)
) -> User:
    """Validate the account access token sent in the Authorization header.

    Tokens in query strings are not accepted here; media URLs use short-lived
    playback tokens instead (see get_stream_user).
    """
    if not header_token:
        raise _credentials_exception()
    payload = _decode_token(header_token)
    # Tokens issued before scopes existed carry no scope and are account tokens.
    if payload.get("scope", ACCESS_SCOPE) != ACCESS_SCOPE:
        raise _credentials_exception()
    return await _load_active_user(db, payload["sub"])


async def get_current_admin_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Dependency to validate that current user has administrative privileges."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The user does not have administrative privileges."
        )
    return current_user


async def _require_premium(db: AsyncSession, user: User) -> User:
    """Allow admins and users with an active Premium subscription record."""
    if user.is_admin:
        return user

    from app.models.user_subscription import UserSubscription
    from app.models.subscription_plan import SubscriptionPlan
    sub_result = await db.execute(
        select(UserSubscription)
        .join(SubscriptionPlan)
        .filter(
            UserSubscription.user_id == user.user_id,
            UserSubscription.status == "active",
            SubscriptionPlan.name == "premium"
        )
    )
    # The legacy users.subscription_plan column is not consulted: it used to be
    # client-settable at registration and cannot be trusted for entitlement.
    if not sub_result.scalars().first():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active premium subscription required to access this content. Please upgrade."
        )
    return user


async def verify_user_entitlement(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
) -> User:
    """Verifies that the user has an active premium subscription or is an administrator."""
    return await _require_premium(db, current_user)


async def get_stream_user(
    video_id: uuid.UUID,
    token: Optional[str] = Query(None),
    header_token: Optional[str] = Depends(reusable_oauth2),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Authenticate a media request (playlist, segment, MP4 range request).

    Accepts either the account token in the Authorization header, or a playback
    token in `?token=` that is scoped to this exact video.
    """
    if header_token:
        payload = _decode_token(header_token)
        if payload.get("scope", ACCESS_SCOPE) != ACCESS_SCOPE:
            raise _credentials_exception()
    elif token:
        payload = _decode_token(token)
        if payload.get("scope") != PLAYBACK_SCOPE or payload.get("vid") != str(video_id):
            raise _credentials_exception()
    else:
        raise _credentials_exception()
    return await _load_active_user(db, payload["sub"])


async def verify_stream_entitlement(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_stream_user),
) -> User:
    """Media-route variant of verify_user_entitlement."""
    return await _require_premium(db, current_user)
