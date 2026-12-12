"""
ROUBO backend - FastAPI + yt-dlp.

POST /extract   metadata for a link (title, thumbnail, real resolution)
GET  /download  the actual video file (video + audio), streamed to the phone
GET  /          health check

Design notes
------------
* The phone never talks to TikTok/Instagram directly: their CDN links are
  signed for the requesting IP, so the phone would get 403. The server fetches
  and passes the bytes on.
* A single-file (progressive) format that already has audio is streamed
  straight through, with HTTP Range support so a dropped download can resume.
* When only separate video/audio streams exist (Instagram 1080p, YouTube),
  yt-dlp downloads both and ffmpeg muxes them into one mp4, which is then
  served from disk.
* Resolution is measured on the SHORT side of the frame. TikTok reports a
  vertical 1080x1920 video as height=1920, so filtering on "height <= 1080"
  would silently drop the best quality.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, Optional
from urllib.parse import quote, urlparse

import requests
import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "200"))
MAX_BYTES = MAX_FILE_MB * 1024 * 1024

EXTRACT_TIMEOUT = int(os.environ.get("EXTRACT_TIMEOUT", "45"))   # seconds
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "180"))  # seconds
CACHE_TTL = 600

# TikTok refuses some posts to the region this server runs in (status 10231,
# cross_border_violation). A public no-key metadata endpoint still answers for
# those, so it is used only in that case, never for a normal link.
REGION_FALLBACK = os.environ.get("REGION_FALLBACK", "1").lower() not in ("0", "false", "no", "off")
REGION_FALLBACK_API = os.environ.get("REGION_FALLBACK_API", "https://www.tikwm.com/api/")
REGION_FALLBACK_TIMEOUT = int(os.environ.get("REGION_FALLBACK_TIMEOUT", "20"))
# Some metadata endpoints answer 403 to this server's address range, so the same
# request can go out through a free text proxy that fetches it from elsewhere.
REGION_FALLBACK_PROXY = os.environ.get("REGION_FALLBACK_PROXY", "https://r.jina.ai/")                                                  # 10 minutes

ALLOWED_QUALITIES = {"720", "1080"}

# Only these hosts are accepted. Anything else is refused before yt-dlp runs,
# which also keeps the server from being used to fetch arbitrary URLs.
ALLOWED_HOSTS = (
    "tiktok.com", "tiktokv.com", "vm.tiktok.com", "vt.tiktok.com",
    "instagram.com", "instagr.am", "cdninstagram.com",
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "facebook.com", "fb.watch", "fb.com",
    "snapchat.com", "snap.com",
    "twitter.com", "x.com",
    "threads.net", "threads.com",
    "pinterest.com", "pin.it",
    "reddit.com", "redd.it",
)

PLATFORM_NAMES = {
    "TikTok": "TikTok",
    "Instagram": "Instagram",
    "Youtube": "YouTube",
    "Facebook": "Facebook",
    "Snapchat": "Snapchat",
    "Twitter": "X (Twitter)",
    "Threads": "Threads",
    "Pinterest": "Pinterest",
    "Reddit": "Reddit",
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# --------------------------------------------------------------------------
# ffmpeg / ffprobe
# --------------------------------------------------------------------------


def _find_ffmpeg() -> Optional[str]:
    """ffmpeg bundled with the app (imageio-ffmpeg) or one already on PATH."""
    try:
        import imageio_ffmpeg
        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and os.path.exists(path):
            return path
    except Exception:
        pass
    return shutil.which("ffmpeg")


FFMPEG = _find_ffmpeg()


def _probe_short_side(url: str, headers: dict) -> Optional[int]:
    """Read width/height of a video URL without downloading it."""
    if not FFMPEG:
        return None
    headers = dict(headers or {})
    headers.setdefault("User-Agent", UA)
    header_arg = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
    cmd = [FFMPEG, "-hide_banner"]
    if header_arg:
        cmd += ["-headers", header_arg]
    cmd += ["-i", url]
    try:
        out = subprocess.run(
            cmd, capture_output=True, timeout=12, text=True,
            errors="replace",
        ).stderr
    except Exception:
        return None
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", out)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    return min(w, h) if min(w, h) > 0 else None


# --------------------------------------------------------------------------
# Cookies (optional)
# --------------------------------------------------------------------------

COOKIES_FILE: Optional[str] = None
_cookies_text = os.environ.get("COOKIES_TXT", "").strip()
if _cookies_text:
    _cookies_path = os.path.join(tempfile.gettempdir(), "roubo_cookies.txt")
    with open(_cookies_path, "w", encoding="utf-8") as fh:
        fh.write(_cookies_text + "\n")
    COOKIES_FILE = _cookies_path

# --------------------------------------------------------------------------
# yt-dlp options
# --------------------------------------------------------------------------


def _base_opts() -> dict:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 1,
        "geo_bypass": True,
        "cachedir": False,
        "http_headers": {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    return opts


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------


class VideoRequest(BaseModel):
    url: str
    quality: str = "1080"


def _clean_url(url: str) -> str:
    url = (url or "").strip()
    if len(url) > 2048:
        raise HTTPException(400, "اللينك طويل جدًا، تأكد إنه لينك فيديو عادي")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "اللينك لازم يبدأ بـ http أو https")
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        raise HTTPException(400, "اللينك ده مش صحيح")
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise HTTPException(
            400,
            "الموقع ده مش مدعوم. حط لينك فيديو من تيك توك أو انستجرام أو يوتيوب أو فيسبوك أو سناب شات",
        )
    return url


def _clean_quality(quality: str) -> str:
    quality = str(quality or "").strip()
    return quality if quality in ALLOWED_QUALITIES else "1080"


# --------------------------------------------------------------------------
# Format selection
# --------------------------------------------------------------------------


def _short_side(fmt: dict) -> Optional[int]:
    sides = [fmt.get("width"), fmt.get("height")]
    sides = [int(s) for s in sides if isinstance(s, int) and s > 0]
    return min(sides) if sides else None


def _has_video(fmt: dict) -> bool:
    return fmt.get("vcodec") != "none"


def _has_audio(fmt: dict) -> bool:
    return fmt.get("acodec") != "none"


def _rank_video(fmt: dict):
    codec = str(fmt.get("vcodec") or "")
    # h264 plays everywhere; prefer it when the resolution is the same.
    h264_bonus = 1 if codec.startswith(("h264", "avc")) else 0
    ext_bonus = 1 if fmt.get("ext") == "mp4" else 0
    return (_short_side(fmt) or 0, h264_bonus, ext_bonus, fmt.get("tbr") or 0)


def _rank_audio(fmt: dict):
    ext = str(fmt.get("ext") or "")
    ext_bonus = {"m4a": 2, "mp4": 2, "aac": 2, "webm": 1, "opus": 1}.get(ext, 0)
    return (ext_bonus, fmt.get("abr") or fmt.get("tbr") or 0)


def _pick_formats(info: dict, quality: str) -> dict:
    """Decide between one progressive file and a video+audio merge."""
    target = int(quality)
    formats = [f for f in (info.get("formats") or []) if f.get("url")]

    if not formats:
        # Some extractors only expose a single top-level format.
        if info.get("url") and _has_video(info) and _has_audio(info):
            return {
                "mode": "direct",
                "url": info["url"],
                "headers": {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()},
                "format_id": info.get("format_id") or "single",
                "short_side": _short_side(info),
                "ext": info.get("ext") or "mp4",
                "filesize": info.get("filesize") or info.get("filesize_approx"),
            }
        raise HTTPException(400, "مفيش فيديو في اللينك ده، جرب لينك تاني")

    progressive = [f for f in formats if _has_video(f) and _has_audio(f)]
    video_only = [f for f in formats if _has_video(f) and not _has_audio(f)]
    audio_only = [f for f in formats if _has_audio(f) and not _has_video(f)]

    prog_in_range = [f for f in progressive if (_short_side(f) or 0) <= target] or progressive
    best_prog = max(prog_in_range, key=_rank_video) if prog_in_range else None

    videos_in_range = [f for f in video_only if (_short_side(f) or 0) <= target]
    best_video = max(videos_in_range or video_only, key=_rank_video) if video_only else None
    best_audio = max(audio_only, key=_rank_audio) if audio_only else None

    prog_side = _short_side(best_prog) if best_prog else None
    if best_prog is not None and prog_side is None:
        # Instagram hides the resolution of its progressive file: read it.
        prog_side = _probe_short_side(
            best_prog["url"],
            {str(k): str(v) for k, v in (best_prog.get("http_headers") or {}).items()},
        )

    vid_side = _short_side(best_video) if best_video else None

    use_merge = (
        best_video is not None
        and (best_prog is None or (vid_side or 0) > (prog_side or 0))
    )

    if use_merge and not FFMPEG:
        # Without ffmpeg the two streams cannot be joined; fall back.
        use_merge = False

    if use_merge:
        return {
            "mode": "merge",
            "video_id": best_video["format_id"],
            "audio_id": best_audio["format_id"] if best_audio else None,
            "short_side": vid_side,
            "ext": "mp4",
            "filesize": (best_video.get("filesize") or 0) + ((best_audio or {}).get("filesize") or 0) or None,
        }

    chosen = best_prog or best_video
    if chosen is None:
        raise HTTPException(400, "مش لاقي صيغة فيديو تنفع في اللينك ده")

    return {
        "mode": "direct",
        "url": chosen["url"],
        "headers": {str(k): str(v) for k, v in (chosen.get("http_headers") or {}).items()},
        "format_id": chosen["format_id"],
        "short_side": prog_side if chosen is best_prog else vid_side,
        "ext": chosen.get("ext") or "mp4",
        "filesize": chosen.get("filesize") or chosen.get("filesize_approx"),
    }


# --------------------------------------------------------------------------
# Extraction with timeout + small cache
# --------------------------------------------------------------------------

_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=8)


def _with_timeout(fn, timeout: int, *args):
    future = _POOL.submit(fn, *args)
    try:
        return future.result(timeout=timeout)
    except FutureTimeout:
        raise HTTPException(504, "السيرفر اتأخر في الرد، جرب تاني بعد لحظات")


def _extract_info(url: str) -> dict:
    with yt_dlp.YoutubeDL(_base_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise HTTPException(400, "مش قادر أقرأ اللينك ده، جرب لينك تاني")
    if info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise HTTPException(400, "مفيش فيديو في اللينك ده")
        info = entries[0]
    return info


def _platform_name(info: dict) -> str:
    key = str(info.get("extractor_key") or "")
    for name, label in PLATFORM_NAMES.items():
        if key.lower().startswith(name.lower()):
            return label
    return key or "Social"


def _is_region_block(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return "10231" in text or "cross_border" in text


def _impersonated_get():
    try:
        from curl_cffi import requests as browser_requests
    except Exception:
        return None

    def getter(url, params=None, headers=None, timeout=20):
        return browser_requests.get(url, params=params, headers=headers,
                                    impersonate="chrome", timeout=timeout)
    return getter


_IMPERSONATED = None


def _impersonated_get_cached():
    global _IMPERSONATED
    if _IMPERSONATED is None:
        _IMPERSONATED = _impersonated_get() or False
    return _IMPERSONATED or None


def _http_json(url: str, params: Optional[dict] = None, timeout: int = 20):
    """GET a URL as JSON with a browser fingerprint first, plain requests second."""
    diag = {}
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    for label, getter in (("impersonated", _impersonated_get_cached()), ("plain", requests.get)):
        if getter is None:
            continue
        try:
            response = getter(url, params=params, headers=headers, timeout=timeout)
            diag[label] = response.status_code
            return response.json(), diag
        except Exception as exc:
            diag[f"{label}_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    return None, diag


def _json_from_text(text: str):
    """Pull the first JSON object out of a text or markdown response."""
    start = (text or "").find("{")
    if start < 0:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(text[start:])
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _http_text_json(url: str, timeout: int = 40):
    diag = {}
    headers = {"User-Agent": UA, "Accept": "text/plain, application/json, */*"}
    for label, getter in (("impersonated", _impersonated_get_cached()), ("plain", requests.get)):
        if getter is None:
            continue
        try:
            response = getter(url, headers=headers, timeout=timeout)
            diag[label] = response.status_code
            return _json_from_text(response.text or ""), diag
        except Exception as exc:
            diag[f"{label}_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    return None, diag


def _pick_from_tikwm_payload(payload: dict):
    if not payload or payload.get("code") not in (0, "0", None):
        return None
    data = payload.get("data") or {}
    play = data.get("hdplay") or data.get("play")
    if not play:
        return None
    if play.startswith("/"):
        play = "https://www.tikwm.com" + play
    return _fallback_pick(play, data.get("title"), data.get("duration"),
                          data.get("cover"), data.get("hd_size") or data.get("size"))


def _candidate_tikwm_proxied(url: str):
    target = f"{REGION_FALLBACK_API}?url={quote(url, safe='')}&hd=1"
    payload, diag = _http_text_json(REGION_FALLBACK_PROXY + target, 50)
    return _pick_from_tikwm_payload(payload), diag


def _fallback_pick(play_url: str, title, duration, cover, filesize) -> dict:
    return {
        "mode": "direct_url",
        "url": play_url,
        "headers": {"User-Agent": UA, "Referer": "https://www.tiktok.com/"},
        "format_id": "region-fallback",
        "ext": "mp4",
        "short_side": None,
        "filesize": filesize,
        "title": title or "ROUBO_Video",
        "duration": duration or 0,
        "thumbnail": cover or "",
        "platform": "TikTok",
        "region_fallback": True,
    }


def _candidate_tikwm(url: str):
    payload, diag = _http_json(REGION_FALLBACK_API, {"url": url, "hd": 1},
                               REGION_FALLBACK_TIMEOUT)
    return _pick_from_tikwm_payload(payload), diag


def _candidate_tikmate(url: str):
    payload, diag = _http_json("https://api.tikmate.app/api/lookup", {"url": url}, 20)
    if not payload or not payload.get("success"):
        return None, diag
    token, ident = payload.get("token"), payload.get("id")
    if not token or not ident:
        return None, diag
    return _fallback_pick(f"https://tikmate.app/download/{token}/{ident}.mp4",
                          None, None, None, None), diag


REGION_FALLBACK_CANDIDATES = (
    ("tikwm", _candidate_tikwm),
    ("tikwm_proxied", _candidate_tikwm_proxied),
    ("tikmate", _candidate_tikmate),
)


def _region_fallback(url: str, diag_out: Optional[dict] = None) -> Optional[dict]:
    """Last resort for a post TikTok will not serve to this region.

    Walks the candidate endpoints in order and returns the first pick that comes
    back with a play address. The file is the platform's own no-watermark mp4
    with audio; its resolution can be lower than the post's maximum.
    """
    if not REGION_FALLBACK:
        return None
    for name, candidate in REGION_FALLBACK_CANDIDATES:
        pick, diag = candidate(url)
        if diag_out is not None:
            diag_out[name] = diag
        if pick:
            return pick
    return None


def _resolve(url: str, quality: str) -> dict:
    """Extract + pick a format. Result is cached for a few minutes."""
    cache_key = (url, quality)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]

    try:
        info = _with_timeout(_extract_info, EXTRACT_TIMEOUT, url)
    except Exception as exc:
        fallback = _region_fallback(url) if _is_region_block(exc) else None
        if not fallback:
            raise
        payload = {
            "source_url": url,
            "quality": quality,
            "title": fallback["title"],
            "thumbnail": fallback["thumbnail"],
            "duration": fallback["duration"],
            "platform": fallback["platform"],
            "short_side": fallback["short_side"],
            "filesize": fallback["filesize"],
            "pick": fallback,
        }
        with _CACHE_LOCK:
            if len(_CACHE) > 200:
                _CACHE.clear()
            _CACHE[cache_key] = (now, payload)
        return payload
    picked = _pick_formats(info, quality)

    payload = {
        "source_url": url,
        "quality": quality,
        "title": (info.get("title") or info.get("description") or "ROUBO_Video"),
        "thumbnail": info.get("thumbnail") or "",
        "duration": info.get("duration") or 0,
        "platform": _platform_name(info),
        "short_side": picked.get("short_side"),
        "filesize": picked.get("filesize"),
        "pick": picked,
    }

    with _CACHE_LOCK:
        if len(_CACHE) > 200:
            _CACHE.clear()
        _CACHE[cache_key] = (now, payload)
    return payload


# --------------------------------------------------------------------------
# Arabic error messages
# --------------------------------------------------------------------------

_ERROR_HINTS = (
    # TikTok answers 10231 / cross_border_violation when a post is not served to
    # the region this server runs in. That is not a private or deleted post, and
    # saying so sent people looking for the wrong fix.
    (("cross_border", "not available in your region", "unavailable in your region",
      "status code 10231"),
     "تيك توك رافض يفتح الفيديو ده من سيرفراتنا (كود 10231). غالبًا الفيديو متاح في بلد "
     "معينة بس أو محتاج اشتراك في حساب صاحب الفيديو، ومش عيب في اللينك. جرّب فيديو تاني."),
    (("ip address is blocked", "blocked from accessing"),
     "الموقع رافض يفتح الفيديو من سيرفرنا دلوقتي. جرب فيديو تاني أو حاول بعد شوية."),
    (("login required", "requires authentication", "rate-limit", "rate limit",
      "checkpoint", "cookies", "not logged in", "empty media response"),
     "الفيديو ده محتاج تسجيل دخول أو الحساب مش متاح، مش هنقدر نجيبه."),
    (("private", "does not exist", "unavailable", "removed", "not available",
      "no video formats", "404"),
     "الفيديو مش موجود أو الحساب خاص. تأكد إن الحساب عام وجرب تاني."),
    (("unsupported url",),
     "اللينك ده مش مدعوم. حط لينك فيديو من تيك توك أو انستجرام أو يوتيوب."),
    (("timed out", "timeout", "connection reset", "temporary failure"),
     "السيرفر اتأخر في الرد، جرب تاني بعد لحظات."),
    (("requested format is not available",),
     "مفيش صيغة مناسبة للفيديو ده، جرب جودة تانية."),
)


def _friendly_error(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    for needles, message in _ERROR_HINTS:
        if any(n in text for n in needles):
            return message
    return "مش قادر أجيب الفيديو ده. جرب لينك تاني أو حاول بعد شوية."


def _as_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    return HTTPException(400, _friendly_error(exc))


# --------------------------------------------------------------------------
# Merging (only when the site serves separate video/audio streams)
# --------------------------------------------------------------------------


_DOWNLOAD_SLOTS = threading.BoundedSemaphore(int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "3")))


def _download_direct(url: str, headers: dict, tmpdir: str) -> str:
    """Fetch a file URL straight into tmpdir, with the same size guard."""
    path = os.path.join(tmpdir, "roubo.mp4")
    send_headers = {"User-Agent": UA}
    send_headers.update({str(k): str(v) for k, v in (headers or {}).items()})
    total = 0
    with requests.get(url, headers=send_headers, stream=True,
                      timeout=(20, DOWNLOAD_TIMEOUT)) as response:
        response.raise_for_status()
        with open(path, "wb") as handle:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_BYTES:
                    raise HTTPException(413, f"الفيديو أكبر من {MAX_FILE_MB} ميجا.")
                handle.write(chunk)
    if total == 0:
        raise HTTPException(400, "مقدرتش أنزّل الفيديو، جرب تاني بعد شوية")
    return path


def _download_file(url: str, pick: dict, quality: str) -> str:
    """Fetch the video on the server and return the temp file path.

    yt-dlp does the fetching on purpose: TikTok's CDN rejects a plain HTTP
    client with 403 unless the request carries the TLS fingerprint and headers
    it expects, and it is the only thing that can join separate video/audio
    streams. The phone never touches the CDN.
    """
    if not _DOWNLOAD_SLOTS.acquire(blocking=False):
        raise HTTPException(429, "السيرفر مشغول شوية، جرب تاني بعد لحظات")

    tmpdir = tempfile.mkdtemp(prefix="roubo_")
    keep_file = False
    try:
        if pick.get("mode") == "direct_url":
            path = _download_direct(pick["url"], pick.get("headers") or {}, tmpdir)
            keep_file = True
            return path

        attempts = []
        if pick["mode"] == "merge":
            fmt = pick["video_id"] + (f"+{pick['audio_id']}" if pick.get("audio_id") else "")
            attempts.append(fmt)
        else:
            attempts.append(pick["format_id"])
        # Safety net: if that exact format disappeared between /extract and
        # /download, let yt-dlp pick again.
        attempts.append(f"b[height<={quality}]/b")

        last_error: Optional[Exception] = None
        for fmt in attempts:
            opts = _base_opts()
            opts.update({
                "format": fmt,
                "outtmpl": os.path.join(tmpdir, "roubo.%(ext)s"),
                "merge_output_format": "mp4",
                "max_filesize": MAX_BYTES,
            })

            def _run():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])

            try:
                _with_timeout(_run, DOWNLOAD_TIMEOUT)
            except Exception as exc:
                last_error = exc
                for name in os.listdir(tmpdir):
                    path = os.path.join(tmpdir, name)
                    if os.path.isfile(path):
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                continue

            files = [
                os.path.join(tmpdir, name) for name in os.listdir(tmpdir)
                if not name.endswith((".part", ".ytdl", ".temp"))
            ]
            if not files:
                last_error = None
                continue
            path = max(files, key=os.path.getsize)
            if os.path.getsize(path) > MAX_BYTES:
                raise HTTPException(413, f"الفيديو أكبر من {MAX_FILE_MB} ميجا.")
            keep_file = True
            return path

        if last_error is not None:
            raise _as_http_error(last_error)
        raise HTTPException(
            413,
            f"الفيديو أكبر من {MAX_FILE_MB} ميجا، مقدرناش نحمّله من السيرفر.",
        )
    finally:
        _DOWNLOAD_SLOTS.release()
        if not keep_file:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------

app = FastAPI(title="ROUBO Video Downloader API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"],
)


@app.get("/")
def health_check():
    return {
        "app": "ROUBO API",
        "status": "running",
        "ffmpeg": bool(FFMPEG),
        "max_file_mb": MAX_FILE_MB,
    }


@app.post("/extract")
def extract_video(req: VideoRequest):
    url = _clean_url(req.url)
    quality = _clean_quality(req.quality)
    try:
        data = _resolve(url, quality)
    except Exception as exc:
        raise _as_http_error(exc)

    side = data.get("short_side")
    return {
        "status": "success",
        "title": data["title"],
        "thumbnail": data["thumbnail"],
        "duration": data["duration"],
        "platform": data["platform"],
        "resolution": f"{side}p" if side else f"{quality}p",
        "filesize_mb": round((data.get("filesize") or 0) / 1048576, 1) or None,
    }


@app.get("/download")
def download_video(url: str, quality: str = "1080"):
    url = _clean_url(url)
    quality = _clean_quality(quality)
    try:
        data = _resolve(url, quality)
        path = _download_file(url, data["pick"], quality)
    except Exception as exc:
        raise _as_http_error(exc)

    # FileResponse answers Range requests, so a download that drops on the
    # phone can resume instead of starting over.
    return FileResponse(
        path,
        media_type="video/mp4",
        filename="ROUBO.mp4",
        background=BackgroundTask(shutil.rmtree, os.path.dirname(path), True),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
