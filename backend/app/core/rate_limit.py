"""Fixed-window rate limiting backed by Redis (in-memory fallback).

Used to stop brute-forcing of passwords, 6-digit OTP codes and 4-digit profile PINs,
and to stop email bombing through the resend/forgot-password endpoints.
"""
from fastapi import HTTPException, Request, status

from app.config import settings
from app.services.cache_service import cache


def client_ip(request: Request) -> str:
    """Best-effort client IP. Run uvicorn with --proxy-headers behind a reverse proxy."""
    return request.client.host if request.client else "unknown"


async def enforce_rate_limit(bucket: str, identifier: str, limit: int, window_seconds: int) -> None:
    """Raise HTTP 429 once `identifier` exceeds `limit` hits within the window."""
    if not settings.RATE_LIMIT_ENABLED:
        return
    key = f"ratelimit:{bucket}:{str(identifier).strip().lower()}"
    count = await cache.incr(key, window_seconds)
    if count > limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Please wait a few minutes and try again.",
            headers={"Retry-After": str(window_seconds)},
        )
