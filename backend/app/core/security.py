import hmac
from datetime import datetime, timedelta, timezone
from typing import Any, Union
from jose import jwt
import bcrypt
from app.config import settings

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Validate a plain-text password against a hashed value."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8")
        )
    except Exception:
        return False

def get_password_hash(password: str) -> str:
    """Generate a hashed password from plain-text."""
    salt = bcrypt.gensalt(rounds=12)
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")


def create_access_token(subject: Union[str, Any], expires_delta: timedelta = None) -> str:
    """Generate a JWT access token for authentication."""
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    
    to_encode = {"exp": expire, "sub": str(subject), "scope": ACCESS_SCOPE}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


ACCESS_SCOPE = "access"
PLAYBACK_SCOPE = "playback"


def create_playback_token(subject: Union[str, Any], video_id: Union[str, Any]) -> str:
    """Short-lived token valid only for streaming one video.

    Media URLs (HLS playlists, segments, MP4) end up in logs, proxies and browser
    history, so they carry this narrow token instead of the account access token.
    """
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.PLAYBACK_TOKEN_EXPIRE_MINUTES)
    to_encode = {"exp": expire, "sub": str(subject), "scope": PLAYBACK_SCOPE, "vid": str(video_id)}
    return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def hash_pin(pin: str) -> str:
    """Hash a profile PIN with bcrypt."""
    return bcrypt.hashpw(pin.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")


def is_hashed_pin(stored: str) -> bool:
    return stored.startswith("$2")


def verify_pin(plain_pin: str, stored: str) -> bool:
    """Check a PIN against a bcrypt hash, or a legacy plaintext PIN (constant time)."""
    if not stored:
        return False
    if is_hashed_pin(stored):
        try:
            return bcrypt.checkpw(plain_pin.encode("utf-8"), stored.encode("utf-8"))
        except ValueError:
            return False
    return hmac.compare_digest(plain_pin.encode("utf-8"), stored.encode("utf-8"))
