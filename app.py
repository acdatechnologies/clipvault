import asyncio
import ipaddress
import mimetypes
import os
import re
import shutil
import socket
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
import yt_dlp
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
STATIC_DIR = BASE_DIR / "static"
_RAW_COOKIES_FILE = next(
    (p for p in (BASE_DIR / "cookies.txt", Path("/etc/secrets/cookies.txt")) if p.exists()),
    None,
)
# Render Secret Files (/etc/secrets/...) are read-only, while yt-dlp writes back to cookiefile.
# Copy to a writable temp path so yt-dlp never hits Errno 30 (Read-only file system).
COOKIES_FILE: Optional[Path] = None
if _RAW_COOKIES_FILE is not None:
    writable_cookies = Path(tempfile.gettempdir()) / "clipvault_cookies.txt"
    try:
        shutil.copyfile(_RAW_COOKIES_FILE, writable_cookies)
        COOKIES_FILE = writable_cookies
    except Exception:
        COOKIES_FILE = _RAW_COOKIES_FILE
FFMPEG_AVAILABLE = shutil.which("ffmpeg") is not None

RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = os.getenv("RAPIDAPI_HOST", "").strip()
RAPIDAPI_URL = os.getenv("RAPIDAPI_URL", "").strip()
RAPIDAPI_PARAM = os.getenv("RAPIDAPI_PARAM", "url").strip() or "url"

YT_RAPIDAPI_KEY = os.getenv("YT_RAPIDAPI_KEY", "").strip() or RAPIDAPI_KEY
YT_RAPIDAPI_HOST = os.getenv("YT_RAPIDAPI_HOST", "").strip()
YT_RAPIDAPI_URL = os.getenv("YT_RAPIDAPI_URL", "").strip()
YT_RAPIDAPI_PARAM = os.getenv("YT_RAPIDAPI_PARAM", "url").strip() or "url"
PROXY_URL = os.getenv("PROXY_URL", "").strip()

# Concurrency controls & short-lived metadata cache for multi-user traffic
INFO_SEMAPHORE = asyncio.Semaphore(16)
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(8)
_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_INFO_CACHE_TTL = 300.0  # 5 minutes
_INFO_CACHE_MAX = 200


NODE_AVAILABLE = shutil.which("node") is not None


def base_ydl_opts(noplaylist: bool = True, socket_timeout: int = 20, platform: Optional[str] = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": noplaylist,
        "socket_timeout": socket_timeout,
    }
    if platform == "youtube":
        # Avoid spawning Node.js EJS runtime on 512 MB containers (causes OOM) and use lightweight mobile clients
        opts["js_runtimes"] = {}
        opts["extractor_args"] = {"youtube": {"player_client": ["android_sdkless", "android_vr"]}}
    else:
        if NODE_AVAILABLE:
            opts["js_runtimes"] = {"node": {}}
        opts["remote_components"] = ["ejs:github"]
    if COOKIES_FILE is not None and COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    return opts

app = FastAPI(title="ClipVault All-in-One Media Downloader", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class InfoRequest(BaseModel):
    url: str


def sanitize_filename(name: str, fallback: str = "media") -> str:
    # Keep ASCII-safe characters so mobile browsers (Android/iOS) always accept Content-Disposition
    ascii_name = (name or "").encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", ascii_name.strip())
    cleaned = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    return (cleaned[:100] or fallback)


def validate_public_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please enter a media URL.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Only valid http:// or https:// URLs are supported.")

    hostname = (parsed.hostname or "").lower()
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise HTTPException(status_code=400, detail="Local or private network URLs are not allowed.")

    nat64_net = ipaddress.IPv6Network("64:ff9b::/96")
    try:
        infos = socket.getaddrinfo(hostname, None)
        for info in infos:
            ip_str = info[4][0].split("%")[0]
            ip_obj = ipaddress.ip_address(ip_str)
            if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in nat64_net:
                embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
                if (
                    embedded_v4.is_private
                    or embedded_v4.is_loopback
                    or embedded_v4.is_link_local
                    or embedded_v4.is_reserved
                    or embedded_v4.is_multicast
                ):
                    raise HTTPException(status_code=400, detail="Private or internal IP addresses are not allowed.")
                continue
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_reserved
                or ip_obj.is_multicast
            ):
                raise HTTPException(status_code=400, detail="Private or internal IP addresses are not allowed.")
    except HTTPException:
        raise
    except socket.gaierror:
        # Let downstream fetcher surface DNS errors cleanly
        pass

    return url


def detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if any(d in host for d in ("youtube.com", "youtu.be")):
        return "youtube"
    if any(d in host for d in ("instagram.com", "instagr.am")):
        return "instagram"
    if any(d in host for d in ("pinterest.", "pin.it")):
        return "pinterest"
    if "tiktok.com" in host:
        return "tiktok"
    if any(d in host for d in ("twitter.com", "x.com")):
        return "twitter"
    if any(d in host for d in ("facebook.com", "fb.watch")):
        return "facebook"
    if "reddit.com" in host or "redd.it" in host:
        return "reddit"
    if "vimeo.com" in host:
        return "vimeo"
    if "soundcloud.com" in host:
        return "soundcloud"
    return "generic"


def format_duration(seconds: Optional[Any]) -> Optional[str]:
    if seconds is None:
        return None
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return None
    if total < 0:
        return None
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def format_filesize(size: Optional[Any]) -> Optional[str]:
    if not size:
        return None
    try:
        num = float(size)
    except (TypeError, ValueError):
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024.0:
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024.0
    return f"{num:.1f} TB"


def extract_og_fallback(url: str, platform: str) -> dict[str, Any]:
    """Fallback extractor for image-only pins/posts (e.g., Pinterest image pins, Instagram photos)."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        with httpx.Client(follow_redirects=True, timeout=15.0, headers=headers) as client:
            resp = client.get(url)
            resp.raise_for_status()
            final_url = str(resp.url)
            soup = BeautifulSoup(resp.text, "html.parser")
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Could not extract media from this link. It may be private, login-protected, or unsupported ({exc}).",
        )

    def meta_content(prop: str) -> Optional[str]:
        tag = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
        if tag and tag.get("content"):
            return str(tag["content"]).strip()
        return None

    title = meta_content("og:title") or (soup.title.string.strip() if soup.title and soup.title.string else "Media")
    image_url = meta_content("og:image") or meta_content("twitter:image")
    video_url = meta_content("og:video") or meta_content("og:video:secure_url")

    # Upgrade Pinterest thumbnail URLs to originals when possible
    if image_url and "pinimg.com/" in image_url:
        image_url = re.sub(r"https?://i\.pinimg\.com/\d+x/", "https://i.pinimg.com/originals/", image_url)

    images = []
    if image_url:
        ext = Path(urlparse(image_url).path).suffix.lstrip(".").lower() or "jpg"
        if ext not in ("jpg", "jpeg", "png", "webp", "gif"):
            ext = "jpg"
        images.append(
            {
                "label": "Original Image" if platform == "pinterest" else "High-Res Image",
                "ext": ext,
                "url": image_url,
            }
        )

    if not images and not video_url:
        raise HTTPException(
            status_code=422,
            detail="No downloadable video, audio, or image was found at this URL. Private or login-walled posts cannot be accessed.",
        )

    return {
        "title": title,
        "uploader": platform.capitalize(),
        "duration": None,
        "thumbnail": image_url,
        "platform": platform,
        "webpage_url": final_url,
        "ffmpeg_available": FFMPEG_AVAILABLE,
        "video_formats": [],
        "audio_formats": [],
        "images": images,
    }


def parse_ytdlp_info(info: dict[str, Any], platform: str, fallback_url: str) -> dict[str, Any]:
    # Handle multi-slide Instagram Stories / playlists
    if info.get("_type") == "playlist" and info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if len(entries) > 1 and platform == "instagram" and "/stories/" in fallback_url.lower():
            story_videos: list[dict[str, Any]] = []
            story_images: list[dict[str, Any]] = []
            first = entries[0]
            uploader = info.get("uploader") or first.get("uploader") or "Instagram"
            title = info.get("title") or f"{uploader} — Instagram Stories ({len(entries)} items)"
            thumbnail = info.get("thumbnail") or first.get("thumbnail")

            for idx, entry in enumerate(entries[:20], start=1):
                entry_url = entry.get("webpage_url") or entry.get("url") or fallback_url
                entry_thumb = entry.get("thumbnail")
                fmts = entry.get("formats") or []
                has_story_audio = any(f.get("acodec") not in (None, "none") for f in fmts)
                best_vid = next(
                    (
                        f for f in sorted(fmts, key=lambda x: x.get("height") or 0, reverse=True)
                        if f.get("vcodec") not in (None, "none") and f.get("format_id")
                    ),
                    None,
                )
                if best_vid:
                    h = best_vid.get("height")
                    vid_has_audio = best_vid.get("acodec") not in (None, "none")
                    if not vid_has_audio and FFMPEG_AVAILABLE and has_story_audio:
                        story_fmt_id = f"{best_vid['format_id']}+bestaudio[ext=m4a]/{best_vid['format_id']}+bestaudio/best"
                        story_has_audio = True
                        story_ext = "mp4"
                    else:
                        story_fmt_id = best_vid["format_id"]
                        story_has_audio = vid_has_audio
                        story_ext = (best_vid.get("ext") or "mp4").lower()
                    story_videos.append(
                        {
                            "format_id": story_fmt_id,
                            "ext": story_ext,
                            "quality": f"Story {idx} ({h}p)" if h else f"Story {idx}",
                            "height": h or 0,
                            "resolution": f"{best_vid.get('width')}x{h}" if best_vid.get("width") and h else f"Story {idx}",
                            "filesize": format_filesize(best_vid.get("filesize") or best_vid.get("filesize_approx")),
                            "has_audio": story_has_audio,
                            "source_url": entry_url,
                        }
                    )
                if entry_thumb:
                    t_ext = Path(urlparse(entry_thumb).path).suffix.lstrip(".").lower() or "jpg"
                    if t_ext not in ("jpg", "jpeg", "png", "webp", "gif"):
                        t_ext = "jpg"
                    story_images.append(
                        {
                            "label": f"Story {idx} Image",
                            "ext": t_ext,
                            "url": entry_thumb,
                        }
                    )

            return {
                "title": title,
                "uploader": uploader,
                "duration": None,
                "thumbnail": thumbnail,
                "platform": platform,
                "webpage_url": fallback_url,
                "ffmpeg_available": FFMPEG_AVAILABLE,
                "video_formats": story_videos,
                "audio_formats": [],
                "images": story_images,
            }

        first_entry = entries[0] if entries else None
        if first_entry:
            info = first_entry

    title = info.get("title") or "Untitled Media"
    uploader = info.get("uploader") or info.get("channel") or info.get("creator") or platform.capitalize()
    duration = format_duration(info.get("duration"))
    thumbnail = info.get("thumbnail")
    webpage_url = info.get("webpage_url") or fallback_url

    raw_formats = info.get("formats") or []
    video_formats: list[dict[str, Any]] = []
    audio_formats: list[dict[str, Any]] = []
    seen_video: set[tuple[Any, str, bool]] = set()
    seen_audio: set[tuple[Any, str]] = set()

    # 1. Progressive video+audio formats (always work without ffmpeg)
    for fmt in raw_formats:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        ext = (fmt.get("ext") or "mp4").lower()
        fmt_id = fmt.get("format_id")
        if not fmt_id or ext == "mhtml":
            continue

        height = fmt.get("height")
        width = fmt.get("width")
        filesize = fmt.get("filesize") or fmt.get("filesize_approx")

        if vcodec and vcodec != "none" and acodec and acodec != "none":
            quality_label = f"{height}p" if height else (fmt.get("format_note") or "SD")
            key = (quality_label, ext, True)
            if key in seen_video:
                continue
            seen_video.add(key)
            video_formats.append(
                {
                    "format_id": fmt_id,
                    "ext": ext,
                    "quality": quality_label,
                    "height": height or 0,
                    "resolution": f"{width}x{height}" if width and height else quality_label,
                    "filesize": format_filesize(filesize),
                    "has_audio": True,
                    "fps": fmt.get("fps"),
                }
            )

    # 2. If ffmpeg is available, offer mobile-compatible MP4 (H.264 + AAC) merged streams
    has_audio_stream = any(f.get("acodec") not in (None, "none") for f in raw_formats)
    if FFMPEG_AVAILABLE:
        video_only_candidates = [
            f for f in raw_formats
            if f.get("format_id")
            and f.get("vcodec") not in (None, "none")
            and f.get("acodec") in (None, "none")
            and (f.get("height") or 0) >= 360
            and (f.get("ext") or "").lower() in ("mp4", "webm")
        ]
        # Fallback if height metadata is missing/low or ext is non-standard (common on Instagram/mobile clips)
        if not video_only_candidates:
            video_only_candidates = [
                f for f in raw_formats
                if f.get("format_id")
                and f.get("vcodec") not in (None, "none")
                and f.get("acodec") in (None, "none")
                and (f.get("ext") or "").lower() != "mhtml"
            ]
        sorted_video_only = sorted(
            video_only_candidates,
            key=lambda f: (
                f.get("height") or 0,
                1 if str(f.get("vcodec") or "").startswith("avc1") else 0,
                1 if (f.get("ext") or "").lower() == "mp4" else 0,
            ),
            reverse=True,
        )
        for fmt in sorted_video_only:
            fmt_id = fmt["format_id"]
            height = fmt.get("height") or 0
            quality_label = f"{height}p" if height else (fmt.get("format_note") or "HD")
            key = (quality_label, "mp4", True)
            if key in seen_video:
                continue
            seen_video.add(key)
            filesize = fmt.get("filesize") or fmt.get("filesize_approx")
            merged_fmt_id = (
                f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio/best"
                if has_audio_stream
                else fmt_id
            )
            video_formats.append(
                {
                    "format_id": merged_fmt_id,
                    "ext": "mp4",
                    "quality": f"{quality_label} HD" if height else quality_label,
                    "height": height,
                    "resolution": f"{fmt.get('width')}x{height}" if fmt.get("width") and height else quality_label,
                    "filesize": format_filesize(filesize),
                    "has_audio": has_audio_stream,
                    "fps": fmt.get("fps"),
                }
            )

    # 3. Fallback: if no progressive formats found (some platforms separate streams or provide single url)
    if not video_formats:
        for fmt in raw_formats:
            vcodec = fmt.get("vcodec")
            ext = (fmt.get("ext") or "mp4").lower()
            fmt_id = fmt.get("format_id")
            if not fmt_id or not vcodec or vcodec == "none" or ext == "mhtml":
                continue
            height = fmt.get("height") or 0
            quality_label = f"{height}p" if height else (fmt.get("format_note") or "Video")
            vid_has_audio = fmt.get("acodec") not in (None, "none")
            if not vid_has_audio and FFMPEG_AVAILABLE and has_audio_stream:
                final_fmt_id = f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio/best"
                final_has_audio = True
                final_ext = "mp4"
            else:
                final_fmt_id = fmt_id
                final_has_audio = vid_has_audio
                final_ext = ext
            key = (quality_label, final_ext, final_has_audio)
            if key in seen_video:
                continue
            seen_video.add(key)
            video_formats.append(
                {
                    "format_id": final_fmt_id,
                    "ext": final_ext,
                    "quality": quality_label,
                    "height": height,
                    "resolution": f"{fmt.get('width')}x{height}" if fmt.get("width") and height else quality_label,
                    "filesize": format_filesize(fmt.get("filesize") or fmt.get("filesize_approx")),
                    "has_audio": final_has_audio,
                    "fps": fmt.get("fps"),
                }
            )

    # 4. Audio-only formats
    for fmt in raw_formats:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        ext = (fmt.get("ext") or "m4a").lower()
        fmt_id = fmt.get("format_id")
        if not fmt_id or (vcodec and vcodec != "none") or not acodec or acodec == "none":
            continue
        abr = int(round(fmt.get("abr") or fmt.get("tbr") or 0))
        key = (abr, ext)
        if key in seen_audio:
            continue
        seen_audio.add(key)
        audio_formats.append(
            {
                "format_id": fmt_id,
                "ext": ext,
                "quality": f"{abr} kbps" if abr else "Audio",
                "abr": abr,
                "filesize": format_filesize(fmt.get("filesize") or fmt.get("filesize_approx")),
            }
        )

    video_formats.sort(key=lambda x: (x["height"], 1 if x["ext"] == "mp4" else 0), reverse=True)
    audio_formats.sort(key=lambda x: (x["abr"], 1 if x["ext"] == "m4a" else 0), reverse=True)

    # Always offer a clean MP3 audio extraction option when ffmpeg is available
    if FFMPEG_AVAILABLE and (video_formats or audio_formats):
        audio_formats.insert(
            0,
            {
                "format_id": "mp3_extract",
                "ext": "mp3",
                "quality": "192 kbps MP3",
                "abr": 192,
                "filesize": None,
                "extract_mp3": True,
            },
        )

    images: list[dict[str, Any]] = []
    if thumbnail:
        thumb_ext = Path(urlparse(thumbnail).path).suffix.lstrip(".").lower() or "jpg"
        if thumb_ext not in ("jpg", "jpeg", "png", "webp", "gif"):
            thumb_ext = "jpg"
        images.append(
            {
                "label": "HD Thumbnail / Cover",
                "ext": thumb_ext,
                "url": thumbnail,
            }
        )

    return {
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "thumbnail": thumbnail,
        "platform": platform,
        "webpage_url": webpage_url,
        "ffmpeg_available": FFMPEG_AVAILABLE,
        "video_formats": video_formats[:10],
        "audio_formats": audio_formats[:6],
        "images": images,
    }


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend not found.")
    return FileResponse(str(index_path))


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "yt_dlp_version": yt_dlp.version.__version__,
        "ffmpeg_available": FFMPEG_AVAILABLE,
        "cookies_configured": bool(COOKIES_FILE and COOKIES_FILE.exists()),
        "rapidapi_configured": bool(RAPIDAPI_KEY and RAPIDAPI_URL),
        "yt_rapidapi_configured": bool(YT_RAPIDAPI_KEY and YT_RAPIDAPI_URL),
        "proxy_configured": bool(PROXY_URL),
    }


def _extract_instagram_rapidapi(url: str) -> Optional[dict[str, Any]]:
    """Fallback to a configured RapidAPI Instagram Downloader when unauthenticated yt-dlp is blocked."""
    if not (RAPIDAPI_KEY and RAPIDAPI_URL):
        return None

    host = RAPIDAPI_HOST or (urlparse(RAPIDAPI_URL).hostname or "")
    headers = {
        "x-rapidapi-key": RAPIDAPI_KEY,
        "x-rapidapi-host": host,
    }
    try:
        with httpx.Client(follow_redirects=True, timeout=20.0, headers=headers) as client:
            resp = client.get(RAPIDAPI_URL, params={RAPIDAPI_PARAM: url})
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        return None

    video_formats: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    title = "Instagram Media"
    thumb: Optional[str] = None

    def walk(node: Any) -> None:
        nonlocal title, thumb
        if isinstance(node, dict):
            if isinstance(node.get("title"), str) and node["title"].strip():
                title = node["title"].strip()
            elif isinstance(node.get("caption"), str) and node["caption"].strip() and title == "Instagram Media":
                title = node["caption"].strip()[:100]

            for t_key in ("thumbnail", "thumb", "cover", "display_url"):
                if isinstance(node.get(t_key), str) and node[t_key].startswith("http") and not thumb:
                    thumb = node[t_key]

            media_type = str(node.get("type") or node.get("media_type") or "").lower()
            for u_key in ("video_url", "download_url", "url", "link", "src"):
                val = node.get(u_key)
                if not (isinstance(val, str) and val.startswith("http")) or val in seen_urls:
                    continue
                lower_val = val.lower()
                if ".mp4" in lower_val or "video" in media_type:
                    seen_urls.add(val)
                    idx = len(video_formats) + 1
                    video_formats.append(
                        {
                            "format_id": f"rapid_v{idx}",
                            "ext": "mp4",
                            "quality": f"HD Video {idx}" if idx > 1 else "HD Video",
                            "height": 1080,
                            "resolution": "HD",
                            "filesize": None,
                            "has_audio": True,
                            "direct_url": val,
                        }
                    )
                elif any(ext in lower_val for ext in (".jpg", ".jpeg", ".png", ".webp")) or "image" in media_type:
                    seen_urls.add(val)
                    idx = len(images) + 1
                    images.append(
                        {
                            "label": f"Image {idx}" if idx > 1 else "Original Image",
                            "ext": "jpg",
                            "url": val,
                        }
                    )

            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    if not video_formats and not images:
        return None

    if thumb and not images:
        images.append({"label": "HD Thumbnail / Cover", "ext": "jpg", "url": thumb})

    audio_formats: list[dict[str, Any]] = []
    if FFMPEG_AVAILABLE and video_formats:
        audio_formats.append(
            {
                "format_id": "mp3_extract",
                "ext": "mp3",
                "quality": "192 kbps MP3",
                "abr": 192,
                "filesize": None,
                "direct_url": video_formats[0]["direct_url"],
                "extract_mp3": True,
            }
        )

    return {
        "title": title,
        "uploader": "Instagram",
        "duration": None,
        "thumbnail": thumb or (images[0]["url"] if images else None),
        "platform": "instagram",
        "webpage_url": url,
        "ffmpeg_available": FFMPEG_AVAILABLE,
        "video_formats": video_formats[:15],
        "audio_formats": audio_formats,
        "images": images[:15],
    }


def _extract_youtube_id(url: str) -> Optional[str]:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if "youtu.be" in host:
        return parsed.path.strip("/").split("/")[0] or None
    if "/shorts/" in parsed.path:
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "shorts":
            return parts[1]
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def _extract_youtube_rapidapi(url: str) -> Optional[dict[str, Any]]:
    """Fallback to a configured RapidAPI YouTube Downloader when cloud IPs hit YouTube bot checks."""
    if not (YT_RAPIDAPI_KEY and YT_RAPIDAPI_URL):
        return None

    host = YT_RAPIDAPI_HOST or (urlparse(YT_RAPIDAPI_URL).hostname or "")
    headers = {
        "x-rapidapi-key": YT_RAPIDAPI_KEY,
        "x-rapidapi-host": host,
    }
    param_val = url
    if YT_RAPIDAPI_PARAM.lower() in ("id", "videoid", "video_id"):
        vid_id = _extract_youtube_id(url)
        if not vid_id:
            return None
        param_val = vid_id

    try:
        params = {YT_RAPIDAPI_PARAM: param_val}
        if "youtube-media-downloader.p.rapidapi.com" in YT_RAPIDAPI_URL:
            params.update({"urlAccess": "normal", "videos": "auto", "audios": "auto"})
        with httpx.Client(follow_redirects=True, timeout=25.0, headers=headers) as client:
            resp = client.get(YT_RAPIDAPI_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        return None

    video_formats: list[dict[str, Any]] = []
    audio_formats: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    title = "YouTube Video"
    uploader = "YouTube"
    thumb: Optional[str] = None

    # Dedicated parser for youtube-media-downloader.p.rapidapi.com/v2/video/details
    if isinstance(data, dict) and ("videos" in data or "audios" in data):
        title = (data.get("title") or title).strip()
        channel = data.get("channel") or {}
        if isinstance(channel, dict) and channel.get("name"):
            uploader = str(channel["name"]).strip()
        thumbs = data.get("thumbnails") or []
        if isinstance(thumbs, list) and thumbs:
            last_t = thumbs[-1]
            if isinstance(last_t, dict) and last_t.get("url"):
                thumb = last_t["url"]

        raw_auds = (data.get("audios") or {}).get("items") or []
        best_m4a_url: Optional[str] = None
        for idx, a in enumerate(raw_auds, start=1):
            a_url = a.get("url")
            if not (isinstance(a_url, str) and a_url.startswith("http")) or a_url in seen_urls:
                continue
            seen_urls.add(a_url)
            ext = (a.get("extension") or "m4a").lower()
            if ext == "m4a" and not best_m4a_url:
                best_m4a_url = a_url
            audio_formats.append(
                {
                    "format_id": f"yt_aud_{idx}",
                    "ext": ext,
                    "quality": f"{ext.upper()} Audio",
                    "abr": 128,
                    "filesize": a.get("sizeText"),
                    "direct_url": a_url,
                }
            )

        raw_vids = (data.get("videos") or {}).get("items") or []
        seen_q: set[str] = set()
        for idx, v in enumerate(raw_vids, start=1):
            v_url = v.get("url")
            ext = (v.get("extension") or "mp4").lower()
            if not (isinstance(v_url, str) and v_url.startswith("http")) or ext != "mp4":
                continue
            q = str(v.get("quality") or "720p").strip()
            has_audio = bool(v.get("hasAudio"))
            if q in seen_q:
                continue
            seen_q.add(q)
            h_match = re.search(r"(\d{3,4})p", q)
            height = int(h_match.group(1)) if h_match else 720
            can_merge = (not has_audio) and FFMPEG_AVAILABLE and bool(best_m4a_url)
            video_formats.append(
                {
                    "format_id": f"yt_vid_{idx}",
                    "ext": "mp4",
                    "quality": q,
                    "height": height,
                    "resolution": q,
                    "filesize": v.get("sizeText"),
                    "has_audio": has_audio or can_merge,
                    "direct_url": v_url,
                    "audio_url": best_m4a_url if can_merge else None,
                }
            )

        if FFMPEG_AVAILABLE and (best_m4a_url or video_formats):
            audio_formats.insert(
                0,
                {
                    "format_id": "mp3_extract",
                    "ext": "mp3",
                    "quality": "192 kbps MP3",
                    "abr": 192,
                    "filesize": None,
                    "direct_url": best_m4a_url or video_formats[0]["direct_url"],
                    "extract_mp3": True,
                },
            )

        if video_formats or audio_formats:
            images = [{"label": "HD Thumbnail", "ext": "jpg", "url": thumb}] if thumb else []
            return {
                "title": title,
                "uploader": uploader,
                "duration": None,
                "thumbnail": thumb,
                "platform": "youtube",
                "webpage_url": url,
                "ffmpeg_available": FFMPEG_AVAILABLE,
                "video_formats": video_formats[:10],
                "audio_formats": audio_formats[:6],
                "images": images,
            }

    def walk(node: Any) -> None:
        nonlocal title, uploader, thumb
        if isinstance(node, dict):
            if isinstance(node.get("title"), str) and node["title"].strip():
                title = node["title"].strip()
            for a_key in ("author", "channelTitle", "uploader"):
                if isinstance(node.get(a_key), str) and node[a_key].strip():
                    uploader = node[a_key].strip()
            for t_key in ("thumbnail", "thumb", "cover"):
                val_t = node.get(t_key)
                if isinstance(val_t, str) and val_t.startswith("http") and not thumb:
                    thumb = val_t

            mime = str(node.get("mimeType") or node.get("type") or "").lower()
            quality_lbl = str(node.get("qualityLabel") or node.get("quality") or "").strip()
            for u_key in ("url", "download_url", "link", "video_url"):
                val = node.get(u_key)
                if not (isinstance(val, str) and val.startswith("http")) or val in seen_urls:
                    continue
                if "audio" in mime or any(ext in val.lower() for ext in (".mp3", ".m4a")):
                    seen_urls.add(val)
                    ext = "mp3" if ".mp3" in val.lower() or "mpeg" in mime else "m4a"
                    audio_formats.append(
                        {
                            "format_id": f"yt_rapid_a{len(audio_formats) + 1}",
                            "ext": ext,
                            "quality": quality_lbl or f"{ext.upper()} Audio",
                            "abr": 192,
                            "filesize": None,
                            "direct_url": val,
                        }
                    )
                elif "video" in mime or ".mp4" in val.lower() or quality_lbl:
                    seen_urls.add(val)
                    h_match = re.search(r"(\d{3,4})p", quality_lbl)
                    height = int(h_match.group(1)) if h_match else 720
                    video_formats.append(
                        {
                            "format_id": f"yt_rapid_v{len(video_formats) + 1}",
                            "ext": "mp4",
                            "quality": quality_lbl or f"{height}p",
                            "height": height,
                            "resolution": quality_lbl or f"{height}p",
                            "filesize": None,
                            "has_audio": True,
                            "direct_url": val,
                        }
                    )

            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    if not video_formats and not audio_formats:
        return None

    video_formats.sort(key=lambda x: x["height"], reverse=True)
    if FFMPEG_AVAILABLE and video_formats and not audio_formats:
        audio_formats.append(
            {
                "format_id": "mp3_extract",
                "ext": "mp3",
                "quality": "192 kbps MP3",
                "abr": 192,
                "filesize": None,
                "direct_url": video_formats[0]["direct_url"],
                "extract_mp3": True,
            }
        )

    images = [{"label": "HD Thumbnail", "ext": "jpg", "url": thumb}] if thumb else []
    return {
        "title": title,
        "uploader": uploader,
        "duration": None,
        "thumbnail": thumb,
        "platform": "youtube",
        "webpage_url": url,
        "ffmpeg_available": FFMPEG_AVAILABLE,
        "video_formats": video_formats[:10],
        "audio_formats": audio_formats[:6],
        "images": images,
    }


def _extract_info_sync(url: str, platform: str, is_ig_story: bool) -> dict[str, Any]:
    # On 512 MB cloud containers, try lightweight RapidAPI for YouTube first to avoid yt-dlp+node OOM & IP blocks
    if platform == "youtube" and YT_RAPIDAPI_KEY and YT_RAPIDAPI_URL:
        yt_rapid = _extract_youtube_rapidapi(url)
        if yt_rapid:
            return yt_rapid

    ydl_opts = base_ydl_opts(noplaylist=not is_ig_story, socket_timeout=20, platform=platform)
    ydl_opts["skip_download"] = True
    ydl_opts["extract_flat"] = False

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                if platform == "youtube":
                    yt_rapid = _extract_youtube_rapidapi(url)
                    if yt_rapid:
                        return yt_rapid
                    raise HTTPException(status_code=422, detail="Could not extract YouTube video formats from this server IP.")
                return extract_og_fallback(url, platform)
            parsed = parse_ytdlp_info(info, platform, url)
            if not parsed["video_formats"] and not parsed["audio_formats"]:
                if platform == "youtube":
                    yt_rapid = _extract_youtube_rapidapi(url)
                    if yt_rapid:
                        return yt_rapid
                    raise HTTPException(status_code=422, detail="No YouTube video or audio formats were returned by this server IP.")
                if not parsed["images"]:
                    return extract_og_fallback(url, platform)
            return parsed
    except yt_dlp.utils.DownloadError as exc:
        err_msg = str(exc).lower()
        if platform == "youtube":
            yt_rapid = _extract_youtube_rapidapi(url)
            if yt_rapid:
                return yt_rapid
            raise HTTPException(
                status_code=422,
                detail=(
                    f"YouTube extraction failed on server: {str(exc)[:220]}"
                ),
            )
        if platform == "instagram" and any(
            k in err_msg for k in ("login", "cookies", "sign in", "rate-limit", "empty media")
        ):
            rapid_result = _extract_instagram_rapidapi(url)
            if rapid_result:
                return rapid_result
            raise HTTPException(
                status_code=422,
                detail=(
                    "Instagram blocked unauthenticated access (empty media response). "
                    "Add RAPIDAPI_KEY + RAPIDAPI_URL in .env (or cookies.txt) to enable Instagram Reels, Posts & Stories."
                ),
            )
        return extract_og_fallback(url, platform)


def _stream_to_file(
    url: str,
    dest_path: str,
    timeout: float = 60.0,
    headers: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Stream a remote file to disk in 64 KB chunks to avoid buffering large videos in RAM."""
    with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(dest_path, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            return resp.headers.get("content-type")


def _download_media_sync(
    validated_url: str,
    format_id: Optional[str],
    temp_dir: str,
    mode: str = "media",
    audio_url: Optional[str] = None,
) -> Path:
    out_template = os.path.join(temp_dir, "download.%(ext)s")

    if mode == "merge_direct" and audio_url and FFMPEG_AVAILABLE:
        import subprocess
        v_path = os.path.join(temp_dir, "video.mp4")
        a_path = os.path.join(temp_dir, "audio.m4a")
        out_path = os.path.join(temp_dir, "merged.mp4")
        validated_audio = validate_public_url(audio_url)
        _stream_to_file(validated_url, v_path, timeout=90.0)
        _stream_to_file(validated_audio, a_path, timeout=90.0)
        subprocess.run(
            ["ffmpeg", "-y", "-i", v_path, "-i", a_path, "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", out_path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return Path(out_path)

    if mode == "mp3_direct":
        import subprocess
        src_path = os.path.join(temp_dir, "source.mp4")
        mp3_path = os.path.join(temp_dir, "audio.mp3")
        _stream_to_file(validated_url, src_path, timeout=90.0)
        subprocess.run(
            ["ffmpeg", "-y", "-i", src_path, "-vn", "-ab", "192k", mp3_path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return Path(mp3_path)

    platform = detect_platform(validated_url)
    ydl_opts = base_ydl_opts(noplaylist=True, socket_timeout=30, platform=platform)
    ydl_opts["outtmpl"] = out_template

    if (mode == "mp3" or format_id == "mp3_extract") and FFMPEG_AVAILABLE:
        ydl_opts["format"] = "bestaudio/best"
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    elif format_id:
        ydl_opts["format"] = format_id
        if "+" in format_id and FFMPEG_AVAILABLE:
            ydl_opts["merge_output_format"] = "mp4"
            # Ensure AAC audio + faststart so merged MP4 plays with sound on Android & iOS
            ydl_opts["postprocessor_args"] = {"merger": ["-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart"]}
    else:
        if FFMPEG_AVAILABLE:
            ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
            ydl_opts["merge_output_format"] = "mp4"
            ydl_opts["postprocessor_args"] = {"merger": ["-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart"]}
        else:
            ydl_opts["format"] = "best[ext=mp4]/best"

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([validated_url])
    except yt_dlp.utils.DownloadError:
        # Fallback to bestvideo+bestaudio/best so DASH streams (like Instagram) always include audio
        fallback_opts = base_ydl_opts(noplaylist=True, socket_timeout=30, platform=platform)
        fallback_opts["outtmpl"] = out_template
        if FFMPEG_AVAILABLE:
            fallback_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
            fallback_opts["merge_output_format"] = "mp4"
            fallback_opts["postprocessor_args"] = {"merger": ["-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart"]}
        else:
            fallback_opts["format"] = "best[ext=mp4]/best"
        try:
            with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                ydl.download([validated_url])
        except yt_dlp.utils.DownloadError:
            if detect_platform(validated_url) == "instagram":
                rapid = _extract_instagram_rapidapi(validated_url)
                if rapid and rapid.get("video_formats"):
                    direct_url = rapid["video_formats"][0]["direct_url"]
                    dl_path = os.path.join(temp_dir, "instagram.mp4")
                    _stream_to_file(direct_url, dl_path, timeout=90.0)
                    return Path(dl_path)
            raise

    files = [f for f in Path(temp_dir).iterdir() if f.is_file() and f.suffix != ".part"]
    if not files:
        raise HTTPException(status_code=500, detail="Download completed but no output file was produced.")
    return files[0]


@app.post("/api/info")
async def get_media_info(payload: InfoRequest):
    url = validate_public_url(payload.url)
    now = time.monotonic()
    cached = _INFO_CACHE.get(url)
    if cached and (now - cached[0]) < _INFO_CACHE_TTL:
        return cached[1]

    platform = detect_platform(url)
    is_ig_story = platform == "instagram" and "/stories/" in url.lower()

    try:
        async with INFO_SEMAPHORE:
            result = await asyncio.to_thread(_extract_info_sync, url, platform, is_ig_story)
        if len(_INFO_CACHE) >= _INFO_CACHE_MAX:
            oldest_key = min(_INFO_CACHE, key=lambda k: _INFO_CACHE[k][0])
            _INFO_CACHE.pop(oldest_key, None)
        _INFO_CACHE[url] = (now, result)
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to inspect media link: {exc}")


@app.get("/api/download")
async def download_media(
    url: str = Query(..., description="Original media page URL or direct image URL"),
    mode: str = Query("media", description="'media' for yt-dlp stream or 'image' for direct image"),
    format_id: Optional[str] = Query(None),
    audio_url: Optional[str] = Query(None),
    title: str = Query("media"),
    ext: str = Query("mp4"),
):
    validated_url = validate_public_url(url)
    safe_title = sanitize_filename(title, fallback="ytsave_media")
    safe_ext = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"

    if mode in ("image", "direct"):
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        temp_dir = tempfile.mkdtemp(prefix="ytsave_direct_")
        filename = f"{safe_title}.{safe_ext}"
        dest_path = os.path.join(temp_dir, filename)
        try:
            async with DOWNLOAD_SEMAPHORE:
                resp_ct = await asyncio.to_thread(_stream_to_file, validated_url, dest_path, 90.0, headers)
            default_mime = "video/mp4" if safe_ext == "mp4" else "image/jpeg"
            content_type = resp_ct or mimetypes.guess_type(filename)[0] or default_mime
        except Exception as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise HTTPException(status_code=502, detail=f"Failed to download media: {exc}")

        return FileResponse(
            path=dest_path,
            media_type=content_type,
            filename=filename,
            background=BackgroundTask(shutil.rmtree, temp_dir, True),
        )

    # Media download via yt-dlp (or ffmpeg MP3/merge extraction) into a temporary directory
    temp_dir = tempfile.mkdtemp(prefix="ytsave_")
    try:
        async with DOWNLOAD_SEMAPHORE:
            downloaded_file = await asyncio.to_thread(_download_media_sync, validated_url, format_id, temp_dir, mode, audio_url)

        actual_ext = downloaded_file.suffix.lstrip(".") or safe_ext
        download_name = f"{safe_title}.{actual_ext}"
        media_type = mimetypes.guess_type(download_name)[0] or "application/octet-stream"

        return FileResponse(
            path=str(downloaded_file),
            media_type=media_type,
            filename=download_name,
            background=BackgroundTask(shutil.rmtree, temp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Download failed: {exc}")
