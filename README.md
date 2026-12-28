# ClipVault — All-in-One Media Downloader

A fast, clean web application for downloading videos, audio, and images from **YouTube**, **Instagram**, **Pinterest**, TikTok, X/Twitter, Facebook, Reddit, and 1,000+ other sites.

## Features
- **All-in-One Link Support**: Auto-detects YouTube, Instagram, Pinterest, TikTok, X, and generic `yt-dlp` links.
- **Pinterest & Instagram Image Fallback**: Extracts original-quality images when a link is an image pin or photo post.
- **Video, Audio & Thumbnail Tabs**: Choose resolution/format (`MP4`, `WEBM`, `M4A`) or download HD thumbnails.
- **Light & Dark Mode** + **Recent Links History**.

## Quick Start

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Then open **http://127.0.0.1:8000** in your browser.

### Instagram Stories Note
Instagram gates `/stories/` behind login. To enable Instagram Story downloads, export your browser's Instagram cookies to a Netscape-format `cookies.txt` file in the project root folder (`c:\Users\kpand\OneDrive\Desktop\acda\Client-1\download\cookies.txt`). The server detects `cookies.txt` automatically.
