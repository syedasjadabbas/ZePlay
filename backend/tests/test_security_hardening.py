"""Regression tests for the security fixes: path traversal, scoped media tokens,
OTP binding, rate limiting, PIN hashing, JWT secret validation and CORS."""
import os
import uuid

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import security
from app.models.email_verification_token import EmailVerificationToken
from app.models.profile import Profile
from app.models.user import User
from app.models.video import Video

pytestmark = pytest.mark.asyncio


async def _register(client: AsyncClient, email: str) -> None:
    await client.post("/api/auth/register", json={"email": email, "name": "Sec User", "password": "Password123!"})


async def _code_for(db_session: AsyncSession, email: str) -> str:
    user = (await db_session.execute(select(User).filter(User.email == email))).scalars().first()
    res = await db_session.execute(
        select(EmailVerificationToken).filter(EmailVerificationToken.user_id == user.user_id)
    )
    return res.scalars().first().token


async def _admin_token(client: AsyncClient, db_session: AsyncSession, email: str) -> str:
    await _register(client, email)
    user = (await db_session.execute(select(User).filter(User.email == email))).scalars().first()
    user.is_admin = True
    user.is_verified = True
    await db_session.commit()
    login = await client.post("/api/auth/login", data={"username": email, "password": "Password123!"})
    return login.json()["access_token"]


async def _video_with_hls(db_session: AsyncSession, storage_root) -> Video:
    video_id = uuid.uuid4()
    hls_dir = storage_root / f"{video_id}_hls"
    (hls_dir / "480p").mkdir(parents=True)
    (hls_dir / "master.m3u8").write_text("#EXTM3U\n480p/index.m3u8\n", encoding="utf-8")
    (hls_dir / "480p" / "index.m3u8").write_text("#EXTM3U\nsegment_000.ts\n", encoding="utf-8")
    (storage_root / "secret.m3u8").write_text("TOP SECRET", encoding="utf-8")
    video = Video(
        video_id=video_id,
        filename=f"{video_id}.mp4",
        original_filename="clip.mp4",
        storage_path=str(storage_root / f"{video_id}.mp4"),
        file_size_bytes=1,
        mime_type="video/mp4",
        status="completed",
        format="hls",
        hls_path=str(hls_dir),
    )
    db_session.add(video)
    await db_session.commit()
    return video


@pytest.fixture
def storage_root(tmp_path, monkeypatch):
    from app.services import video_storage_service
    monkeypatch.setattr(video_storage_service, "get_storage_path", lambda: str(tmp_path))
    return tmp_path


# --- Path traversal -------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    "../secret.m3u8", "480p/../../secret.m3u8", "/etc/passwd.m3u8", "C:/Windows/win.ini.m3u8",
    "..\\secret.m3u8", "480p//index.m3u8", "./master.m3u8", "480p/index.py", "",
])
async def test_safe_hls_path_rejects_bad_paths(tmp_path, bad):
    from app.api.endpoints.videos import _safe_hls_path
    with pytest.raises(HTTPException) as exc:
        _safe_hls_path(str(tmp_path), bad)
    assert exc.value.status_code == 404


async def test_safe_hls_path_allows_normal_assets(tmp_path):
    from app.api.endpoints.videos import _safe_hls_path
    assert _safe_hls_path(str(tmp_path), "480p/segment_000.ts") == os.path.realpath(
        os.path.join(str(tmp_path), "480p", "segment_000.ts")
    )


async def test_hls_route_blocks_encoded_traversal(client: AsyncClient, db_session: AsyncSession, storage_root):
    token = await _admin_token(client, db_session, "traversal_admin@example.com")
    video = await _video_with_hls(db_session, storage_root)
    headers = {"Authorization": f"Bearer {token}"}

    ok = await client.get(f"/api/videos/{video.video_id}/hls/480p/index.m3u8", headers=headers)
    assert ok.status_code == 200

    res = await client.get(f"/api/videos/{video.video_id}/hls/..%2Fsecret.m3u8", headers=headers)
    assert res.status_code == 404
    assert "TOP SECRET" not in res.text


# --- Scoped media tokens --------------------------------------------------------

async def test_account_token_not_accepted_in_query_string(client: AsyncClient, db_session: AsyncSession, storage_root):
    token = await _admin_token(client, db_session, "querytoken_admin@example.com")
    assert (await client.get(f"/api/auth/me?token={token}")).status_code == 401

    video = await _video_with_hls(db_session, storage_root)
    res = await client.get(f"/api/videos/{video.video_id}/hls/master.m3u8?token={token}")
    assert res.status_code == 401


async def test_playback_token_is_scoped_to_one_video(client: AsyncClient, db_session: AsyncSession, storage_root):
    token = await _admin_token(client, db_session, "playback_admin@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    video = await _video_with_hls(db_session, storage_root)

    res = await client.post(f"/api/videos/{video.video_id}/playback-token", headers=headers)
    assert res.status_code == 200
    playback = res.json()["token"]

    master = await client.get(f"/api/videos/{video.video_id}/hls/master.m3u8?token={playback}")
    assert master.status_code == 200
    # Variant URLs are rewritten to carry the same playback token
    assert f"480p/index.m3u8?token={playback}" in master.text

    other = await client.get(f"/api/videos/{uuid.uuid4()}/hls/master.m3u8?token={playback}")
    assert other.status_code == 401

    # A playback token is not an account token
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {playback}"})
    assert me.status_code == 401


async def test_free_user_cannot_get_playback_token(client: AsyncClient, db_session: AsyncSession, storage_root):
    email = "free_playback@example.com"
    await _register(client, email)
    await client.post("/api/auth/verify-email", json={"email": email, "token": await _code_for(db_session, email)})
    login = await client.post("/api/auth/login", data={"username": email, "password": "Password123!"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    video = await _video_with_hls(db_session, storage_root)
    res = await client.post(f"/api/videos/{video.video_id}/playback-token", headers=headers)
    assert res.status_code == 403


# --- OTP binding and rate limiting ---------------------------------------------

async def test_verification_code_only_works_for_its_own_email(client: AsyncClient, db_session: AsyncSession):
    await _register(client, "otp_owner@example.com")
    await _register(client, "otp_attacker@example.com")
    owner_code = await _code_for(db_session, "otp_owner@example.com")

    wrong = await client.post("/api/auth/verify-email", json={"email": "otp_attacker@example.com", "token": owner_code})
    assert wrong.status_code == 400

    right = await client.post("/api/auth/verify-email", json={"email": "otp_owner@example.com", "token": owner_code})
    assert right.status_code == 200


async def test_verify_email_is_rate_limited(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    import app.core.rate_limit as rate_limit
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(rate_limit, "client_ip", lambda request: f"test-{uuid.uuid4()}")

    email = f"ratelimit_{uuid.uuid4().hex[:8]}@example.com"
    statuses = []
    for _ in range(6):
        res = await client.post("/api/auth/verify-email", json={"email": email, "token": "000000"})
        statuses.append(res.status_code)
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429


# --- Profile PINs ---------------------------------------------------------------

async def test_profile_pins_are_hashed_and_rate_limited(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    token = await _admin_token(client, db_session, "pin_admin@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    created = await client.post("/api/profiles/", json={"display_name": "Locked", "pin": "1234"}, headers=headers)
    assert created.status_code == 201
    profile_id = created.json()["profile_id"]

    profile = (await db_session.execute(select(Profile).filter(Profile.profile_id == uuid.UUID(profile_id)))).scalars().first()
    assert profile.pin != "1234" and security.is_hashed_pin(profile.pin)

    ok = await client.post(f"/api/profiles/{profile_id}/verify-pin", json={"pin": "1234"}, headers=headers)
    assert ok.status_code == 200

    # Legacy plaintext PINs still work once and are upgraded to a hash
    profile.pin = "4321"
    await db_session.commit()
    legacy = await client.post(f"/api/profiles/{profile_id}/verify-pin", json={"pin": "4321"}, headers=headers)
    assert legacy.status_code == 200
    await db_session.refresh(profile)
    assert security.is_hashed_pin(profile.pin)

    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    statuses = []
    for _ in range(6):
        res = await client.post(f"/api/profiles/{profile_id}/verify-pin", json={"pin": "0000"}, headers=headers)
        statuses.append(res.status_code)
    assert statuses[:5] == [403] * 5
    assert statuses[5] == 429


# --- Config and CORS ------------------------------------------------------------

@pytest.mark.parametrize("secret", [
    "09d25e094faa6ca2556c818166b7a9563b93f7099f6f0f4caa6cf63b88e8d3e7",
    "your-super-secret-key-here-change-this",
    "too-short",
])
async def test_weak_jwt_secrets_are_refused(secret):
    from app.config import Settings
    with pytest.raises(ValueError):
        Settings(JWT_SECRET_KEY=secret, DATABASE_URL="sqlite+aiosqlite:///:memory:")


async def test_cors_rejects_arbitrary_origins(client: AsyncClient):
    preflight = {"Access-Control-Request-Method": "GET"}
    evil = await client.options("/api/health", headers={"Origin": "http://evil.example", **preflight})
    assert evil.headers.get("access-control-allow-origin") is None

    local = await client.options("/api/health", headers={"Origin": "http://localhost:5173", **preflight})
    assert local.headers.get("access-control-allow-origin") == "http://localhost:5173"


# --- Video pipeline honesty and privacy -------------------------------------------

async def test_untranscodable_upload_is_marked_failed_not_completed(client: AsyncClient, db_session: AsyncSession, storage_root):
    """Without the dev placeholder flag, a file FFmpeg can't process must end up 'failed'."""
    import io
    assert settings.HLS_PLACEHOLDER_FALLBACK is False
    token = await _admin_token(client, db_session, "honest_pipeline@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    files = {"file": ("garbage.mp4", io.BytesIO(b"ftypisom" + b"\x00" * 1000), "video/mp4")}
    up = await client.post("/api/videos/admin/upload", files=files, headers=headers)
    assert up.status_code == 201
    detail = await client.get(f"/api/videos/{up.json()['video_id']}", headers=headers)
    assert detail.json()["status"] == "failed"
    assert detail.json()["error_message"]
    # HLS output lands under the storage root, never next to a (possibly foreign) source path
    assert (storage_root / f"{up.json()['video_id']}_hls").is_dir()


async def test_playback_never_starts_a_transcode(client: AsyncClient, db_session: AsyncSession, storage_root, monkeypatch):
    from app.services import video_processing_service

    async def must_not_run(*args, **kwargs):
        raise AssertionError("playback request started a transcode")

    monkeypatch.setattr(video_processing_service, "process_video_to_hls", must_not_run)
    token = await _admin_token(client, db_session, "no_inline_transcode@example.com")
    video = Video(
        filename="pending.mp4", original_filename="pending.mp4",
        storage_path=str(storage_root / "pending.mp4"), file_size_bytes=1,
        mime_type="video/mp4", status="processing",
    )
    db_session.add(video)
    await db_session.commit()
    res = await client.get(
        f"/api/videos/{video.video_id}/hls/master.m3u8", headers={"Authorization": f"Bearer {token}"}
    )
    assert res.status_code == 409


async def test_uploads_go_to_worker_queue_when_a_worker_is_alive(monkeypatch):
    from app.services import video_processing_service
    from app.services.job_queue_service import job_queue
    enqueued = []

    async def alive():
        return True

    async def fake_enqueue(video_id, retry_count=0):
        enqueued.append(video_id)
        return True

    async def must_not_run(*args, **kwargs):
        raise AssertionError("API process transcoded although a worker is alive")

    monkeypatch.setattr(job_queue, "has_active_workers", alive)
    monkeypatch.setattr(job_queue, "enqueue_job", fake_enqueue)
    monkeypatch.setattr(video_processing_service, "process_video_to_hls", must_not_run)
    vid = uuid.uuid4()
    await video_processing_service.process_video_in_background(vid)
    assert enqueued == [vid]


async def test_non_admins_cannot_list_videos_or_see_server_paths(client: AsyncClient, db_session: AsyncSession, storage_root):
    email = "path_peeker@example.com"
    await _register(client, email)
    await client.post("/api/auth/verify-email", json={"email": email, "token": await _code_for(db_session, email)})
    login = await client.post("/api/auth/login", data={"username": email, "password": "Password123!"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    video = await _video_with_hls(db_session, storage_root)

    assert (await client.get("/api/videos", headers=headers)).status_code == 403
    detail = await client.get(f"/api/videos/{video.video_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["storage_path"] == ""


async def test_payment_lock_is_released_after_a_failed_attempt(client: AsyncClient, db_session: AsyncSession):
    email = "lock_release@example.com"
    await _register(client, email)
    await client.post("/api/auth/verify-email", json={"email": email, "token": await _code_for(db_session, email)})
    login = await client.post("/api/auth/login", data={"username": email, "password": "Password123!"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    card = {"cardholder_name": "Lock Test", "expiry": "12/30", "cvv": "123", "plan_name": "premium"}

    declined = await client.post("/api/payment/process", json={**card, "card_number": "4000 0000 0000 0002"}, headers=headers)
    assert declined.status_code == 400
    # Retrying straight away must not be blocked by a stale "in progress" lock
    ok = await client.post("/api/payment/process", json={**card, "card_number": "4242 4242 4242 4242"}, headers=headers)
    assert ok.status_code == 200
