import pytest
import io
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.email_verification_token import EmailVerificationToken
from app.models.user import User

pytestmark = pytest.mark.asyncio

async def create_test_token(client: AsyncClient, db_session: AsyncSession, email: str, is_admin: bool = True) -> str:
    await client.post(
        "/api/auth/register",
        json={"email": email, "name": "HLS Test User", "password": "Password123!"}
    )
    user_res = await db_session.execute(select(User).filter(User.email == email))
    user = user_res.scalars().first()
    if user:
        user.is_admin = is_admin
        await db_session.commit()

    res = await db_session.execute(select(EmailVerificationToken))
    tokens = res.scalars().all()
    token = tokens[-1].token if tokens else ""
    
    await client.post("/api/auth/verify-email", json={"email": email, "token": token})
    login_res = await client.post("/api/auth/login", data={"username": email, "password": "Password123!"})
    return login_res.json()["access_token"]

async def test_hls_processing_and_endpoints(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    # The upload below is fake bytes, not a real video: exercise the pipeline wiring with
    # the dev/test placeholder stream rather than real FFmpeg output.
    from app.config import settings
    monkeypatch.setattr(settings, "HLS_PLACEHOLDER_FALLBACK", True)
    token = await create_test_token(client, db_session, "hlstester@example.com", is_admin=True)
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Upload video file
    dummy_bytes = b"ftypisom" + b"\x00" * 1000
    files = {"file": ("sample_movie.mp4", io.BytesIO(dummy_bytes), "video/mp4")}

    upload_res = await client.post("/api/videos/admin/upload", files=files, headers=headers)
    assert upload_res.status_code == 201
    video_data = upload_res.json()
    
    assert video_data["original_filename"] == "sample_movie.mp4"
    assert video_data["status"] in ["completed", "processing"]
    video_id = video_data["video_id"]

    # Wait for background transcoding to complete
    import asyncio
    status_val = video_data["status"]
    for _ in range(10):
        if status_val == "completed":
            break
        await asyncio.sleep(0.1)
        detail_res = await client.get(f"/api/videos/{video_id}", headers=headers)
        status_val = detail_res.json()["status"]

    assert status_val == "completed"

    # 2. Test manual re-processing endpoint (/process-hls)
    reprocess_res = await client.post(f"/api/videos/admin/{video_id}/process-hls", headers=headers)
    assert reprocess_res.status_code == 200
    assert reprocess_res.json()["status"] == "completed"

    # 3. Test GET HLS Master Playlist (.m3u8)
    playlist_res = await client.get(f"/api/videos/{video_id}/hls/master.m3u8", headers=headers, follow_redirects=False)
    assert playlist_res.status_code in [200, 302, 307]
    if playlist_res.status_code in [302, 307]:
        assert "location" in playlist_res.headers
    else:
        assert "application/x-mpegURL" in playlist_res.headers["content-type"]
        assert "#EXTM3U" in playlist_res.text
        assert "480p/index.m3u8" in playlist_res.text

    # 4. Test GET HLS TS Segment (.ts)
    segment_res = await client.get(f"/api/videos/{video_id}/hls/480p/segment_000.ts", headers=headers, follow_redirects=False)
    assert segment_res.status_code in [200, 302, 307]
    if segment_res.status_code in [302, 307]:
        assert "location" in segment_res.headers
    else:
        assert "video/MP2T" in segment_res.headers["content-type"]
        assert len(segment_res.content) > 0

async def test_non_admin_forbidden_hls_process(client: AsyncClient, db_session: AsyncSession):
    admin_token = await create_test_token(client, db_session, "admin_user@example.com", is_admin=True)
    normal_token = await create_test_token(client, db_session, "regular_user@example.com", is_admin=False)

    # Upload video with admin token
    dummy_bytes = b"ftypisom" + b"\x00" * 500
    files = {"file": ("test.mp4", io.BytesIO(dummy_bytes), "video/mp4")}
    upload_res = await client.post("/api/videos/admin/upload", files=files, headers={"Authorization": f"Bearer {admin_token}"})
    video_id = upload_res.json()["video_id"]

    # Attempt process-hls with regular user token -> 403 Forbidden
    normal_headers = {"Authorization": f"Bearer {normal_token}"}
    forbidden_res = await client.post(f"/api/videos/admin/{video_id}/process-hls", headers=normal_headers)
    assert forbidden_res.status_code == 403
    assert "administrative privileges" in forbidden_res.json()["detail"].lower()
