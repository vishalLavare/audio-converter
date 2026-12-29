import asyncio
import logging
import re
import uuid
from typing import Dict, Optional
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse

from app.config import settings
from app.models.schemas import (
    AudioMetadata,
    VideoMetadata,
    PostMediaItem,
    PostMetadata,
    ConvertRequest,
    ConvertResponse,
    JobStatusEnum,
    JobStatusResponse,
    ErrorResponse
)
from app.services.cleanup_service import cleanup_service
from app.services.ffmpeg_service import ffmpeg_service, NoAudioStreamError, ConversionTimeoutError, FFmpegError
from app.services.media_service import media_service, MediaRetrievalError
from app.utils.validators import (
    validate_and_normalize_reel_url,
    validate_and_normalize_url,
    validate_job_id,
    ValidationError
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/reel", tags=["Media Converter"])

# In-memory store for active conversion jobs
# Structure: job_id -> dict of status, progress, current_step, error, metadata, created_at
jobs_db: Dict[str, dict] = {}


async def process_conversion_task(
    job_id: str,
    normalized_url: str,
    bitrate: str,
    platform: str = "instagram",
    audio_only: bool = False
):
    """
    Background worker that runs the conversion pipeline:
    1. Validating URL (15%)
    2. Getting public media & Downloading video/audio (35% -> 50%)
    3. Extracting audio (75%)
    4. Converting to MP3 (90%)
    5. Completed (100%)
    """
    job_dir = cleanup_service.create_job_dir(job_id)
    output_mp3 = job_dir / "output.mp3"
    platform_name = platform.capitalize() if platform else "Media"

    try:
        # Step 1: Validating
        jobs_db[job_id]["status"] = JobStatusEnum.VALIDATING
        jobs_db[job_id]["progress"] = 15
        jobs_db[job_id]["current_step"] = f"Validating public {platform_name} URL..."
        await asyncio.sleep(0.4)

        # Step 2: Check if this is an Instagram /p/ photo or multi-item carousel post
        if platform == "instagram" and not audio_only and "/p/" in normalized_url:
            jobs_db[job_id]["status"] = JobStatusEnum.DOWNLOADING
            jobs_db[job_id]["progress"] = 25
            jobs_db[job_id]["current_step"] = "Inspecting Instagram post media..."

            inspection = await media_service.inspect_instagram_post(normalized_url)
            post_kind = inspection.get("kind")

            if post_kind in ("single_image", "carousel"):
                entries = inspection.get("entries") or []
                total_items = len(entries)
                jobs_db[job_id]["progress"] = 35
                jobs_db[job_id]["current_step"] = (
                    f"Downloading Instagram carousel ({total_items} items)..."
                    if total_items > 1
                    else "Downloading Instagram photo..."
                )

                def _on_item_progress(current_idx: int, total_count: int):
                    pct = 35 + int((current_idx / max(total_count, 1)) * 55)
                    jobs_db[job_id]["progress"] = min(pct, 92)
                    jobs_db[job_id]["current_step"] = (
                        f"Downloading item {current_idx} of {total_count}..."
                    )

                media_items, post_metadata, zip_path = await media_service.download_instagram_post_items(
                    info=inspection["info"],
                    entries=entries,
                    output_dir=job_dir,
                    job_id=job_id,
                    progress_callback=_on_item_progress
                )

                jobs_db[job_id]["status"] = JobStatusEnum.COMPLETED
                jobs_db[job_id]["media_kind"] = "carousel" if len(media_items) > 1 else "post"
                jobs_db[job_id]["progress"] = 100
                jobs_db[job_id]["current_step"] = (
                    f"Downloaded {len(media_items)} items from Instagram post."
                    if len(media_items) > 1
                    else "Instagram post photo downloaded successfully."
                )
                jobs_db[job_id]["download_url"] = None
                jobs_db[job_id]["video_download_url"] = None
                jobs_db[job_id]["fullscreen_download_url"] = None
                jobs_db[job_id]["zip_download_url"] = f"/api/reel/download-zip/{job_id}" if zip_path else None
                jobs_db[job_id]["metadata"] = None
                jobs_db[job_id]["video_metadata"] = None
                jobs_db[job_id]["fullscreen_metadata"] = None
                jobs_db[job_id]["post_metadata"] = post_metadata
                jobs_db[job_id]["media_items"] = media_items
                jobs_db[job_id]["error"] = None
                logger.info(f"Job {job_id} (instagram {jobs_db[job_id]['media_kind']}, {len(media_items)} items) completed.")
                return

        # Step 2 & 3: Getting public media & Downloading (video/audio flow)
        jobs_db[job_id]["status"] = JobStatusEnum.DOWNLOADING
        jobs_db[job_id]["progress"] = 35
        jobs_db[job_id]["current_step"] = f"Connecting to {platform_name}..."
        await asyncio.sleep(0.4)

        jobs_db[job_id]["progress"] = 50
        jobs_db[job_id]["current_step"] = (
            f"Downloading {platform_name} audio stream..."
            if audio_only
            else f"Downloading {platform_name} video stream..."
        )

        # Compliantly retrieve public media
        media_path, info_dict = await media_service.retrieve_public_media(
            normalized_url, job_dir, platform=platform, audio_only=audio_only
        )

        if not audio_only:
            # Standardize video file as video.mp4 in job_dir
            canonical_video = job_dir / "video.mp4"
            if media_path != canonical_video and media_path.exists():
                try:
                    if canonical_video.exists():
                        canonical_video.unlink()
                    media_path.rename(canonical_video)
                    media_path = canonical_video
                except Exception:
                    pass

        # Calculate sanitized title for clean file downloads
        raw_title = info_dict.get("title") if info_dict else None
        clean_title = None
        if raw_title:
            clean_title = "".join(c for c in raw_title if c.isalnum() or c in (" ", "-", "_")).strip()
            clean_title = clean_title[:50].strip()

        if platform == "instagram":
            audio_filename = "instagram_reel_audio.mp3"
            video_filename = "instagram_reel.mp4"
        elif platform == "youtube":
            audio_filename = f"{clean_title}.mp3" if clean_title else "youtube_audio.mp3"
            video_filename = f"{clean_title}.mp4" if clean_title else "youtube_video.mp4"
        elif platform == "facebook":
            audio_filename = f"{clean_title}.mp3" if clean_title else "facebook_audio.mp3"
            video_filename = f"{clean_title}.mp4" if clean_title else "facebook_video.mp4"
        else:
            audio_filename = f"{clean_title}.mp3" if clean_title else "media_audio.mp3"
            video_filename = f"{clean_title}.mp4" if clean_title else "media_video.mp4"

        # Step 4 & 5: Extracting audio & Converting to MP3
        jobs_db[job_id]["status"] = JobStatusEnum.CONVERTING
        jobs_db[job_id]["progress"] = 75
        jobs_db[job_id]["current_step"] = "Extracting audio stream..."
        await asyncio.sleep(0.4)

        jobs_db[job_id]["progress"] = 90
        jobs_db[job_id]["current_step"] = f"Converting audio to MP3 ({bitrate})..."

        # Run FFmpeg conversion in threadpool
        metadata = await asyncio.to_thread(
            ffmpeg_service.extract_audio,
            media_path,
            output_mp3,
            bitrate,
            audio_filename,
            raw_title,
            platform
        )

        if not audio_only:
            # Retain video file for user video download and gather video metadata
            video_size_bytes = media_path.stat().st_size if media_path.exists() else 0
            video_metadata = {
                "filename": video_filename,
                "title": raw_title,
                "platform": platform,
                "file_size": ffmpeg_service._format_size(video_size_bytes),
                "file_size_bytes": video_size_bytes
            }

            # Check for letterboxing and generate full-screen (16:9) video if applicable
            fullscreen_video = job_dir / "video_fullscreen.mp4"
            fs_filename = f"{clean_title} (Full Screen).mp4" if clean_title else f"{platform}_video_fullscreen.mp4"
            fullscreen_meta = await asyncio.to_thread(
                ffmpeg_service.detect_and_crop_black_bars,
                media_path,
                fullscreen_video,
                fs_filename,
                raw_title,
                platform
            )
        else:
            video_metadata = None
            fullscreen_meta = None

        # Step 6: Completed
        jobs_db[job_id]["status"] = JobStatusEnum.COMPLETED
        jobs_db[job_id]["progress"] = 100
        jobs_db[job_id]["current_step"] = f"{platform_name} media processed successfully."
        jobs_db[job_id]["download_url"] = f"/api/reel/download/{job_id}"
        jobs_db[job_id]["video_download_url"] = f"/api/reel/download-video/{job_id}" if not audio_only else None
        if not audio_only and fullscreen_meta:
            jobs_db[job_id]["fullscreen_download_url"] = f"/api/reel/download-video-fullscreen/{job_id}"
            jobs_db[job_id]["fullscreen_metadata"] = fullscreen_meta
        else:
            jobs_db[job_id]["fullscreen_download_url"] = None
            jobs_db[job_id]["fullscreen_metadata"] = None
        jobs_db[job_id]["metadata"] = metadata
        jobs_db[job_id]["video_metadata"] = video_metadata
        jobs_db[job_id]["error"] = None
        logger.info(f"Job {job_id} ({platform}, audio_only={audio_only}) completed successfully.")

    except MediaRetrievalError as me:
        logger.warning(f"Media retrieval error for job {job_id}: {me.message}")
        jobs_db[job_id]["status"] = JobStatusEnum.FAILED
        jobs_db[job_id]["error"] = me.message
        if "photo" in me.message.lower() or "image" in me.message.lower():
            jobs_db[job_id]["current_step"] = "Post contains only photos/images (no video or audio stream)."
        else:
            jobs_db[job_id]["current_step"] = f"Failed to retrieve public {platform_name} media."
    except NoAudioStreamError as ne:
        logger.warning(f"No audio stream for job {job_id}: {ne}")
        jobs_db[job_id]["status"] = JobStatusEnum.FAILED
        jobs_db[job_id]["error"] = f"This {platform_name} video does not contain an audio stream."
        jobs_db[job_id]["current_step"] = "No audio stream detected."
    except ConversionTimeoutError as te:
        logger.error(f"Conversion timeout for job {job_id}: {te}")
        jobs_db[job_id]["status"] = JobStatusEnum.FAILED
        jobs_db[job_id]["error"] = "Processing timed out. Please try again."
        jobs_db[job_id]["current_step"] = "Processing timed out."
    except FFmpegError as fe:
        logger.error(f"FFmpeg error for job {job_id}: {fe}")
        jobs_db[job_id]["status"] = JobStatusEnum.FAILED
        jobs_db[job_id]["error"] = "Audio conversion failed. Please try again."
        jobs_db[job_id]["current_step"] = "Audio conversion failed."
    except Exception as ex:
        logger.error(f"Unexpected error processing job {job_id}: {ex}", exc_info=True)
        jobs_db[job_id]["status"] = JobStatusEnum.FAILED
        jobs_db[job_id]["error"] = "An unexpected error occurred during processing."
        jobs_db[job_id]["current_step"] = "Processing failed."


@router.post(
    "/convert",
    response_model=ConvertResponse,
    status_code=status.HTTP_200_OK,
    responses={
        400: {"model": ErrorResponse, "description": "Validation or bad request error"},
        429: {"description": "Too many requests"}
    },
    summary="Submit a video/audio URL for conversion",
    description="Validates a public Instagram, YouTube, or Facebook URL, extracts audio, and converts to MP3."
)
async def convert_reel(
    payload: ConvertRequest,
    background_tasks: BackgroundTasks
):
    # Validate and normalize URL across supported platforms
    try:
        platform_choice = payload.platform or "auto"
        normalized_url, media_id, detected_platform = validate_and_normalize_url(
            payload.url,
            platform_choice
        )
    except ValidationError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"success": False, "error": ve.message}
        )

    if detected_platform == "youtube" and not settings.is_youtube_enabled:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "success": False,
                "error": (
                    "YouTube downloads are disabled on the live server. "
                    "Please run the Localhost backend and select 'Localhost' in Server Settings to use YouTube."
                )
            }
        )

    bitrate = payload.bitrate or settings.DEFAULT_BITRATE
    job_id = str(uuid.uuid4())

    # Initialize job in store
    jobs_db[job_id] = {
        "job_id": job_id,
        "platform": detected_platform,
        "media_kind": "video",
        "status": JobStatusEnum.VALIDATING,
        "progress": 5,
        "current_step": f"Initializing {detected_platform.capitalize()} conversion job...",
        "download_url": None,
        "video_download_url": None,
        "fullscreen_download_url": None,
        "zip_download_url": None,
        "metadata": None,
        "video_metadata": None,
        "fullscreen_metadata": None,
        "post_metadata": None,
        "media_items": None,
        "error": None,
        "url": normalized_url,
        "bitrate": bitrate,
        "audio_only": bool(payload.audio_only)
    }

    # Queue background processing
    background_tasks.add_task(
        process_conversion_task,
        job_id,
        normalized_url,
        bitrate,
        detected_platform,
        bool(payload.audio_only)
    )

    return ConvertResponse(job_id=job_id, status="processing")


@router.get(
    "/status/{job_id}",
    response_model=JobStatusResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid Job ID"},
        404: {"model": ErrorResponse, "description": "Job not found"}
    },
    summary="Get status of conversion job",
    description="Poll this endpoint to retrieve conversion progress, status, metadata, and download link."
)
async def get_job_status(job_id: str):
    # Validate Job ID format to protect against path traversal
    try:
        valid_id = validate_job_id(job_id)
    except ValidationError:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"success": False, "error": "Invalid job ID."}
        )

    job = jobs_db.get(valid_id)
    if not job:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"success": False, "error": "Conversion job not found or expired."}
        )

    meta_obj = AudioMetadata(**job["metadata"]) if job.get("metadata") else None
    video_meta_obj = VideoMetadata(**job["video_metadata"]) if job.get("video_metadata") else None
    fullscreen_meta_obj = VideoMetadata(**job["fullscreen_metadata"]) if job.get("fullscreen_metadata") else None
    post_meta_obj = PostMetadata(**job["post_metadata"]) if job.get("post_metadata") else None
    media_items_list = [PostMediaItem(**item) for item in job["media_items"]] if job.get("media_items") else None

    return JobStatusResponse(
        job_id=valid_id,
        status=job["status"],
        platform=job.get("platform", "instagram"),
        media_kind=job.get("media_kind", "video"),
        progress=job.get("progress", 0),
        current_step=job.get("current_step"),
        download_url=job.get("download_url"),
        video_download_url=job.get("video_download_url"),
        fullscreen_download_url=job.get("fullscreen_download_url"),
        zip_download_url=job.get("zip_download_url"),
        metadata=meta_obj,
        video_metadata=video_meta_obj,
        fullscreen_metadata=fullscreen_meta_obj,
        post_metadata=post_meta_obj,
        media_items=media_items_list,
        error=job.get("error")
    )


def make_content_disposition_header(filename: str, default_fallback: str = "media") -> str:
    """
    Constructs an RFC 6266 / RFC 5987 compliant Content-Disposition header.
    Features:
    - Pure ASCII fallback `filename="..."` (safe for older clients and latin-1 HTTP headers)
    - UTF-8 percent-encoded `filename*=utf-8''...` (preserves full Unicode titles in modern browsers)
    - Guarantees no characters outside ASCII (0-127), preventing UnicodeEncodeError in Starlette/uvicorn.
    """
    path_obj = Path(filename)
    ext = path_obj.suffix
    stem = path_obj.stem

    # Build ASCII-only fallback filename
    ascii_stem = "".join(c for c in stem if c.isascii() and (c.isalnum() or c in (" ", "-", "_")))
    # Normalize consecutive separators and strip leading/trailing separators
    ascii_stem = re.sub(r'[-_\s]+', '_', ascii_stem).strip('_- ')
    if not ascii_stem:
        ascii_stem = default_fallback
    # Sanitize quotes and control chars
    ascii_stem = re.sub(r'["\r\n\\]', '', ascii_stem)
    ascii_fallback = f"{ascii_stem}{ext}"

    # UTF-8 percent-encoded filename for full Unicode support
    encoded_filename = quote(filename, encoding="utf-8")

    return f'attachment; filename="{ascii_fallback}"; filename*=utf-8\'\'{encoded_filename}'


@router.get(
    "/download-video/{job_id}",
    summary="Download original Reel MP4 video",
    description="Returns the downloaded Instagram Reel MP4 video as an attachment."
)
async def download_video(job_id: str):
    # Validate Job ID format
    try:
        valid_id = validate_job_id(job_id)
    except ValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job ID.")

    job_dir = cleanup_service.get_job_dir(valid_id)
    video_file = job_dir / "video.mp4"
    if not video_file.exists():
        candidates = list(job_dir.glob("input.*"))
        if candidates:
            video_file = candidates[0]

    if not video_file.exists() or video_file.stat().st_size == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested video file not found or has expired."
        )

    filename = "instagram_reel.mp4"
    job = jobs_db.get(valid_id)
    if job and job.get("video_metadata") and job["video_metadata"].get("filename"):
        filename = job["video_metadata"]["filename"]

    cd_header = make_content_disposition_header(filename, default_fallback="video")

    return FileResponse(
        path=str(video_file),
        media_type="video/mp4",
        filename=filename,
        headers={
            "Content-Disposition": cd_header,
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


@router.get(
    "/download-video-fullscreen/{job_id}",
    summary="Download full-screen cropped MP4 video",
    description="Returns the cropped 16:9 full-screen MP4 video file as an attachment."
)
async def download_video_fullscreen(job_id: str):
    # Validate Job ID format
    try:
        valid_id = validate_job_id(job_id)
    except ValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job ID.")

    job_dir = cleanup_service.get_job_dir(valid_id)
    video_file = job_dir / "video_fullscreen.mp4"

    if not video_file.exists() or video_file.stat().st_size == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Full-screen video file not found or has expired."
        )

    filename = "video_fullscreen.mp4"
    job = jobs_db.get(valid_id)
    if job and job.get("fullscreen_metadata") and job["fullscreen_metadata"].get("filename"):
        filename = job["fullscreen_metadata"]["filename"]

    cd_header = make_content_disposition_header(filename, default_fallback="video_fullscreen")

    return FileResponse(
        path=str(video_file),
        media_type="video/mp4",
        filename=filename,
        headers={
            "Content-Disposition": cd_header,
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


@router.get(
    "/download/{job_id}",
    summary="Download converted MP3 audio",
    description="Returns the generated MP3 file as an attachment."
)
async def download_mp3(job_id: str):
    # Validate Job ID format
    try:
        valid_id = validate_job_id(job_id)
    except ValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job ID.")

    job_dir = cleanup_service.get_job_dir(valid_id)
    mp3_file = job_dir / "output.mp3"

    if not mp3_file.exists() or mp3_file.stat().st_size == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested audio file not found or has expired."
        )

    filename = "instagram_reel_audio.mp3"
    job = jobs_db.get(valid_id)
    if job and job.get("metadata") and job["metadata"].get("filename"):
        filename = job["metadata"]["filename"]

    cd_header = make_content_disposition_header(filename, default_fallback="audio")

    return FileResponse(
        path=str(mp3_file),
        media_type="audio/mpeg",
        filename=filename,
        headers={
            "Content-Disposition": cd_header,
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


@router.get(
    "/download-item/{job_id}/{item_index}",
    summary="Download or preview an individual Instagram post/carousel item",
    description="Returns a single photo or video item from a downloaded Instagram post or carousel."
)
async def download_post_item(
    job_id: str,
    item_index: int,
    inline: bool = Query(default=False, description="Serve inline for preview instead of attachment")
):
    try:
        valid_id = validate_job_id(job_id)
    except ValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job ID.")

    if item_index < 1 or item_index > 100:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid item index.")

    job_dir = cleanup_service.get_job_dir(valid_id)
    items_dir = job_dir / "items"
    matches = [
        f for f in items_dir.glob(f"item_{item_index:02d}.*")
        if f.is_file() and f.stat().st_size > 0
    ]
    if not matches:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested post item not found or has expired."
        )

    item_file = matches[0]
    ext = item_file.suffix.lower()
    mime_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".mp4": "video/mp4",
    }
    media_type = mime_map.get(ext, "application/octet-stream")
    filename = f"instagram_post_{item_index:02d}{ext}"

    job = jobs_db.get(valid_id)
    if job and job.get("media_items"):
        for item in job["media_items"]:
            if item.get("index") == item_index:
                filename = item.get("filename") or filename
                media_type = item.get("content_type") or media_type
                break

    if inline:
        headers = {
            "Content-Disposition": "inline",
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
        return FileResponse(path=str(item_file), media_type=media_type, headers=headers)

    cd_header = make_content_disposition_header(filename, default_fallback=f"post_item_{item_index:02d}")
    return FileResponse(
        path=str(item_file),
        media_type=media_type,
        filename=filename,
        headers={
            "Content-Disposition": cd_header,
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


@router.get(
    "/download-zip/{job_id}",
    summary="Download all carousel post items as a ZIP archive",
    description="Returns a ZIP file containing all downloaded photos and videos from an Instagram carousel post."
)
async def download_post_zip(job_id: str):
    try:
        valid_id = validate_job_id(job_id)
    except ValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job ID.")

    job_dir = cleanup_service.get_job_dir(valid_id)
    zip_file = job_dir / "post_media.zip"
    if not zip_file.exists() or zip_file.stat().st_size == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested ZIP archive not found or has expired."
        )

    filename = "instagram_post.zip"
    job = jobs_db.get(valid_id)
    if job and job.get("post_metadata") and job["post_metadata"].get("zip_filename"):
        filename = job["post_metadata"]["zip_filename"]

    cd_header = make_content_disposition_header(filename, default_fallback="instagram_post")
    return FileResponse(
        path=str(zip_file),
        media_type="application/zip",
        filename=filename,
        headers={
            "Content-Disposition": cd_header,
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )
