"""Verification of Google Identity Services ID tokens.

The token's RS256 signature is checked against Google's published JWKS, and the
audience, issuer, expiry and email_verified claims are enforced. Unverified claims
are never trusted.
"""
import time
from typing import Any, Dict, Optional

import httpx
from jose import jwt, JWTError

from app.config import settings

GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_JWKS_TTL_SECONDS = 3600

_jwks_cache: Dict[str, Any] = {"keys": None, "fetched_at": 0.0}


class GoogleTokenError(Exception):
    """Raised when a Google ID token is missing, forged, expired or not for this app."""


async def _fetch_google_jwks() -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(settings.GOOGLE_JWKS_URL)
        resp.raise_for_status()
        return resp.json()


async def get_google_signing_keys(force_refresh: bool = False) -> Dict[str, Any]:
    """Return Google's JWKS, cached for an hour."""
    now = time.time()
    if (
        force_refresh
        or _jwks_cache["keys"] is None
        or now - _jwks_cache["fetched_at"] > _JWKS_TTL_SECONDS
    ):
        _jwks_cache["keys"] = await _fetch_google_jwks()
        _jwks_cache["fetched_at"] = now
    return _jwks_cache["keys"]


def _find_key(jwks: Dict[str, Any], kid: Optional[str]) -> Optional[Dict[str, Any]]:
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            return key
    return None


async def verify_google_id_token(token: str) -> Dict[str, Any]:
    """Verify a Google ID token and return its claims, or raise GoogleTokenError."""
    client_id = (settings.GOOGLE_CLIENT_ID or "").strip()
    if not client_id:
        raise GoogleTokenError("Google sign-in is not configured on this server.")

    try:
        header = jwt.get_unverified_header(token)
    except JWTError:
        raise GoogleTokenError("Malformed Google ID token.")

    if header.get("alg") != "RS256":
        raise GoogleTokenError("Unsupported Google ID token algorithm.")

    try:
        jwks = await get_google_signing_keys()
        key = _find_key(jwks, header.get("kid"))
        if key is None:
            # Google rotates keys; refresh once before giving up.
            jwks = await get_google_signing_keys(force_refresh=True)
            key = _find_key(jwks, header.get("kid"))
    except httpx.HTTPError:
        raise GoogleTokenError("Unable to reach Google to verify the sign-in token.")

    if key is None:
        raise GoogleTokenError("Google ID token was signed with an unknown key.")

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=client_id,
            options={"verify_at_hash": False},
        )
    except JWTError as exc:
        raise GoogleTokenError(f"Invalid Google ID token: {exc}")

    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise GoogleTokenError("Google ID token has an unexpected issuer.")
    if not claims.get("email"):
        raise GoogleTokenError("Google ID token is missing the email claim.")
    if claims.get("email_verified") not in (True, "true"):
        raise GoogleTokenError("Google account email is not verified.")

    return claims
