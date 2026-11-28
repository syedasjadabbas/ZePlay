import os
import uuid
import re
import shutil
from typing import Optional, Tuple, AsyncGenerator
from uuid import UUID
from fastapi import UploadFile, HTTPException, status
from fastapi.responses import StreamingResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select
from app.models.video import Video
from app.models.movie import Movie
from app.config import settings

def get_storage_path() -> str:
    """Returns absolute path to the local video storage directory and ensures it exists."""
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    storage_dir = os.path.join(base_dir, settings.STORAGE_DIR)
    os.makedirs(storage_dir, exist_ok=True)
    return storage_dir

async def save_uploaded_video(
    db: AsyncSession,
    file: UploadFile,
    movie_id: Optional[UUID] = None
) -> Video:
    """
    Saves an uploaded video file to local storage in chunks,
    extracts metadata, and creates a database Video record.
    """
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file must have a valid filename."
        )

    # Validate file extension against whitelist
    ext = os.path.splitext(file.filename)[1].lower()
    allowed_extensions = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m3u8"}
    if ext not in allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file extension '{ext}'. Allowed formats: {', '.join(sorted(allowed_extensions))}"
        )

    # Validate mime type
    mime_type = file.content_type or "video/mp4"
    if not (mime_type.startswith("video/") or mime_type in ["application/x-mpegURL", "application/octet-stream"]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid file content type '{mime_type}'. Must be a video file."
        )

    # Validate attached movie if provided
    if movie_id:
        movie_result = await db.execute(select(Movie).filter(Movie.movie_id == movie_id))
        movie = movie_result.scalars().first()
        if not movie:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Movie with ID {movie_id} not found."
            )
        existing_vid = await db.execute(
            select(Video).filter(
                Video.movie_id == movie_id,
                Video.status.in_(["completed", "processing", "READY", "queued", "uploaded"])
            )
        )
        if existing_vid.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Movie with ID {movie_id} already has an attached video asset."
            )

    # Prevent uploading duplicate video asset with exact original filename and size
    if file.filename:
        dup_check = await db.execute(
            select(Video).filter(
                Video.original_filename == file.filename,
                Video.status.in_(["completed", "processing", "READY", "queued", "uploaded"])
            )
        )
        if dup_check.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Video asset '{file.filename}' has already been uploaded."
            )

    # Generate unique filename on disk
    unique_filename = f"{uuid.uuid4()}{ext}"
    storage_dir = get_storage_path()
    file_path = os.path.join(storage_dir, unique_filename)

    # Save to disk in 1MB chunks (enforcing max 5GB size ceiling to prevent Denial of Service)
    file_size = 0
    chunk_size = 1024 * 1024  # 1MB
    max_upload_size = 5 * 1024 * 1024 * 1024  # 5GB
    import time
    start_time = time.time()
    try:
        import anyio
        async with await anyio.open_file(file_path, "wb") as out_file:
            while chunk := await file.read(chunk_size):
                file_size += len(chunk)
                if file_size > max_upload_size:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="Uploaded file exceeds the maximum size limit of 5GB."
                    )
                await out_file.write(chunk)
        print(f"[TIMING] Uploaded {file.filename} ({file_size} bytes) in {time.time() - start_time:.2f}s")
    except HTTPException:
        # Clean up partial files
        if os.path.exists(file_path):
            os.remove(file_path)
        raise
    except Exception as e:
        if os.path.exists(file_path):
            os.remove(file_path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to write video file to storage: {str(e)}"
        )

    container_format = ext.lstrip(".") or "mp4"

    # Create Video record
    db_video = Video(
        movie_id=movie_id,
        filename=unique_filename,
        original_filename=file.filename,
        storage_path=file_path,
        file_size_bytes=file_size,
        mime_type=mime_type,
        format=container_format,
        status="READY"
    )
    db.add(db_video)
    await db.commit()
    await db.refresh(db_video)

    # Upload to S3 if configured
    from app.services.s3_storage_service import s3_storage
    if s3_storage.s3_client and s3_storage.bucket_name:
        s3_key = f"uploads/{unique_filename}"
        await s3_storage.upload_file(file_path, s3_key)

    # Also update movie video_url if movie_id attached
    if movie_id:
        movie_result = await db.execute(select(Movie).filter(Movie.movie_id == movie_id))
        movie = movie_result.scalars().first()
        if movie:
            movie.video_url = f"/api/videos/{db_video.video_id}/stream"
            await db.commit()

    return db_video


ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m3u8"}


async def import_video_from_disk(
    db: AsyncSession,
    source_path: str,
    movie_id: Optional[UUID] = None,
    original_filename: Optional[str] = None,
) -> Video:
    """
    Import a video file from a local disk path into storage/videos and create a Video record.
    Used by the development CLI tool scripts/ops/import_video.py.
    """
    source_path = os.path.abspath(source_path)
    if not os.path.isfile(source_path):
        raise FileNotFoundError(f"Video file not found: {source_path}")

    orig_name = original_filename or os.path.basename(source_path)
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        raise ValueError(
            f"Unsupported file extension '{ext}'. "
            f"Allowed formats: {', '.join(sorted(ALLOWED_VIDEO_EXTENSIONS))}"
        )

    file_size = os.path.getsize(source_path)
    max_upload_size = 5 * 1024 * 1024 * 1024
    if file_size > max_upload_size:
        raise ValueError("Video file exceeds the maximum size limit of 5GB.")

    if movie_id:
        movie_result = await db.execute(select(Movie).filter(Movie.movie_id == movie_id))
        if not movie_result.scalars().first():
            raise ValueError(f"Movie with ID {movie_id} not found.")

        existing_vid = await db.execute(
            select(Video).filter(
                Video.movie_id == movie_id,
                Video.status.in_(["completed", "processing", "READY"])
            )
        )
        if existing_vid.scalars().first():
            raise ValueError(f"Movie with ID {movie_id} already has an attached video asset.")

    unique_filename = f"{uuid.uuid4()}{ext}"
    storage_dir = get_storage_path()
    dest_path = os.path.join(storage_dir, unique_filename)

    file_size = os.path.getsize(source_path)
    max_upload_size = 5 * 1024 * 1024 * 1024
    if file_size > max_upload_size:
        raise ValueError("Video file exceeds the maximum size limit of 5GB.")

    shutil.copy2(source_path, dest_path)

    mime_type = "video/mp4" if ext == ".mp4" else f"video/{ext.lstrip('.')}"
    container_format = ext.lstrip(".") or "mp4"

    db_video = Video(
        movie_id=movie_id,
        filename=unique_filename,
        original_filename=orig_name,
        storage_path=dest_path,
        file_size_bytes=file_size,
        mime_type=mime_type,
        format=container_format,
        status="uploaded",
    )
    db.add(db_video)
    await db.commit()
    await db.refresh(db_video)

    from app.services.s3_storage_service import s3_storage
    if s3_storage.s3_client and s3_storage.bucket_name:
        s3_key = f"uploads/{unique_filename}"
        await s3_storage.upload_file(dest_path, s3_key)

    if movie_id:
        movie_result = await db.execute(select(Movie).filter(Movie.movie_id == movie_id))
        movie = movie_result.scalars().first()
        if movie:
            movie.video_url = f"/api/videos/{db_video.video_id}/stream"
            await db.commit()

    return db_video


def parse_range_header(range_header: str, file_size: int) -> Tuple[int, int]:
    """Parses standard HTTP Range header string (e.g. 'bytes=0-1024')."""
    match = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if not match:
        return 0, file_size - 1

    start_str, end_str = match.groups()
    start = int(start_str) if start_str else 0
    end = int(end_str) if end_str else file_size - 1

    if start >= file_size:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Requested range out of bounds."
        )

    end = min(end, file_size - 1)
    return start, end

async def ranged_file_generator(file_path: str, start: int, end: int, chunk_size: int = 1024 * 512) -> AsyncGenerator[bytes, None]:
    """Asynchronous generator that yields byte chunks for range requests without blocking the event loop."""
    import anyio
    async with await anyio.open_file(file_path, "rb") as file:
        await file.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            bytes_to_read = min(remaining, chunk_size)
            data = await file.read(bytes_to_read)
            if not data:
                break
            remaining -= len(data)
            yield data

def stream_video(video: Video, range_header: Optional[str] = None):
    """
    Constructs a FastAPI StreamingResponse supporting HTTP 206 Partial Content range streaming
    for HTML5 video player seeking and partial chunk loading. Redirects to S3/CloudFront if local file is missing.
    """
    if not os.path.exists(video.storage_path):
        from app.services.s3_storage_service import s3_storage
        if s3_storage.s3_client and s3_storage.bucket_name:
            s3_key = f"uploads/{video.filename}"
            cdn_url = getattr(settings, "CLOUDFRONT_URL", None)
            if cdn_url:
                s3_url = f"{cdn_url.rstrip('/')}/{s3_key}"
            else:
                s3_url = f"https://{s3_storage.bucket_name}.s3.amazonaws.com/{s3_key}"
            return RedirectResponse(url=s3_url)

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Video asset file not found on disk."
        )


    file_size = os.path.getsize(video.storage_path)

    if range_header:
        start, end = parse_range_header(range_header, file_size)
        content_length = end - start + 1
        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(content_length),
            "Content-Type": video.mime_type,
        }
        return StreamingResponse(
            ranged_file_generator(video.storage_path, start, end),
            status_code=status.HTTP_206_PARTIAL_CONTENT,
            headers=headers
        )

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(file_size),
        "Content-Type": video.mime_type,
    }
    return StreamingResponse(
        ranged_file_generator(video.storage_path, 0, file_size - 1),
        status_code=status.HTTP_200_OK,
        headers=headers
    )

async def get_video_by_id(db: AsyncSession, video_id: UUID) -> Video:
    """Fetches a Video record by ID or raises 404."""
    result = await db.execute(select(Video).filter(Video.video_id == video_id))
    video = result.scalars().first()
    if not video:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Video record not found."
        )
    return video

async def delete_video_asset(db: AsyncSession, video_id: UUID) -> bool:
    """Deletes a Video record and removes its physical file from disk."""
    video = await get_video_by_id(db, video_id)
    
    # Remove file from storage if present
    if os.path.exists(video.storage_path):
        try:
            os.remove(video.storage_path)
        except Exception:
            pass

    await db.delete(video)
    await db.commit()
    return True
