import pytest
import uuid
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from jose import jwt
from app.models.user import User
from app.models.email_verification_token import EmailVerificationToken

async def register_and_verify_user(client: AsyncClient, db_session: AsyncSession, email: str) -> str:
    """Helper to register and verify test user, returning access token."""
    await client.post("/api/auth/register", json={"email": email, "name": "Security User", "password": "Password123!"})
    res = await db_session.execute(select(EmailVerificationToken))
    tokens = res.scalars().all()
    my_token = None
    for tr in tokens:
        u_res = await db_session.execute(select(User).filter(User.user_id == tr.user_id))
        u = u_res.scalars().first()
        if u and u.email == email:
            my_token = tr.token
            break
    if my_token is None and tokens:
        my_token = tokens[-1].token
    await client.post("/api/auth/verify-email", json={"email": email, "token": my_token})
    login_res = await client.post("/api/auth/login", data={"username": email, "password": "Password123!"})
    return login_res.json()["access_token"]

@pytest.mark.asyncio
async def test_free_user_playback_denied(client: AsyncClient, db_session: AsyncSession):
    """Verify non-premium user is rejected with HTTP 403 when requesting stream or HLS playlists."""
    token = await register_and_verify_user(client, db_session, "free_security_test@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    fake_video_id = str(uuid.uuid4())

    # 1. Stream endpoint
    stream_res = await client.get(f"/api/videos/{fake_video_id}/stream", headers=headers)
    assert stream_res.status_code == 403
    assert "Active premium subscription required" in stream_res.json()["detail"]

    # 2. Master playlist endpoint
    master_res = await client.get(f"/api/videos/{fake_video_id}/hls/master.m3u8", headers=headers)
    assert master_res.status_code == 403

    # 3. TS segment chunk endpoint
    segment_res = await client.get(f"/api/videos/{fake_video_id}/hls/480p/segment_000.ts", headers=headers)
    assert segment_res.status_code == 403

@pytest.mark.asyncio
async def test_unauthenticated_media_access_denied(client: AsyncClient):
    """Verify unauthenticated direct requests to video endpoints are rejected with HTTP 401."""
    fake_video_id = str(uuid.uuid4())
    res = await client.get(f"/api/videos/{fake_video_id}/hls/master.m3u8")
    assert res.status_code == 401

@pytest.mark.asyncio
async def test_premium_user_playback_allowed(client: AsyncClient, db_session: AsyncSession):
    """Verify premium user gets authorized entitlement check."""
    token = await register_and_verify_user(client, db_session, "premium_security_test@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Upgrade to premium
    upg_res = await client.post(
        "/api/payment/process",
        json={
            "cardholder_name": "Test User",
            "card_number": "4242 4242 4242 4242",
            "expiry": "12/30",
            "cvv": "123",
            "plan_name": "premium",
        },
        headers=headers,
    )
    assert upg_res.status_code == 200

    fake_video_id = str(uuid.uuid4())
    # Should get 404 Not Found (since dummy video UUID doesn't exist), NOT 403 Forbidden!
    res = await client.get(f"/api/videos/{fake_video_id}/hls/master.m3u8", headers=headers)
    assert res.status_code == 404

def _google_test_keys():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jose import jwk
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    public_jwk = jwk.construct(public_pem, "RS256").to_dict()
    public_jwk["kid"] = "test-kid"
    return private_pem, {"keys": [public_jwk]}


def _google_claims(email: str, aud: str, **overrides):
    import time
    claims = {
        "iss": "https://accounts.google.com",
        "aud": aud,
        "sub": "1234567890",
        "email": email,
        "email_verified": True,
        "name": "Google Test User",
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
    }
    claims.update(overrides)
    return claims


@pytest.fixture
def google_keys(monkeypatch):
    from app.config import settings
    import app.core.google_auth as google_auth
    private_pem, jwks = _google_test_keys()
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")

    async def fake_keys(force_refresh: bool = False):
        return jwks

    monkeypatch.setattr(google_auth, "get_google_signing_keys", fake_keys)
    return private_pem


@pytest.mark.asyncio
async def test_google_auth_accepts_valid_signed_token(client: AsyncClient, google_keys):
    """A correctly signed Google ID token for our client ID logs the user in."""
    token = jwt.encode(
        _google_claims("google_test_user@example.com", "test-client.apps.googleusercontent.com"),
        google_keys, algorithm="RS256", headers={"kid": "test-kid"},
    )
    res = await client.post("/api/auth/google", json={"id_token": token})
    assert res.status_code == 200, res.text
    data = res.json()
    assert "access_token" in data
    assert data["user"]["email"] == "google_test_user@example.com"


@pytest.mark.asyncio
async def test_google_auth_rejects_forged_token(client: AsyncClient, google_keys):
    """A self-signed token (the old account-takeover vector) must be rejected."""
    forged = jwt.encode(
        _google_claims("victim@example.com", "test-client.apps.googleusercontent.com"),
        "secret", algorithm="HS256",
    )
    res = await client.post("/api/auth/google", json={"id_token": forged})
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_google_auth_rejects_wrong_audience_and_unverified_email(client: AsyncClient, google_keys):
    wrong_aud = jwt.encode(
        _google_claims("someone@example.com", "another-app.apps.googleusercontent.com"),
        google_keys, algorithm="RS256", headers={"kid": "test-kid"},
    )
    res = await client.post("/api/auth/google", json={"id_token": wrong_aud})
    assert res.status_code == 401

    unverified = jwt.encode(
        _google_claims("someone@example.com", "test-client.apps.googleusercontent.com", email_verified=False),
        google_keys, algorithm="RS256", headers={"kid": "test-kid"},
    )
    res = await client.post("/api/auth/google", json={"id_token": unverified})
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_google_auth_disabled_without_client_id(client: AsyncClient, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    res = await client.post("/api/auth/google", json={"id_token": "a.b.c"})
    assert res.status_code == 401
