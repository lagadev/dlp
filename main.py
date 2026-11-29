import os
import re
import glob
import hmac
import shutil
import tempfile
import threading
from urllib.parse import urlparse, quote

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

app = FastAPI(title="SaveOff Video Downloader API", version="2.0.0")

# ---------------------------------------------------------------- config ----
API_KEY = os.getenv("API_KEY", "")                      # secret shared with the bot
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
MAX_MB = int(os.getenv("MAX_MB", "50"))                 # prefer files under this size
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "2"))      # simultaneous downloads (free tier = low RAM)
YT_PROXY = os.getenv("YT_PROXY", "")                    # e.g. http://user:pass@host:port (residential proxy)

# Optional: paste a Netscape cookies.txt into the YTDLP_COOKIES env var
# (helps with YouTube / Instagram / Facebook blocks on datacenter IPs).
def build_cookie_file(raw: str):
    """Accepts either a Netscape cookies.txt or a raw 'Cookie: a=1; b=2' header string."""
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    path = os.path.join(tempfile.gettempdir(), "cookies.txt")
    if "\t" in raw or raw.startswith("# Netscape"):
        content = raw + "\n"
    else:
        lines = ["# Netscape HTTP Cookie File"]
        for part in raw.split(";"):
            if "=" not in part:
                continue
            name, value = part.strip().split("=", 1)
            lines.append("\t".join([".youtube.com", "TRUE", "/", "TRUE", "2147483647", name, value]))
        content = "\n".join(lines) + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


COOKIE_FILE = build_cookie_file(os.getenv("YTDLP_COOKIES")) if os.getenv("YTDLP_COOKIES") else None

ALLOWED_DOMAINS = [
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "instagram.com",
    "facebook.com", "fb.watch", "fb.com",
    "tiktok.com",
    "twitter.com", "x.com",
    "pinterest.com", "pin.it",
    "snapchat.com",
    "likee.video", "likee.com",
]

IMAGE_EXTS = ("jpg", "jpeg", "png", "webp")
slots = threading.BoundedSemaphore(MAX_PARALLEL)


# --------------------------------------------------------------- helpers ----
def check_key(key: str):
    if API_KEY and not hmac.compare_digest(key or "", API_KEY):
        raise HTTPException(status_code=401, detail="Invalid API key")


def validate_url(url: str):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        ok = parsed.scheme in ("http", "https") and any(
            host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS
        )
        if not ok:
            raise ValueError()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid or unsupported video URL")


def clean_name(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", name or "video")[:100]


def base_opts(url=""):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 2,
        "socket_timeout": 30,
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    # Optional residential/mobile proxy, used only for YouTube (saves proxy bandwidth)
    host = (urlparse(url).hostname or "").lower()
    if YT_PROXY and (host.endswith("youtube.com") or host.endswith("youtu.be")):
        opts["proxy"] = YT_PROXY
    return opts


def pick_entry(info):
    """Carousel / playlist -> first entry."""
    if info and info.get("entries"):
        for e in info["entries"]:
            if e:
                return e
    return info


# ---------------------------------------------------------------- routes ----
@app.get("/")
def home():
    return {
        "status": "online",
        "name": "SaveOff Downloader API",
        "platforms": ["YouTube", "Instagram", "Facebook", "TikTok",
                      "X/Twitter", "Pinterest", "Snapchat", "Likee"],
        "endpoints": ["/api?url=&key=", "/download?url=&key=", "/info?url=&key=", "/health"],
    }


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/api")
def api(request: Request, url: str = Query(...), key: str = Query("")):
    """
    Used by the Telegram bot. Fast: only reads metadata, no download here.
    Returns {"success": true, "url": "<link Telegram can fetch>", "type": "video|photo", ...}
    """
    check_key(key)
    validate_url(url)

    try:
        with yt_dlp.YoutubeDL({**base_opts(url), "skip_download": True}) as ydl:
            info = pick_entry(ydl.extract_info(url, download=False))
    except Exception as e:
        # 200 + success:false so the bot can read and log the real reason
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))[:400]
        return {"success": False, "error": msg}

    ext = (info.get("ext") or "").lower()

    # Photos: hand back the direct image link
    if ext in IMAGE_EXTS and info.get("url"):
        return {"success": True, "type": "photo", "url": info["url"], "title": info.get("title")}

    # Videos: Telegram fetches our own /download endpoint (works for IP-locked CDNs too)
    base = PUBLIC_URL or str(request.base_url).rstrip("/")
    link = f"{base}/download?url={quote(url, safe='')}"
    if API_KEY:
        link += f"&key={quote(API_KEY, safe='')}"

    return {
        "success": True,
        "type": "video",
        "url": link,
        "title": info.get("title"),
        "duration": info.get("duration"),
        "platform": info.get("extractor_key"),
    }


@app.get("/info")
def video_info(url: str = Query(...), key: str = Query("")):
    check_key(key)
    validate_url(url)

    try:
        with yt_dlp.YoutubeDL({**base_opts(url), "skip_download": True}) as ydl:
            data = pick_entry(ydl.extract_info(url, download=False))

        formats = [
            {
                "format_id": f.get("format_id"),
                "ext": f.get("ext"),
                "quality": f.get("format_note"),
                "resolution": f.get("resolution"),
                "filesize": f.get("filesize"),
            }
            for f in data.get("formats", [])
            if f.get("vcodec") not in (None, "none")
        ]
        return {
            "success": True,
            "title": data.get("title"),
            "thumbnail": data.get("thumbnail"),
            "duration": data.get("duration"),
            "uploader": data.get("uploader"),
            "platform": data.get("extractor_key"),
            "formats": formats,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)[:300])


@app.get("/download")
def download_video(url: str = Query(...), key: str = Query("")):
    check_key(key)
    validate_url(url)

    if not slots.acquire(timeout=60):
        raise HTTPException(status_code=503, detail="Server busy, try again")

    temp_dir = tempfile.mkdtemp(prefix="ytdlp_")

    options = {
        **base_opts(url),
        # single-file formats only (no ffmpeg needed on Render's default image)
        "format": f"best[ext=mp4][filesize<{MAX_MB}M]/best[ext=mp4]/best[filesize<{MAX_MB}M]/best",
        "outtmpl": os.path.join(temp_dir, "video.%(ext)s"),
    }

    def cleanup():
        shutil.rmtree(temp_dir, ignore_errors=True)
        try:
            slots.release()
        except ValueError:
            pass

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = pick_entry(ydl.extract_info(url, download=True))

        files = [
            f for f in glob.glob(os.path.join(temp_dir, "video.*"))
            if not f.endswith((".part", ".ytdl"))
        ]
        if not files:
            raise Exception("Video file not generated")

        file_path = files[0]
        ext = os.path.splitext(file_path)[1] or ".mp4"
        filename = clean_name(info.get("title", "video")) + ext

        return FileResponse(
            file_path,
            filename=filename,
            media_type="video/mp4",
            background=BackgroundTask(cleanup),
        )

    except Exception as e:
        cleanup()
        raise HTTPException(status_code=400, detail=str(e)[:300])
