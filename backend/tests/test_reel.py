import io
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routes.reel import jobs_db
from app.services.cleanup_service import CleanupService
from app.services.ffmpeg_service import (
    FFmpegService,
    NoAudioStreamError,
    ConversionTimeoutError,
    FFmpegError
)
from app.services.media_service import MediaRetrievalError
from app.utils.validators import (
    validate_and_normalize_reel_url,
    validate_job_id,
    ValidationError
)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def temp_test_dir():
    d = Path(tempfile.mkdtemp())
    yield d
    shutil.rmtree(d, ignore_errors=True)


# 1. URL Validation Tests
class TestUrlValidation:
    def test_valid_instagram_reel_urls(self):
        valid_urls = [
            "https://www.instagram.com/reel/Daf2gF3vCzS/",
            "https://instagram.com/reel/Daf2gF3vCzS",
            "https://www.instagram.com/reels/Daf2gF3vCzS/",
            "https://www.instagram.com/reel/ABC123_xyz-/?utm_source=ig_web_copy_link&igsh=MzRlODBiNWFlZA==",
            "http://www.instagram.com/reel/Daf2gF3vCzS/"
        ]
        for u in valid_urls:
            norm, code = validate_and_normalize_reel_url(u)
            assert norm.startswith("https://www.instagram.com/reel/")
            assert code in ["Daf2gF3vCzS", "ABC123_xyz-"]

    def test_invalid_urls(self):
        invalid_urls = [
            "",
            "not-a-url",
            "ftp://instagram.com/reel/123",
            "https://www.instagram.com/p/12345/",  # standard post, not reel
            "https://www.instagram.com/stories/user/123/",
        ]
        for u in invalid_urls:
            with pytest.raises(ValidationError):
                validate_and_normalize_reel_url(u)

    def test_non_instagram_urls(self):
        external_urls = [
            "https://tiktok.com/@user/video/123456",
            "https://youtube.com/watch?v=123",
            "https://evil.com/reel/Daf2gF3vCzS/",
        ]
        for u in external_urls:
            with pytest.raises(ValidationError) as exc:
                validate_and_normalize_reel_url(u)
            assert "Unsupported domain" in str(exc.value.message)

    def test_ssrf_protection(self):
        ssrf_targets = [
            "http://localhost:8000/reel/123",
            "http://127.0.0.1/reel/123",
            "http://192.168.1.1/reel/123",
            "http://10.0.0.1/reel/123",
            "http://169.254.169.254/reel/123",
        ]
        for target in ssrf_targets:
            with pytest.raises(ValidationError):
                validate_and_normalize_reel_url(target)


# 2. Job ID & Bitrate Validation Tests
class TestJobAndBitrateValidation:
    def test_validate_job_id_success(self):
        good_id = str(uuid.uuid4())
        assert validate_job_id(good_id) == good_id

    def test_validate_job_id_path_traversal(self):
        dangerous_ids = [
            "../../etc/passwd",
            "..\\..\\windows\\system32",
            "invalid-uuid",
            "12345",
            ""
        ]
        for bad_id in dangerous_ids:
            with pytest.raises(ValidationError):
                validate_job_id(bad_id)

    def test_invalid_bitrate(self, client):
        res = client.post(
            "/api/reel/convert",
            json={"url": "https://www.instagram.com/reel/Daf2gF3vCzS/", "bitrate": "500k"}
        )
        assert res.status_code == 422  # Pydantic validation failure


# 3. API Workflow Tests
class TestReelEndpoints:
    def test_convert_endpoint_valid_request(self, client):
        with patch("app.routes.reel.process_conversion_task") as mock_task:
            res = client.post(
                "/api/reel/convert",
                json={"url": "https://www.instagram.com/reel/Daf2gF3vCzS/", "bitrate": "192k"}
            )
            assert res.status_code == 200
            data = res.json()
            assert "job_id" in data
            assert data["status"] == "processing"

    def test_convert_endpoint_invalid_url(self, client):
        res = client.post(
            "/api/reel/convert",
            json={"url": "https://evil.com/video/123", "bitrate": "192k"}
        )
        assert res.status_code == 400
        data = res.json()
        assert data["success"] is False
        assert "error" in data

    def test_status_endpoint_invalid_job_id(self, client):
        res = client.get("/api/reel/status/not-a-valid-uuid")
        assert res.status_code == 400
        assert res.json()["success"] is False

    def test_status_endpoint_job_not_found(self, client):
        random_uuid = str(uuid.uuid4())
        res = client.get(f"/api/reel/status/{random_uuid}")
        assert res.status_code == 404
        assert res.json()["success"] is False

    def test_status_endpoint_active_job(self, client):
        test_job_id = str(uuid.uuid4())
        jobs_db[test_job_id] = {
            "job_id": test_job_id,
            "status": "completed",
            "progress": 100,
            "current_step": "Done",
            "download_url": f"/api/reel/download/{test_job_id}",
            "metadata": {
                "filename": "instagram_reel_audio.mp3",
                "duration": "00:30",
                "bitrate": "192 kbps",
                "file_size": "1.2 MB",
                "file_size_bytes": 1258291
            },
            "error": None
        }
        res = client.get(f"/api/reel/status/{test_job_id}")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "completed"
        assert data["progress"] == 100
        assert data["download_url"] == f"/api/reel/download/{test_job_id}"
        assert data["metadata"]["duration"] == "00:30"

    def test_download_endpoint_file_exists(self, client, temp_test_dir):
        test_job_id = str(uuid.uuid4())
        with patch("app.routes.reel.cleanup_service.get_job_dir", return_value=temp_test_dir):
            mp3_file = temp_test_dir / "output.mp3"
            mp3_file.write_bytes(b"dummy mp3 data content")

            res = client.get(f"/api/reel/download/{test_job_id}")
            assert res.status_code == 200
            assert res.headers["content-type"] == "audio/mpeg"
            assert "attachment; filename=\"instagram_reel_audio.mp3\"" in res.headers["content-disposition"]
            assert res.content == b"dummy mp3 data content"

    def test_download_endpoint_unicode_filename(self, client, temp_test_dir):
        """Verify downloading files with non-Latin-1 characters (e.g. Devanagari / Hindi) doesn't raise UnicodeEncodeError."""
        test_job_id = str(uuid.uuid4())
        jobs_db[test_job_id] = {
            "metadata": {"filename": "वीडियो_गीत_song.mp3"}
        }
        with patch("app.routes.reel.cleanup_service.get_job_dir", return_value=temp_test_dir):
            mp3_file = temp_test_dir / "output.mp3"
            mp3_file.write_bytes(b"unicode mp3 content")

            res = client.get(f"/api/reel/download/{test_job_id}")
            assert res.status_code == 200
            assert res.headers["content-type"] == "audio/mpeg"
            cd = res.headers["content-disposition"]
            # Must contain clean ASCII fallback
            assert 'filename="song.mp3"' in cd
            # Must contain UTF-8 encoded filename*
            assert "filename*=utf-8''" in cd
            # Header must be valid latin-1 encodable (HTTP standard)
            cd.encode("latin-1")
            assert res.content == b"unicode mp3 content"

    def test_download_video_endpoint_unicode_filename(self, client, temp_test_dir):
        """Verify downloading video with Unicode title doesn't fail."""
        test_job_id = str(uuid.uuid4())
        jobs_db[test_job_id] = {
            "video_metadata": {"filename": "नया_वीडियो.mp4"}
        }
        with patch("app.routes.reel.cleanup_service.get_job_dir", return_value=temp_test_dir):
            video_file = temp_test_dir / "video.mp4"
            video_file.write_bytes(b"unicode video content")

            res = client.get(f"/api/reel/download-video/{test_job_id}")
            assert res.status_code == 200
            assert res.headers["content-type"] == "video/mp4"
            cd = res.headers["content-disposition"]
            assert 'filename="video.mp4"' in cd
            assert "filename*=utf-8''" in cd
            cd.encode("latin-1")

    def test_download_endpoint_not_found(self, client):
        random_uuid = str(uuid.uuid4())
        res = client.get(f"/api/reel/download/{random_uuid}")
        assert res.status_code == 404

    def test_download_video_endpoint_file_exists(self, client, temp_test_dir):
        test_job_id = str(uuid.uuid4())
        with patch("app.routes.reel.cleanup_service.get_job_dir", return_value=temp_test_dir):
            video_file = temp_test_dir / "video.mp4"
            video_file.write_bytes(b"dummy mp4 video content")

            res = client.get(f"/api/reel/download-video/{test_job_id}")
            assert res.status_code == 200
            assert res.headers["content-type"] == "video/mp4"
            assert "attachment; filename=\"instagram_reel.mp4\"" in res.headers["content-disposition"]
            assert res.content == b"dummy mp4 video content"

    def test_download_video_endpoint_not_found(self, client):
        random_uuid = str(uuid.uuid4())
        res = client.get(f"/api/reel/download-video/{random_uuid}")
        assert res.status_code == 404


# 4. Service Tests (FFmpeg, Media, Cleanup)
class TestServices:
    def test_cleanup_service(self, temp_test_dir):
        service = CleanupService(base_dir=str(temp_test_dir))
        job_id = str(uuid.uuid4())
        job_dir = service.create_job_dir(job_id)
        assert job_dir.exists()

        # Create dummy file inside
        (job_dir / "test.txt").write_text("hello")
        assert (job_dir / "test.txt").exists()

        # Test cleanup job
        assert service.cleanup_job(job_id) is True
        assert not job_dir.exists()

    def test_cleanup_expired_jobs(self, temp_test_dir):
        service = CleanupService(base_dir=str(temp_test_dir))
        old_dir = temp_test_dir / "old_job"
        old_dir.mkdir()
        
        # Artificially age the directory by modifying mtime
        old_time = 0
        os.utime(str(old_dir), (old_time, old_time))

        deleted = service.cleanup_expired_jobs(max_age_minutes=1)
        assert deleted == 1
        assert not old_dir.exists()

    def test_ffmpeg_no_audio_stream_raises(self, temp_test_dir):
        svc = FFmpegService()
        dummy_video = temp_test_dir / "silent.mp4"
        dummy_video.write_bytes(b"0" * 100)

        with patch.object(svc, "check_audio_stream_exists", return_value=False):
            with pytest.raises(NoAudioStreamError) as exc:
                svc.extract_audio(dummy_video, temp_test_dir / "output.mp3")
            assert "does not contain an audio stream" in str(exc.value)

    def test_ffmpeg_timeout_raises(self, temp_test_dir):
        svc = FFmpegService()
        dummy_video = temp_test_dir / "video.mp4"
        dummy_video.write_bytes(b"0" * 100)

        with patch.object(svc, "check_audio_stream_exists", return_value=True):
            import subprocess
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=120)):
                with pytest.raises(ConversionTimeoutError) as exc:
                    svc.extract_audio(dummy_video, temp_test_dir / "output.mp3")
                assert "Processing timed out" in str(exc.value)

    def test_detect_and_crop_skips_landscape_video(self, temp_test_dir):
        svc = FFmpegService()
        dummy_video = temp_test_dir / "landscape.mp4"
        dummy_video.write_bytes(b"dummy")
        out_video = temp_test_dir / "out.mp4"

        with patch.object(svc, "_probe_duration", return_value=60.0):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(
                    returncode=0,
                    stderr="crop=1920:800:0:48 Stream #0:0: Video: h264 1920x1080"
                )
                res = svc.detect_and_crop_black_bars(dummy_video, out_video)
                # Should skip because orig_h (1080) <= orig_w (1920)
                assert res is None

    def test_detect_and_crop_skips_long_video(self, temp_test_dir):
        svc = FFmpegService()
        dummy_video = temp_test_dir / "long.mp4"
        dummy_video.write_bytes(b"dummy")
        out_video = temp_test_dir / "out.mp4"

        # Duration > 180 seconds should immediately return None
        with patch.object(svc, "_probe_duration", return_value=300.0):
            res = svc.detect_and_crop_black_bars(dummy_video, out_video)
            assert res is None


# 5. Multi-Platform Support Tests (YouTube, Facebook, Instagram)
class TestMultiPlatformSupport:
    def test_valid_youtube_urls(self):
        from app.utils.validators import validate_and_normalize_url
        valid_urls = [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
        ]
        for u in valid_urls:
            norm, media_id, platform = validate_and_normalize_url(u, selected_platform="youtube")
            assert norm == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            assert media_id == "dQw4w9WgXcQ"
            assert platform == "youtube"

    def test_valid_facebook_urls(self):
        from app.utils.validators import validate_and_normalize_url
        valid_urls = [
            "https://www.facebook.com/reel/123456789/",
            "https://facebook.com/reel/123456789",
            "https://www.facebook.com/watch/?v=987654321",
            "https://fb.watch/abcdef123/",
            "https://www.facebook.com/share/r/abc123xyz/",
        ]
        for u in valid_urls:
            norm, media_id, platform = validate_and_normalize_url(u, selected_platform="facebook")
            assert platform == "facebook"
            assert "facebook.com" in norm or "fb.watch" in norm

    def test_platform_mismatch_raises(self):
        from app.utils.validators import validate_and_normalize_url, ValidationError
        # User selected Instagram but provided YouTube link
        with pytest.raises(ValidationError) as exc:
            validate_and_normalize_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ", selected_platform="instagram")
        assert "The entered link is from Youtube" in str(exc.value.message)
        assert "you selected Instagram" in str(exc.value.message)

        # User selected YouTube but provided Facebook link
        with pytest.raises(ValidationError) as exc2:
            validate_and_normalize_url("https://www.facebook.com/reel/123456789/", selected_platform="youtube")
        assert "The entered link is from Facebook" in str(exc2.value.message)

    def test_convert_endpoint_youtube_request(self, client):
        with patch("app.routes.reel.process_conversion_task") as mock_task:
            res = client.post(
                "/api/reel/convert",
                json={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "platform": "youtube",
                    "bitrate": "320k"
                }
            )
            assert res.status_code == 200
            data = res.json()
            assert "job_id" in data
            assert data["status"] == "processing"

    def test_convert_endpoint_facebook_request(self, client):
        with patch("app.routes.reel.process_conversion_task") as mock_task:
            res = client.post(
                "/api/reel/convert",
                json={
                    "url": "https://www.facebook.com/reel/123456789/",
                    "platform": "facebook",
                    "bitrate": "256k"
                }
            )
            assert res.status_code == 200
            data = res.json()
            assert "job_id" in data
            assert data["status"] == "processing"

    def test_valid_instagram_post_urls_preserves_type(self):
        from app.utils.validators import validate_and_normalize_url
        norm, code, plat = validate_and_normalize_url("https://www.instagram.com/p/DecVCjfjYSX/", "instagram")
        assert plat == "instagram"
        assert norm == "https://www.instagram.com/p/DecVCjfjYSX/"
        assert code == "DecVCjfjYSX"

        norm_reel, code_reel, plat_reel = validate_and_normalize_url("https://www.instagram.com/reel/Daf2gF3vCzS/", "instagram")
        assert norm_reel == "https://www.instagram.com/reel/Daf2gF3vCzS/"

        norm_tv, code_tv, plat_tv = validate_and_normalize_url("https://www.instagram.com/tv/Daf2gF3vCzS/", "instagram")
        assert norm_tv == "https://www.instagram.com/tv/Daf2gF3vCzS/"

    def test_photo_only_post_error_handling(self, temp_test_dir):
        from app.services.media_service import media_service, MediaRetrievalError
        import yt_dlp
        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_ydl = MagicMock()
            mock_ydl.extract_info.side_effect = yt_dlp.utils.DownloadError("ERROR: [Instagram] DecU3UcNbqz: No video formats found!")
            mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

            with pytest.raises(MediaRetrievalError) as exc_info:
                media_service._download_media_sync(
                    "https://www.instagram.com/p/DecVCjfjYSX/",
                    temp_test_dir,
                    platform="instagram"
                )
            assert "photos/images without a video or audio stream" in exc_info.value.message


# 6. Instagram Post & Carousel (Multi-Item) Support Tests
class TestInstagramPostAndCarousel:
    def test_pick_best_thumbnail_prefers_unscaled_uncropped(self):
        from app.services.media_service import _pick_best_thumbnail
        thumbs = [
            {"url": "https://scontent.example/a.jpg?stp=c0.365.941.941a_dst-jpg_e35_s150x150_tt6"},
            {"url": "https://scontent.example/a.jpg?stp=dst-jpg_e35_p720x720_tt6"},
            {"url": "https://scontent.example/a.jpg?stp=dst-jpg_e35_tt6"},
            {"url": "https://scontent.example/a.jpg?stp=dst-jpg_e35_p480x480_tt6"},
        ]
        best = _pick_best_thumbnail(thumbs)
        assert best is not None
        assert best["url"] == "https://scontent.example/a.jpg?stp=dst-jpg_e35_tt6"

    def test_pick_best_thumbnail_prefers_largest_dimensions(self):
        from app.services.media_service import _pick_best_thumbnail
        thumbs = [
            {"url": "https://scontent.example/small.jpg", "width": 320, "height": 320},
            {"url": "https://scontent.example/large.jpg", "width": 1080, "height": 1350},
            {"url": "https://scontent.example/med.jpg", "width": 640, "height": 800},
        ]
        best = _pick_best_thumbnail(thumbs)
        assert best["url"] == "https://scontent.example/large.jpg"

    def test_inspect_instagram_post_classifies_carousel(self):
        from app.services.media_service import media_service
        mock_info = {
            "_type": "playlist",
            "id": "DhTenv5CYhD",
            "title": "Post by creator",
            "entries": [
                {"id": "item1", "formats": [], "thumbnails": [{"url": "https://cdn.example/1.jpg?stp=dst-jpg_e35_tt6"}]},
                {"id": "item2", "formats": [{"url": "https://cdn.example/2.mp4", "ext": "mp4"}], "thumbnails": []},
            ],
        }
        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_ydl = MagicMock()
            mock_ydl.extract_info.return_value = mock_info
            mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

            res = media_service._inspect_instagram_post_sync("https://www.instagram.com/p/DhTenv5CYhD/")
            assert res["kind"] == "carousel"
            assert len(res["entries"]) == 2

    def test_inspect_instagram_post_classifies_single_image(self):
        from app.services.media_service import media_service
        mock_info = {
            "id": "ABC123",
            "title": "Post by creator",
            "formats": [],
            "thumbnails": [{"url": "https://cdn.example/only.jpg?stp=dst-jpg_e35_tt6"}],
        }
        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_ydl = MagicMock()
            mock_ydl.extract_info.return_value = mock_info
            mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

            res = media_service._inspect_instagram_post_sync("https://www.instagram.com/p/ABC123/")
            assert res["kind"] == "single_image"
            assert len(res["entries"]) == 1

    def test_download_instagram_post_items_creates_zip(self, temp_test_dir):
        import zipfile
        from app.services.media_service import media_service

        job_id = str(uuid.uuid4())
        info = {
            "id": "DhTenv5CYhD",
            "title": "Post by tester",
            "channel": "tester",
            "description": "Nice photos",
        }
        entries = [
            {"id": "img1", "formats": [], "thumbnails": [{"url": "https://cdn.example/1.jpg?stp=dst-jpg_e35_tt6"}]},
            {"id": "img2", "formats": [], "thumbnails": [{"url": "https://cdn.example/2.jpg?stp=dst-jpg_e35_tt6"}]},
        ]

        def fake_download_img(client, image_url, headers, dest_stem, max_bytes):
            p = dest_stem.with_suffix(".jpg")
            data = b"\xff\xd8\xff\xe0dummyjpegdata"
            p.write_bytes(data)
            return p, "image/jpeg", len(data)

        with patch.object(media_service, "_download_image_sync", side_effect=fake_download_img):
            items, meta, zip_path = media_service._download_instagram_post_items_sync(
                info=info,
                entries=entries,
                output_dir=temp_test_dir,
                job_id=job_id
            )

        assert len(items) == 2
        assert meta["item_count"] == 2
        assert meta["image_count"] == 2
        assert meta["video_count"] == 0
        assert meta["zip_filename"] == "instagram_tester_post.zip"
        assert zip_path is not None and zip_path.exists()

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            assert "instagram_tester_01.jpg" in names
            assert "instagram_tester_02.jpg" in names

    def test_download_item_and_zip_endpoints(self, client, temp_test_dir):
        import zipfile
        test_job_id = str(uuid.uuid4())
        items_dir = temp_test_dir / "items"
        items_dir.mkdir(parents=True)
        img_file = items_dir / "item_01.jpg"
        img_file.write_bytes(b"fake-jpg-bytes")
        zip_file = temp_test_dir / "post_media.zip"
        with zipfile.ZipFile(zip_file, "w") as zf:
            zf.writestr("instagram_tester_01.jpg", b"fake-jpg-bytes")

        jobs_db[test_job_id] = {
            "job_id": test_job_id,
            "platform": "instagram",
            "media_kind": "carousel",
            "status": "completed",
            "progress": 100,
            "current_step": "Done",
            "zip_download_url": f"/api/reel/download-zip/{test_job_id}",
            "post_metadata": {
                "title": "Post by tester",
                "platform": "instagram",
                "item_count": 1,
                "image_count": 1,
                "video_count": 0,
                "zip_filename": "instagram_tester_post.zip",
                "total_size": "14 B",
                "total_size_bytes": 14,
            },
            "media_items": [
                {
                    "index": 1,
                    "media_type": "image",
                    "filename": "instagram_tester_01.jpg",
                    "download_url": f"/api/reel/download-item/{test_job_id}/1",
                    "content_type": "image/jpeg",
                    "file_size": "14 B",
                    "file_size_bytes": 14,
                }
            ],
            "error": None,
        }

        status_res = client.get(f"/api/reel/status/{test_job_id}")
        assert status_res.status_code == 200
        status_data = status_res.json()
        assert status_data["media_kind"] == "carousel"
        assert len(status_data["media_items"]) == 1
        assert status_data["zip_download_url"] == f"/api/reel/download-zip/{test_job_id}"

        with patch("app.routes.reel.cleanup_service.get_job_dir", return_value=temp_test_dir):
            dl_res = client.get(f"/api/reel/download-item/{test_job_id}/1")
            assert dl_res.status_code == 200
            assert dl_res.headers["content-type"] == "image/jpeg"
            assert 'filename="instagram_tester_01.jpg"' in dl_res.headers["content-disposition"]
            assert dl_res.content == b"fake-jpg-bytes"

            inline_res = client.get(f"/api/reel/download-item/{test_job_id}/1?inline=true")
            assert inline_res.status_code == 200
            assert inline_res.headers["content-disposition"] == "inline"

            zip_res = client.get(f"/api/reel/download-zip/{test_job_id}")
            assert zip_res.status_code == 200
            assert zip_res.headers["content-type"] == "application/zip"
            assert 'filename="instagram_tester_post.zip"' in zip_res.headers["content-disposition"]

            bad_idx = client.get(f"/api/reel/download-item/{test_job_id}/0")
            assert bad_idx.status_code == 400
            missing_item = client.get(f"/api/reel/download-item/{test_job_id}/9")
            assert missing_item.status_code == 404


# 7. YouTube Localhost-Only Availability Tests
class TestYouTubeAvailabilityGating:
    def test_settings_auto_disables_youtube_on_render(self, monkeypatch):
        from app.config import Settings
        monkeypatch.delenv("YOUTUBE_ENABLED", raising=False)
        monkeypatch.setenv("RENDER", "true")
        s = Settings(_env_file=None)
        assert s.is_youtube_enabled is False

    def test_settings_enables_youtube_locally(self, monkeypatch):
        from app.config import Settings
        for key in ("YOUTUBE_ENABLED", "RENDER", "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "FLY_APP_NAME", "DYNO"):
            monkeypatch.delenv(key, raising=False)
        s = Settings(_env_file=None)
        assert s.is_youtube_enabled is True

    def test_settings_explicit_override_and_empty_string(self, monkeypatch):
        from app.config import Settings
        monkeypatch.setenv("RENDER", "true")
        monkeypatch.setenv("YOUTUBE_ENABLED", "true")
        assert Settings(_env_file=None).is_youtube_enabled is True

        monkeypatch.delenv("RENDER", raising=False)
        monkeypatch.setenv("YOUTUBE_ENABLED", "false")
        assert Settings(_env_file=None).is_youtube_enabled is False

        monkeypatch.setenv("YOUTUBE_ENABLED", "")
        assert Settings(_env_file=None).is_youtube_enabled is True

    def test_health_endpoint_reports_youtube_enabled(self, client, monkeypatch):
        from app.config import settings
        monkeypatch.setattr(settings, "YOUTUBE_ENABLED", False)
        res = client.get("/api/health")
        assert res.status_code == 200
        assert res.json()["youtube_enabled"] is False

        monkeypatch.setattr(settings, "YOUTUBE_ENABLED", True)
        res = client.get("/api/health")
        assert res.status_code == 200
        assert res.json()["youtube_enabled"] is True

    def test_convert_blocks_youtube_when_disabled(self, client, monkeypatch):
        from app.config import settings
        monkeypatch.setattr(settings, "YOUTUBE_ENABLED", False)

        for plat in ("youtube", "auto"):
            res = client.post(
                "/api/reel/convert",
                json={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "platform": plat,
                    "bitrate": "192k",
                },
            )
            assert res.status_code == 403
            data = res.json()
            assert data["success"] is False
            assert "disabled on the live server" in data["error"]

        with patch("app.routes.reel.process_conversion_task"):
            ig_res = client.post(
                "/api/reel/convert",
                json={
                    "url": "https://www.instagram.com/reel/Daf2gF3vCzS/",
                    "platform": "instagram",
                    "bitrate": "192k",
                },
            )
            assert ig_res.status_code == 200

