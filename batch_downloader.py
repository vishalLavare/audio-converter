#!/usr/bin/env python3
"""
Batch Audio Converter CLI
Reads Instagram (or YouTube/Facebook) URLs from a CSV file,
converts each reel/video to MP3 audio one by one,
and packages them into a local directory and a single ZIP file.

Zero external dependencies required (uses built-in Python standard library: urllib, json, zipfile).
"""

import os
import sys
import csv
import time
import json
import zipfile
import urllib.request
import urllib.error
from pathlib import Path

# Ensure UTF-8 output on Windows console (cp1252 fix)
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

LOCAL_API = "http://127.0.0.1:8000/api"
CLOUD_API = "https://audio-converter-7v1g.onrender.com/api"
DEFAULT_BITRATE = "192k"


def detect_api_endpoint(custom_arg: str = None) -> str:
    """Detects whether to use local server (http://127.0.0.1:8000/api) or cloud backend."""
    if custom_arg and custom_arg.strip():
        chosen = custom_arg.strip().rstrip("/")
        return chosen if chosen.endswith("/api") else f"{chosen}/api"
    
    env_override = os.getenv("CONVERTER_API_URL")
    if env_override:
        return env_override.rstrip("/")
        
    # Check if local server is online
    try:
        req = urllib.request.Request("http://127.0.0.1:8000/api/health", headers={"User-Agent": "CLI/1.0"})
        with urllib.request.urlopen(req, timeout=1.5) as res:
            if res.status == 200:
                return LOCAL_API
    except Exception:
        pass

    return LOCAL_API  # Default to local server as requested


def http_post_json(url: str, data: dict, timeout: int = 30) -> dict:
    """Sends HTTP POST request with JSON body using standard library urllib."""
    encoded_data = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded_data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "BatchAudioConverterCLI/1.0"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body = response.read().decode("utf-8")
        return json.loads(body)


def http_get_json(url: str, timeout: int = 15) -> dict:
    """Sends HTTP GET request returning JSON using standard library urllib."""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "BatchAudioConverterCLI/1.0"
        },
        method="GET"
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body = response.read().decode("utf-8")
        return json.loads(body)


def download_file_stream(url: str, dest_path: Path, timeout: int = 60):
    """Streams binary file download to disk using standard library urllib."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "BatchAudioConverterCLI/1.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        with open(dest_path, "wb") as f_out:
            while True:
                chunk = response.read(16384)
                if not chunk:
                    break
                f_out.write(chunk)


def read_urls_from_csv(csv_path: str):
    """Parses URLs from a CSV or text file."""
    path = Path(csv_path)
    if not path.exists():
        print(f"[-] Error: File not found: {csv_path}")
        sys.exit(1)

    urls = []
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        reader = csv.reader(f)
        for row in reader:
            if not row:
                continue
            for cell in row:
                cleaned = cell.strip()
                if not cleaned:
                    continue
                # Skip header names
                if cleaned.lower() in ("url", "urls", "link", "links", "reel_url", "video_url"):
                    continue
                if (
                    cleaned.startswith("http://")
                    or cleaned.startswith("https://")
                    or any(d in cleaned for d in ("instagram.com", "youtube.com", "youtu.be", "facebook.com", "fb.watch"))
                ):
                    if not cleaned.startswith("http"):
                        cleaned = f"https://{cleaned}"
                    if cleaned not in urls:
                        urls.append(cleaned)

    return urls


def convert_and_download(url: str, output_dir: Path, api_base: str, bitrate: str = "192k", index: int = 1, total: int = 1):
    """Submits URL to the conversion API and downloads the MP3 when completed."""
    if "instagram.com" in url.lower() and ("/reels/audio/" in url.lower() or "/audio/" in url.lower()):
        print(f"\n[{index}/{total}] Notice: {url}")
        print("  [!] This is an Instagram Audio Track page (/reels/audio/...), which is a sound collection.")
        print("  [!] Instagram requires an individual Reel link to extract the audio stream.")
        print("  [!] Please use the link of any Reel using this sound (e.g. https://www.instagram.com/reel/SHORTCODE/).")
        return None

    convert_endpoint = f"{api_base}/reel/convert"
    payload = {
        "url": url,
        "bitrate": bitrate,
        "platform": "auto"
    }

    print(f"\n[{index}/{total}] Submitting: {url}")
    try:
        data = http_post_json(convert_endpoint, payload, timeout=30)
        job_id = data.get("job_id")
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="ignore")
        try:
            err_msg = json.loads(err_body).get("error", err_body)
        except Exception:
            err_msg = err_body
        print(f"  [-] Failed to submit job ({he.code}): {err_msg}")
        return None
    except Exception as e:
        print(f"  [-] Connection error: {e}")
        return None

    print(f"  [*] Job ID: {job_id}. Processing conversion...")

    # Poll status
    status_endpoint = f"{api_base}/reel/status/{job_id}"
    start_time = time.time()
    
    while True:
        try:
            s_data = http_get_json(status_endpoint, timeout=15)
            curr_status = s_data.get("status")
            progress = s_data.get("progress", 0)
            step = s_data.get("current_step", "")

            # Print status line
            sys.stdout.write(f"\r  --> [{progress}%] {step:<60}")
            sys.stdout.flush()

            if curr_status == "completed":
                print(f"\n  [+] Conversion completed successfully!")
                dl_path = s_data.get("download_url")
                meta = s_data.get("metadata") or {}
                
                raw_filename = meta.get("filename") or f"audio_{index}.mp3"
                clean_filename = "".join(c for c in raw_filename if c.isalnum() or c in (" ", "-", "_", ".")).strip()
                if not clean_filename.endswith(".mp3"):
                    clean_filename += ".mp3"

                file_dest = output_dir / clean_filename
                # Handle filename collisions
                counter = 1
                while file_dest.exists():
                    file_dest = output_dir / f"{clean_filename.replace('.mp3', '')}_{counter}.mp3"
                    counter += 1

                file_url = f"{api_base.replace('/api', '')}{dl_path}" if dl_path.startswith("/") else dl_path
                
                print(f"  [*] Downloading MP3 to: {file_dest.name}")
                download_file_stream(file_url, file_dest, timeout=90)

                print(f"  [OK] Saved: {file_dest.name} ({meta.get('file_size', 'N/A')})")
                return file_dest

            elif curr_status == "failed":
                err = s_data.get("error", "Unknown error")
                print(f"\n  [-] Conversion failed: {err}")
                return None

            if time.time() - start_time > 300:
                print(f"\n  [-] Conversion timed out (over 5 minutes).")
                return None

            time.sleep(1.5)

        except urllib.error.HTTPError as he:
            if he.code == 404:
                print(f"\n  [-] Job expired or not found.")
                return None
            time.sleep(2)
        except Exception as e:
            time.sleep(2)


def main():
    if len(sys.argv) < 2:
        print("Usage: python batch_downloader.py <path_to_urls.csv> [api_base_url]")
        print("Example: python batch_downloader.py sample_urls.csv")
        sys.exit(1)

    csv_path = sys.argv[1]
    custom_endpoint = sys.argv[2] if len(sys.argv) > 2 else None
    api_base = detect_api_endpoint(custom_endpoint)

    print("=" * 65)
    print("Instagram Audio Batch Downloader (CSV to MP3 + ZIP)")
    print(f"API Target: {api_base}")
    print("=" * 65)

    urls = read_urls_from_csv(csv_path)
    print(f"[+] Loaded {len(urls)} unique URLs from: {csv_path}")

    if not urls:
        print("[-] No valid URLs found in file.")
        sys.exit(1)

    output_dir = Path("downloaded_audios")
    output_dir.mkdir(parents=True, exist_ok=True)

    downloaded_files = []
    failed_count = 0
    total = len(urls)

    for i, url in enumerate(urls, start=1):
        file_path = convert_and_download(url, output_dir, api_base, bitrate=DEFAULT_BITRATE, index=i, total=total)
        if file_path:
            downloaded_files.append(file_path)
        else:
            failed_count += 1
        time.sleep(1)

    print("\n" + "=" * 65)
    print(f"Batch Finished! Converted: {len(downloaded_files)} / {total} | Failed: {failed_count}")
    print("=" * 65)

    # Create ZIP archive
    if downloaded_files:
        zip_path = output_dir / "all_converted_audios.zip"
        print(f"[*] Packaging {len(downloaded_files)} MP3 files into ZIP archive: {zip_path.name}...")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zip_f:
            for f in downloaded_files:
                zip_f.write(f, arcname=f.name)
        print(f"[OK] Created ZIP archive: {zip_path.resolve()}")
        print(f"[OK] All MP3s saved in: {output_dir.resolve()}")


if __name__ == "__main__":
    main()
