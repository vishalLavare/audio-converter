import asyncio
import logging
import re
import subprocess
import urllib.parse
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx
from app.config import settings

logger = logging.getLogger(__name__)


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _format_duration(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    try:
        total = max(0, int(round(float(seconds))))
        m, s = divmod(total, 60)
        return f"{m:02d}:{s:02d}"
    except (TypeError, ValueError):
        return None


def _sanitize_slug(value: Optional[str], fallback: str = "post", max_len: int = 32) -> str:
    if not value:
        return fallback
    cleaned = "".join(c for c in str(value) if c.isalnum() or c in ("-", "_")).strip("-_")
    return (cleaned[:max_len] or fallback)


def _pick_best_thumbnail(thumbnails: List[Dict]) -> Optional[Dict]:
    """
    Selects the highest-resolution original image candidate from yt-dlp thumbnails.
    Instagram returns image_versions2.candidates with full-res first; yt-dlp reverses
    that list, and often omits numeric width/height. When dimensions are missing, we
    inspect the Instagram `stp` query param to prefer uncropped, unscaled originals.
    """
    valid = [t for t in (thumbnails or []) if isinstance(t, dict) and t.get("url")]
    if not valid:
        return None

    with_dims = [
        t for t in valid
        if isinstance(t.get("width"), (int, float)) and isinstance(t.get("height"), (int, float))
        and t["width"] > 0 and t["height"] > 0
    ]
    if with_dims:
        return max(with_dims, key=lambda t: t["width"] * t["height"])

    # Score based on URL `stp` transformation parameter (no crop/downscale = best)
    def score_thumb(idx_and_t: Tuple[int, Dict]) -> Tuple[int, int, int, int]:
        idx, thumb = idx_and_t
        url = thumb["url"]
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        stp = (qs.get("stp") or [""])[0].lower()
        is_cropped = 1 if re.search(r"(?:^|_)c\d+\.", stp) else 0
        size_match = re.search(r"_[sp](\d+)x(\d+)", stp)
        if not size_match:
            # Original unscaled (no _sWxH or _pWxH token)
            is_unscaled = 1
            dim_area = 10**9
        else:
            is_unscaled = 0
            dim_area = int(size_match.group(1)) * int(size_match.group(2))
        return (1 - is_cropped, is_unscaled, dim_area, idx)

    return max(enumerate(valid), key=score_thumb)[1]


def _detect_image_ext_and_mime(content_type: Optional[str], url: str) -> Tuple[str, str]:
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype == "image/png":
        return ".png", "image/png"
    if ctype == "image/webp":
        return ".webp", "image/webp"
    if ctype in ("image/jpeg", "image/jpg"):
        return ".jpg", "image/jpeg"

    path_lower = urllib.parse.urlparse(url).path.lower()
    if path_lower.endswith(".png"):
        return ".png", "image/png"
    if path_lower.endswith(".webp"):
        return ".webp", "image/webp"
    return ".jpg", "image/jpeg"


def _is_video_entry(entry: Dict) -> bool:
    formats = entry.get("formats") or []
    return any(isinstance(f, dict) and (f.get("url") or f.get("manifest_url")) for f in formats)


class MediaRetrievalError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class MediaService:
    def __init__(self):
        pass

    async def retrieve_public_media(
        self,
        normalized_url: str,
        output_dir: Path,
        platform: str = "auto",
        audio_only: bool = False
    ) -> Tuple[Path, Dict]:
        """
        Downloads publicly accessible media from Instagram, YouTube, or Facebook
        without authentication bypass, DRM defeat, or illegal scraping.
        
        Returns:
            Tuple of (downloaded_file_path, extracted_info_dict)
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._download_media_sync, normalized_url, output_dir, platform, audio_only),
                timeout=float(settings.DOWNLOAD_TIMEOUT_SECONDS)
            )
        except asyncio.TimeoutError:
            logger.warning(f"Download timed out for URL: {normalized_url}")
            raise MediaRetrievalError("Processing timed out. Please try again.")

    async def retrieve_public_reel(self, normalized_url: str, output_dir: Path) -> Path:
        """
        Backward compatible method for Instagram Reels.
        """
        file_path, _ = await self.retrieve_public_media(normalized_url, output_dir, platform="instagram")
        return file_path

    def _resolve_cookies_file(self) -> Optional[str]:
        if getattr(settings, "COOKIES_FILE", None) and Path(settings.COOKIES_FILE).is_file():
            return settings.COOKIES_FILE
        if (Path(settings.TEMP_DIR) / "cookies.txt").is_file():
            return str(Path(settings.TEMP_DIR) / "cookies.txt")
        if (Path(__file__).resolve().parent.parent.parent / "cookies.txt").is_file():
            return str(Path(__file__).resolve().parent.parent.parent / "cookies.txt")
        if getattr(settings, "YOUTUBE_COOKIES_TEXT", None) and settings.YOUTUBE_COOKIES_TEXT.strip():
            cookie_path = Path(settings.TEMP_DIR) / "youtube_cookies.txt"
            cookie_path.write_text(settings.YOUTUBE_COOKIES_TEXT.strip(), encoding="utf-8")
            return str(cookie_path)
        return None

    async def inspect_instagram_post(self, normalized_url: str) -> Dict:
        """
        Inspects a public Instagram /p/ post without downloading to determine whether
        it is a single video, single photo, or multi-item carousel (photos/videos/mixed).
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._inspect_instagram_post_sync, normalized_url),
                timeout=float(min(settings.DOWNLOAD_TIMEOUT_SECONDS, 60))
            )
        except asyncio.TimeoutError:
            raise MediaRetrievalError("Processing timed out. Please try again.")

    def _inspect_instagram_post_sync(self, normalized_url: str) -> Dict:
        try:
            import yt_dlp
        except ImportError:
            raise MediaRetrievalError("Media extractor service is unavailable.")

        ydl_opts = {
            "skip_download": True,
            "ignore_no_formats_error": True,
            "socket_timeout": 30,
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": False,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        }
        cookies_file = self._resolve_cookies_file()
        if cookies_file:
            ydl_opts["cookiefile"] = cookies_file

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(normalized_url, download=False)
        except yt_dlp.utils.DownloadError as de:
            err_msg = str(de).lower()
            logger.info(f"yt-dlp inspect error for {normalized_url}: {de}")
            if "private" in err_msg:
                raise MediaRetrievalError("Private Instagram content is not accessible.")
            if any(k in err_msg for k in ["login", "checkpoint", "auth", "sign in"]):
                raise MediaRetrievalError(
                    "Unable to access this Instagram post. "
                    "Please verify that the link is publicly accessible without login requirements."
                )
            if any(k in err_msg for k in ["not found", "404", "unavailable", "does not exist", "deleted"]):
                raise MediaRetrievalError("This Instagram post is unavailable or has been removed.")
            if any(k in err_msg for k in ["timed out", "timeout"]):
                raise MediaRetrievalError("Processing timed out. Please try again.")
            raise MediaRetrievalError("Unable to access this public Instagram post. Please check the URL and try again.")
        except Exception as e:
            logger.error(f"Unexpected error inspecting Instagram post: {e}")
            raise MediaRetrievalError("Unable to process this Instagram post. Please check the link.")

        if not info or not isinstance(info, dict):
            raise MediaRetrievalError(
                "Unable to access this public Instagram post. "
                "Please verify that the content is publicly accessible."
            )

        raw_entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        if raw_entries:
            if len(raw_entries) == 1:
                kind = "single_video" if _is_video_entry(raw_entries[0]) else "single_image"
            else:
                kind = "carousel"
            return {"kind": kind, "info": info, "entries": raw_entries}

        if _is_video_entry(info):
            return {"kind": "single_video", "info": info, "entries": [info]}
        if _pick_best_thumbnail(info.get("thumbnails") or []):
            return {"kind": "single_image", "info": info, "entries": [info]}

        raise MediaRetrievalError(
            "Unable to find downloadable photos or videos in this Instagram post."
        )

    async def download_instagram_post_items(
        self,
        info: Dict,
        entries: List[Dict],
        output_dir: Path,
        job_id: str,
        progress_callback=None
    ) -> Tuple[List[Dict], Dict, Optional[Path]]:
        """
        Downloads all photos and videos from an Instagram single-photo or carousel post
        into output_dir/items and creates a ZIP archive when there are multiple items.
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._download_instagram_post_items_sync,
                    info,
                    entries,
                    output_dir,
                    job_id,
                    progress_callback
                ),
                timeout=float(settings.DOWNLOAD_TIMEOUT_SECONDS)
            )
        except asyncio.TimeoutError:
            raise MediaRetrievalError("Processing timed out. Please try again.")

    def _download_instagram_post_items_sync(
        self,
        info: Dict,
        entries: List[Dict],
        output_dir: Path,
        job_id: str,
        progress_callback=None
    ) -> Tuple[List[Dict], Dict, Optional[Path]]:
        items_dir = output_dir / "items"
        items_dir.mkdir(parents=True, exist_ok=True)

        max_item_bytes = settings.MAX_DOWNLOAD_SIZE_MB * 1024 * 1024
        max_total_bytes = max_item_bytes * 5

        from app.services.ffmpeg_service import ffmpeg_service
        ffmpeg_bin = None
        try:
            ffmpeg_bin = ffmpeg_service.get_ffmpeg_binary()
        except Exception:
            pass
        cookies_file = self._resolve_cookies_file()

        channel = info.get("channel") or info.get("uploader") or info.get("id") or "post"
        slug = _sanitize_slug(channel, fallback=_sanitize_slug(info.get("id"), fallback="post"))
        base_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Referer": "https://www.instagram.com/",
            "Accept-Language": "en-US,en;q=0.9",
        }

        total = len(entries)
        media_items: List[Dict] = []
        downloaded_files: List[Tuple[Path, str]] = []
        image_count = 0
        video_count = 0
        total_size_bytes = 0

        with httpx.Client(headers=base_headers, follow_redirects=True, timeout=30.0) as client:
            for idx, entry in enumerate(entries, start=1):
                if progress_callback:
                    try:
                        progress_callback(idx, total)
                    except Exception:
                        pass

                entry_headers = dict(base_headers)
                if isinstance(entry.get("http_headers"), dict):
                    entry_headers.update(entry["http_headers"])

                stem = items_dir / f"item_{idx:02d}"
                if _is_video_entry(entry):
                    dest_mp4 = self._download_carousel_video_sync(
                        entry=entry,
                        dest_mp4=stem.with_suffix(".mp4"),
                        client=client,
                        headers=entry_headers,
                        max_bytes=max_item_bytes,
                        ffmpeg_bin=ffmpeg_bin,
                        cookies_file=cookies_file
                    )
                    if not dest_mp4 or not dest_mp4.exists() or dest_mp4.stat().st_size == 0:
                        logger.warning(f"Skipping empty carousel video item {idx} for job {job_id}")
                        continue

                    size_bytes = dest_mp4.stat().st_size
                    if total_size_bytes + size_bytes > max_total_bytes:
                        dest_mp4.unlink(missing_ok=True)
                        raise MediaRetrievalError(
                            f"Post exceeds the maximum permitted total size of {settings.MAX_DOWNLOAD_SIZE_MB * 5}MB."
                        )
                    total_size_bytes += size_bytes
                    video_count += 1
                    filename = f"instagram_{slug}_{idx:02d}.mp4"
                    downloaded_files.append((dest_mp4, filename))
                    media_items.append({
                        "index": idx,
                        "media_type": "video",
                        "filename": filename,
                        "download_url": f"/api/reel/download-item/{job_id}/{idx}",
                        "content_type": "video/mp4",
                        "file_size": _format_size(size_bytes),
                        "file_size_bytes": size_bytes,
                        "width": entry.get("width") if isinstance(entry.get("width"), int) else None,
                        "height": entry.get("height") if isinstance(entry.get("height"), int) else None,
                        "duration": _format_duration(entry.get("duration")),
                    })
                else:
                    best_thumb = _pick_best_thumbnail(entry.get("thumbnails") or [])
                    if not best_thumb or not best_thumb.get("url"):
                        logger.warning(f"No thumbnail URL for carousel image item {idx} in job {job_id}")
                        continue

                    img_path, mime_type, size_bytes = self._download_image_sync(
                        client=client,
                        image_url=best_thumb["url"],
                        headers=entry_headers,
                        dest_stem=stem,
                        max_bytes=max_item_bytes
                    )
                    if total_size_bytes + size_bytes > max_total_bytes:
                        img_path.unlink(missing_ok=True)
                        raise MediaRetrievalError(
                            f"Post exceeds the maximum permitted total size of {settings.MAX_DOWNLOAD_SIZE_MB * 5}MB."
                        )
                    total_size_bytes += size_bytes
                    image_count += 1
                    ext = img_path.suffix
                    filename = f"instagram_{slug}_{idx:02d}{ext}"
                    downloaded_files.append((img_path, filename))
                    media_items.append({
                        "index": idx,
                        "media_type": "image",
                        "filename": filename,
                        "download_url": f"/api/reel/download-item/{job_id}/{idx}",
                        "content_type": mime_type,
                        "file_size": _format_size(size_bytes),
                        "file_size_bytes": size_bytes,
                        "width": int(best_thumb["width"]) if isinstance(best_thumb.get("width"), (int, float)) else None,
                        "height": int(best_thumb["height"]) if isinstance(best_thumb.get("height"), (int, float)) else None,
                        "duration": None,
                    })

        if not media_items:
            raise MediaRetrievalError("Unable to download any photos or videos from this Instagram post.")

        zip_path: Optional[Path] = None
        zip_filename: Optional[str] = None
        if len(downloaded_files) > 1:
            zip_filename = f"instagram_{slug}_post.zip"
            zip_path = output_dir / "post_media.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for file_path, arc_name in downloaded_files:
                    zf.write(file_path, arcname=arc_name)

        post_metadata = {
            "title": info.get("title") or f"Post by {channel}",
            "caption": info.get("description"),
            "uploader": info.get("uploader"),
            "channel": info.get("channel"),
            "platform": "instagram",
            "item_count": len(media_items),
            "image_count": image_count,
            "video_count": video_count,
            "zip_filename": zip_filename,
            "total_size": _format_size(total_size_bytes),
            "total_size_bytes": total_size_bytes,
        }
        return media_items, post_metadata, zip_path

    def _download_image_sync(
        self,
        client: httpx.Client,
        image_url: str,
        headers: Dict,
        dest_stem: Path,
        max_bytes: int
    ) -> Tuple[Path, str, int]:
        try:
            with client.stream("GET", image_url, headers=headers) as resp:
                if resp.status_code != 200:
                    raise MediaRetrievalError(
                        f"Failed to download image from Instagram (HTTP {resp.status_code})."
                    )
                ext, mime_type = _detect_image_ext_and_mime(resp.headers.get("content-type"), image_url)
                dest_path = dest_stem.with_suffix(ext)
                size_bytes = 0
                with open(dest_path, "wb") as f_out:
                    for chunk in resp.iter_bytes(chunk_size=32768):
                        if not chunk:
                            continue
                        size_bytes += len(chunk)
                        if size_bytes > max_bytes:
                            f_out.close()
                            dest_path.unlink(missing_ok=True)
                            raise MediaRetrievalError(
                                f"Image exceeds the maximum permitted size of {settings.MAX_DOWNLOAD_SIZE_MB}MB."
                            )
                        f_out.write(chunk)
        except MediaRetrievalError:
            raise
        except Exception as e:
            logger.warning(f"Image download error for {image_url[:80]}: {e}")
            raise MediaRetrievalError("Failed to download image from this Instagram post.")

        if size_bytes == 0:
            dest_path.unlink(missing_ok=True)
            raise MediaRetrievalError("Downloaded image was empty.")
        return dest_path, mime_type, size_bytes

    def _download_carousel_video_sync(
        self,
        entry: Dict,
        dest_mp4: Path,
        client: httpx.Client,
        headers: Dict,
        max_bytes: int,
        ffmpeg_bin: Optional[str],
        cookies_file: Optional[str]
    ) -> Optional[Path]:
        # Prefer progressive muxed mp4 format URL when available (fast, no extra API call)
        formats = entry.get("formats") or []
        muxed = [
            f for f in formats
            if isinstance(f, dict)
            and f.get("url")
            and f.get("ext") == "mp4"
            and f.get("vcodec") not in (None, "none")
            and f.get("acodec") not in (None, "none")
        ]
        if muxed:
            best_muxed = max(
                muxed,
                key=lambda f: ((f.get("height") or 0) * (f.get("width") or 0), f.get("tbr") or 0)
            )
            try:
                with client.stream("GET", best_muxed["url"], headers=headers) as resp:
                    if resp.status_code == 200:
                        size_bytes = 0
                        with open(dest_mp4, "wb") as f_out:
                            for chunk in resp.iter_bytes(chunk_size=65536):
                                if not chunk:
                                    continue
                                size_bytes += len(chunk)
                                if size_bytes > max_bytes:
                                    f_out.close()
                                    dest_mp4.unlink(missing_ok=True)
                                    raise MediaRetrievalError(
                                        f"Video exceeds the maximum permitted size of {settings.MAX_DOWNLOAD_SIZE_MB}MB."
                                    )
                                f_out.write(chunk)
                        if size_bytes > 0:
                            return dest_mp4
            except MediaRetrievalError:
                raise
            except Exception as e:
                logger.info(f"Direct carousel video download failed, falling back to yt-dlp: {e}")
                dest_mp4.unlink(missing_ok=True)

        # Fallback: use yt-dlp directly on the individual carousel item URL (handles split DASH streams)
        item_id = entry.get("id")
        if not item_id:
            return None

        import yt_dlp
        out_tmpl = str(dest_mp4.with_suffix("")) + ".%(ext)s"
        ydl_opts = {
            "outtmpl": out_tmpl,
            "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080][acodec!=none]/best[acodec!=none]/bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
            "max_filesize": max_bytes,
            "socket_timeout": 30,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "http_headers": headers,
        }
        if ffmpeg_bin:
            ydl_opts["ffmpeg_location"] = ffmpeg_bin
        if cookies_file:
            ydl_opts["cookiefile"] = cookies_file

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([f"https://www.instagram.com/p/{item_id}/"])
        except Exception as e:
            logger.warning(f"yt-dlp fallback failed for carousel video {item_id}: {e}")
            return None

        if dest_mp4.exists() and dest_mp4.stat().st_size > 0:
            return dest_mp4
        candidates = [
            f for f in dest_mp4.parent.glob(f"{dest_mp4.stem}.*")
            if not f.name.endswith((".part", ".ytdl")) and f.is_file() and f.stat().st_size > 0
        ]
        if candidates:
            candidates[0].rename(dest_mp4)
            return dest_mp4
        return None

    def _download_media_sync(
        self,
        normalized_url: str,
        output_dir: Path,
        platform: str = "auto",
        audio_only: bool = False
    ) -> Tuple[Path, Dict]:
        output_template = str(output_dir / "input.%(ext)s")
        max_bytes = settings.MAX_DOWNLOAD_SIZE_MB * 1024 * 1024

        try:
            import yt_dlp
        except ImportError:
            raise MediaRetrievalError("Media extractor service is unavailable.")

        from app.services.ffmpeg_service import ffmpeg_service
        ffmpeg_bin = None
        try:
            ffmpeg_bin = ffmpeg_service.get_ffmpeg_binary()
        except Exception:
            pass

        format_selector = (
            "bestaudio/best[acodec!=none]/best"
            if audio_only
            else "bestvideo[height<=1080]+bestaudio/best[height<=1080][acodec!=none]/best[acodec!=none]/bestaudio/bestvideo+bestaudio/best"
        )

        ydl_opts = {
            "outtmpl": output_template,
            "format": format_selector,
            "max_filesize": max_bytes,
            "socket_timeout": 30,
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": False,
            "noplaylist": True,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        }

        if not audio_only:
            ydl_opts["merge_output_format"] = "mp4"

        # Provide direct ffmpeg binary location to yt-dlp
        if ffmpeg_bin:
            ydl_opts["ffmpeg_location"] = ffmpeg_bin

        # Optional cookie file for YouTube bot-detection bypass
        cookies_file = self._resolve_cookies_file()

        if cookies_file:
            ydl_opts["cookiefile"] = cookies_file
            # Authed clients that natively support cookies
            ydl_opts["extractor_args"] = {
                "youtube": {
                    "player_client": ["web_embedded", "tv_downgraded", "web"]
                }
            }
        else:
            # Unauthenticated: avoid 'android' which triggers the 'Sign in to confirm you're not a bot' challenge on datacenter IPs
            ydl_opts["extractor_args"] = {
                "youtube": {
                    "player_client": ["visionos", "tv", "ios", "web"]
                }
            }

        extracted_info = {}
        platform_label = platform.capitalize() if platform and platform != "auto" else "platform"

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(normalized_url, download=True)
                if not info:
                    raise MediaRetrievalError(
                        f"Unable to access this public {platform_label} media. "
                        "Please verify that the content is publicly accessible."
                    )
                extracted_info = {
                    "title": info.get("title"),
                    "duration": info.get("duration"),
                    "uploader": info.get("uploader"),
                    "thumbnail": info.get("thumbnail"),
                    "id": info.get("id"),
                }
        except yt_dlp.utils.MaxDownloadsReached:
            raise MediaRetrievalError(f"Video exceeds the maximum permitted size of {settings.MAX_DOWNLOAD_SIZE_MB}MB.")
        except yt_dlp.utils.DownloadError as de:
            err_msg = str(de).lower()
            logger.info(f"yt-dlp download error for {normalized_url}: {de}")

            if "private" in err_msg:
                raise MediaRetrievalError(f"Private {platform_label} content is not accessible.")
            elif any(k in err_msg for k in ["login", "checkpoint", "auth", "sign in", "confirm you're not a bot"]):
                if platform == "youtube":
                    raise MediaRetrievalError(
                        "YouTube bot verification is active for this cloud server IP. "
                        "Please select 'Localhost' in Server Settings or supply YouTube cookies."
                    )
                else:
                    raise MediaRetrievalError(
                        f"Unable to access this {platform_label} video. "
                        "Please verify that the link is publicly accessible without login requirements."
                    )
            elif any(k in err_msg for k in ["no video formats", "no formats found", "no video", "has no video", "no media found"]):
                raise MediaRetrievalError(
                    f"This {platform_label} post contains only photos/images without a video or audio stream. Only video posts and reels can be converted."
                )
            elif any(k in err_msg for k in ["not found", "404", "unavailable", "does not exist", "deleted"]):
                raise MediaRetrievalError(f"This {platform_label} video is unavailable or has been removed.")
            elif any(k in err_msg for k in ["timed out", "timeout"]):
                raise MediaRetrievalError("Processing timed out. Please try again.")
            elif "max-filesize" in err_msg or "too large" in err_msg:
                raise MediaRetrievalError(f"Video exceeds the maximum permitted size of {settings.MAX_DOWNLOAD_SIZE_MB}MB.")
            else:
                raise MediaRetrievalError(
                    f"Unable to access this public {platform_label} media. Please check the URL and try again."
                )
        except Exception as e:
            logger.error(f"Unexpected error while retrieving media: {e}")
            raise MediaRetrievalError(
                f"Unable to process this {platform_label} media. Please check the link."
            )

        # Locate downloaded input media file(s), ignoring partial temp files
        candidates = [
            f for f in output_dir.glob("input.*")
            if not f.name.endswith((".part", ".ytdl")) and f.is_file() and f.stat().st_size > 0
        ]
        if not candidates:
            raise MediaRetrievalError("Unable to retrieve the publicly accessible media.")

        if audio_only:
            # Sort candidate audio files by size (largest first) and select primary
            candidates.sort(key=lambda f: f.stat().st_size, reverse=True)
            downloaded_file = candidates[0]
        else:
            merged_mp4 = output_dir / "input.mp4"
            if merged_mp4.exists() and merged_mp4.stat().st_size > 0:
                downloaded_file = merged_mp4
            else:
                # Fallback: if separate video and audio streams downloaded without automatic merging
                v_files = [f for f in candidates if any(k in f.name for k in ["v.", ".v", "video"])]
                a_files = [f for f in candidates if any(k in f.name for k in ["a.", ".a", "audio", "m4a", "webm", "opus"])]
                if v_files and a_files and ffmpeg_bin:
                    try:
                        logger.info("Merging downloaded split video and audio streams via FFmpeg...")
                        subprocess.run(
                            [ffmpeg_bin, "-y", "-i", str(v_files[0]), "-i", str(a_files[0]), "-c:v", "copy", "-c:a", "aac", str(merged_mp4)],
                            capture_output=True,
                            timeout=60,
                            check=True
                        )
                        downloaded_file = merged_mp4 if (merged_mp4.exists() and merged_mp4.stat().st_size > 0) else candidates[0]
                    except Exception as merge_err:
                        logger.warning(f"Fallback merge failed: {merge_err}")
                        downloaded_file = candidates[0]
                else:
                    candidates.sort(key=lambda f: (1 if f.suffix.lower() == ".mp4" else 0, f.stat().st_size), reverse=True)
                    downloaded_file = candidates[0]

        if downloaded_file.stat().st_size == 0:
            raise MediaRetrievalError("Downloaded media was empty.")

        if downloaded_file.stat().st_size > max_bytes:
            raise MediaRetrievalError(f"Video exceeds the maximum permitted size of {settings.MAX_DOWNLOAD_SIZE_MB}MB.")

        return downloaded_file, extracted_info


media_service = MediaService()
