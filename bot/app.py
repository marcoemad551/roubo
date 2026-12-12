"""ROUBO Telegram bot.

Takes a TikTok / Instagram link in a Telegram chat and replies with the video
file itself, plus its title and resolution.

The download work is not reimplemented here: this module imports the hardened
extractor from ../backend/main.py (format selection, curl_cffi impersonation,
ffmpeg muxing, the Arabic error messages, the size guard) and only adds the
Telegram side of things.

Configuration (environment):
  TELEGRAM_TOKEN            bot token from @BotFather. Without it the service
                            still answers /health but cannot talk to Telegram.
  TELEGRAM_WEBHOOK_SECRET   random string Telegram must echo back in the
                            X-Telegram-Bot-Api-Secret-Token header.
  PUBLIC_URL                public base URL of this service. Defaults to
                            Render's RENDER_EXTERNAL_URL.
  TELEGRAM_MAX_UPLOAD_MB    hard cap for what we send (Telegram allows 50).
  ALLOWED_CHAT_IDS          optional comma-separated chat ids. Empty = anyone.
"""

import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional

import requests
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main as roubo  # noqa: E402  the hardened ROUBO extractor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("roubo-bot")

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
VERSION = (os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GIT_COMMIT") or "dev")[:7]
MAX_UPLOAD_MB = int(os.environ.get("TELEGRAM_MAX_UPLOAD_MB", "49"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_CHAT_IDS = {
    int(part) for part in os.environ.get("ALLOWED_CHAT_IDS", "").replace(" ", "").split(",")
    if part.strip().lstrip("-").isdigit()
}
COOLDOWN_SECONDS = int(os.environ.get("CHAT_COOLDOWN_SECONDS", "10"))
# One-time pairing code. With it set, the bot serves only the chat that paired
# and refuses everyone else, because the username is public and whoever writes
# first must not become the owner.
PAIR_CODE = os.environ.get("PAIR_CODE", "").strip()
STATS_RETENTION_SECONDS = int(os.environ.get("STATS_RETENTION_SECONDS", "1800"))
# The extractor clamps a quality request to a maximum short side, so a number
# higher than any real video means "whatever the post actually has". Nothing is
# re-encoded and nothing is branded: the file goes out as the platform serves it.
BEST_QUALITY = os.environ.get("BEST_QUALITY", "9999")
LOWER_QUALITY = os.environ.get("LOWER_QUALITY", "720")

WELCOME = (
    "ابعتلي لينك فيديو من تيك توك أو انستجرام وأنا أنزّله وأبعتهولك هنا.\n"
    "مثال: https://www.tiktok.com/@user/video/1234567890"
)
WORKING = "ثانية واحدة، بنزّل الفيديو..."
TOO_BIG = (
    "الفيديو أكبر من {mb} ميجا، وتليجرام مش بيسمح للبوتات تبعت ملفات أكبر من ٥٠ ميجا. "
    "جرّب فيديو أقصر أو من حساب تاني."
)
NOT_ALLOWED = "معلش، البوت ده مش متاح لك."
NEED_CODE = "البوت ده خاص. لو هو بتاعك، ابعت /start ومعاه كود التفعيل في نفس الرسالة."
PAIRED_OK = "تمام، اتفعّل على الشات ده. ابعت لينك فيديو من تيك توك أو انستجرام."
BAD_CODE = "الكود مش مظبوط. اتأكد منه وابعته تاني مع /start."
# The extractor lumps every "there is no video here" case into one line. In the
# bot the realistic causes are worth naming, because the fix differs for each.
NO_VIDEO_HINT = "الحساب خاص"
NO_VIDEO = (
    "مقدرتش ألاقي فيديو في اللينك ده. أشهر الأسباب:\n"
    "• بوست صور: تيك توك وانستجرام فيهم بوستات صور مش فيديو، ودي مش هتتسدّد كفيديو.\n"
    "• الفيديو اتحذف أو الحساب بقى خاص.\n"
    "• الحساب محتاج تسجيل دخول (انستجرام بيعمل كده مع الحسابات الخاصة).\n"
    "جرّب لينك فيديو تاني."
)
FALLBACK_ERROR = "مش قادر أجيب الفيديو ده. جرّب لينك تاني أو حاول بعد شوية."


# --------------------------------------------------------------------------
# Telegram transport
# --------------------------------------------------------------------------


def tg(method: str, data: Optional[dict] = None, files: Optional[dict] = None, timeout: int = 180):
    """Call one Bot API method. Returns the parsed JSON body."""
    if not TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is not configured")
    url = f"{API_BASE}/bot{TOKEN}/{method}"
    response = requests.post(url, data=data, files=files, timeout=timeout)
    try:
        payload = response.json()
    except ValueError:
        payload = {"ok": False, "description": response.text[:200]}
    if not payload.get("ok"):
        log.warning("telegram %s failed: %s", method, payload.get("description"))
    return payload


def send_message(chat_id: int, text: str) -> None:
    tg("sendMessage", data={"chat_id": chat_id, "text": text}, timeout=30)


def send_chat_action(chat_id: int, action: str = "upload_video") -> None:
    tg("sendChatAction", data={"chat_id": chat_id, "action": action}, timeout=30)


def set_webhook() -> None:
    """Point Telegram at this service. Runs on startup when a token exists."""
    if not TOKEN or not PUBLIC_URL:
        log.info("webhook not registered (token=%s url=%s)", bool(TOKEN), PUBLIC_URL or "-")
        return
    data = {
        "url": f"{PUBLIC_URL}/telegram",
        "allowed_updates": '["message"]',
        "drop_pending_updates": "false",
    }
    if WEBHOOK_SECRET:
        data["secret_token"] = WEBHOOK_SECRET
    result = tg("setWebhook", data=data, timeout=30)
    log.info("setWebhook -> %s %s", result.get("ok"), result.get("description", ""))


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


URL_RE = re.compile(r"https?://[^\s<>\"']+")
_COOLDOWN: dict = {}
_COOLDOWN_LOCK = threading.Lock()
_PAIRED: set = set()
_PAIRED_LOCK = threading.Lock()
_PAIR_USED = threading.Event()
_RECENT: list = []
_RECENT_LOCK = threading.Lock()
_SEEN: "OrderedDict[int, float]" = OrderedDict()
_SEEN_LOCK = threading.Lock()


def first_url(text: str) -> Optional[str]:
    match = URL_RE.search(text or "")
    return match.group(0).rstrip(").,;!") if match else None


def paired(chat_id: int) -> bool:
    with _PAIRED_LOCK:
        return chat_id in _PAIRED


def allowed(chat_id: int) -> bool:
    """Who the bot serves.

    ALLOWED_CHAT_IDS wins when set. Otherwise, if a pairing code is configured,
    only a chat that paired is served, so an unpaired stranger is refused.
    Nothing configured at all is the only open case.
    """
    if ALLOWED_CHAT_IDS:
        return chat_id in ALLOWED_CHAT_IDS or paired(chat_id)
    if PAIR_CODE:
        return paired(chat_id)
    return True


def try_pair(chat_id: int, text: str) -> bool:
    """Pair this chat when the one-time code in a /start message matches."""
    if not PAIR_CODE:
        return False
    stripped = (text or "").strip()
    if not stripped.lower().startswith("/start"):
        return False
    code = stripped[len("/start"):].strip()
    if code.startswith("-"):
        code = code[1:].strip()
    if not code:
        return False
    if _PAIR_USED.is_set() and not paired(chat_id):
        return False
    if not secrets.compare_digest(code, PAIR_CODE):
        return False
    with _PAIRED_LOCK:
        _PAIRED.add(chat_id)
    _PAIR_USED.set()
    return True


def cooling_down(chat_id: int) -> bool:
    now = time.time()
    with _COOLDOWN_LOCK:
        last = _COOLDOWN.get(chat_id, 0)
        if now - last < COOLDOWN_SECONDS:
            return True
        _COOLDOWN[chat_id] = now
        return False


def already_seen(update_id: Optional[int]) -> bool:
    """Telegram retries a webhook it could not deliver; answer each update once."""
    if update_id is None:
        return False
    with _SEEN_LOCK:
        if update_id in _SEEN:
            return True
        _SEEN[update_id] = time.time()
        while len(_SEEN) > 500:
            _SEEN.popitem(last=False)
    return False


def url_hash(url: str) -> str:
    """A short fingerprint instead of the link itself, query string included."""
    return hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:10]


def remember(entry: dict) -> None:
    """Keep the last few handled links so a delivery can be checked from outside."""
    entry = dict(entry)
    incoming = entry.pop("url", "")
    if incoming:
        entry["url_hash"] = url_hash(incoming)
    if entry.get("error"):
        entry["error"] = re.sub(r"https?://\S+", "<url>", str(entry["error"]))[:120]
    with _RECENT_LOCK:
        _RECENT.append(entry)
        cutoff = time.time() - STATS_RETENTION_SECONDS
        while _RECENT and _RECENT[0].get("at", 0) < cutoff:
            _RECENT.pop(0)
        del _RECENT[:-20]


def probe_video(path: str) -> dict:
    """Width, height and duration straight from the downloaded file."""
    info = {"width": None, "height": None, "duration": None}
    if not roubo.FFMPEG:
        return info
    try:
        out = subprocess.run(
            [roubo.FFMPEG, "-i", path],
            capture_output=True, text=True, timeout=30,
        ).stderr
    except Exception:
        return info
    size = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", out, re.S)
    if size:
        info["width"], info["height"] = int(size.group(1)), int(size.group(2))
    length = re.search(r"Duration: (\d+):(\d+):(\d+)", out)
    if length:
        hours, minutes, seconds = (int(part) for part in length.groups())
        info["duration"] = hours * 3600 + minutes * 60 + seconds
    return info


def cleanup(path: str) -> None:
    parent = os.path.dirname(path)
    if parent and os.path.basename(parent).startswith("roubo_"):
        shutil.rmtree(parent, ignore_errors=True)
    elif os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def caption_for(title: str, platform: str, probed: dict, note: str = "") -> str:
    title = (title or "فيديو").strip()
    if len(title) > 700:
        title = title[:697] + "..."
    bits = [platform or "فيديو"]
    if probed.get("width") and probed.get("height"):
        bits.append(f"{probed['width']}×{probed['height']}")
    if probed.get("duration"):
        total = int(probed["duration"])
        bits.append(f"{total // 60}:{total % 60:02d}")
    if note:
        bits.append(note)
    return f"{title}\n{' • '.join(bits)}"


# --------------------------------------------------------------------------
# The actual work
# --------------------------------------------------------------------------


def fetch_and_send(chat_id: int, url: str) -> None:
    """Resolve, download and upload one video. All errors are user-visible."""
    path = None
    try:
        cleaned = roubo._clean_url(url)
    except HTTPException as exc:
        remember({"at": int(time.time()), "chat": chat_id, "url": url[:300],
                  "stage": "clean_url", "sent": False, "error": str(exc.detail)[:200]})
        send_message(chat_id, str(exc.detail))
        return

    try:
        send_chat_action(chat_id)
        info = roubo._resolve(cleaned, BEST_QUALITY)
        path = roubo._download_file(cleaned, info["pick"], BEST_QUALITY)
        note = ""

        if os.path.getsize(path) > MAX_UPLOAD_BYTES:
            cleanup(path)
            path = None
            try:
                lower = roubo._resolve(cleaned, LOWER_QUALITY)
                path = roubo._download_file(cleaned, lower["pick"], LOWER_QUALITY)
                note = f"نسخة {LOWER_QUALITY}"
            except Exception as exc:
                log.info("720 fallback failed: %s", exc)
                path = None

        if not path or os.path.getsize(path) > MAX_UPLOAD_BYTES:
            remember({"at": int(time.time()), "chat": chat_id, "url": url[:300],
                      "stage": "too_big", "sent": False})
            send_message(chat_id, TOO_BIG.format(mb=MAX_UPLOAD_MB))
            return

        probed = probe_video(path)
        if (info.get("pick") or {}).get("region_fallback"):
            note = "نسخة بديلة، الموقع رافض النسخة الأصلية من السيرفر"
        caption = caption_for(info.get("title"), info.get("platform"), probed, note)
        send_chat_action(chat_id)

        data = {"chat_id": chat_id, "caption": caption, "supports_streaming": "true"}
        if probed.get("width"):
            data["width"] = str(probed["width"])
            data["height"] = str(probed["height"])
        if probed.get("duration"):
            data["duration"] = str(probed["duration"])

        with open(path, "rb") as handle:
            result = tg(
                "sendVideo",
                data=data,
                files={"video": ("roubo.mp4", handle, "video/mp4")},
                timeout=300,
            )
        remember({
            "at": int(time.time()),
            "chat": chat_id,
            "platform": info.get("platform"),
            "size": os.path.getsize(path),
            "width": probed.get("width"),
            "height": probed.get("height"),
            "sent": bool(result.get("ok")),
            "error": "" if result.get("ok") else str(result.get("description", ""))[:120],
        })
        if not result.get("ok"):
            send_message(chat_id, "حمّلت الفيديو بس مش قادر أبعته هنا. جرّب تاني بعد شوية.")
    except HTTPException as exc:
        remember({"at": int(time.time()), "chat": chat_id, "url": url[:300],
                  "stage": "fetch", "sent": False, "error": str(exc.detail)[:200]})
        detail = str(exc.detail)
        send_message(chat_id, NO_VIDEO if NO_VIDEO_HINT in detail else detail)
    except Exception as exc:
        log.exception("fetch_and_send failed")
        remember({"at": int(time.time()), "chat": chat_id, "url": url[:300],
                  "stage": "crash", "sent": False,
                  "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        send_message(chat_id, roubo._friendly_error(exc) or FALLBACK_ERROR)
    finally:
        if path:
            cleanup(path)


def handle_update(update: dict) -> None:
    if already_seen(update.get("update_id")):
        return
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    if chat.get("type") != "private":
        send_message(chat_id, "ابعتلي اللينك في شات خاص مع البوت.")
        return
    text = message.get("text") or message.get("caption") or ""

    if not allowed(chat_id):
        if try_pair(chat_id, text):
            remember({"at": int(time.time()), "chat": chat_id, "kind": "paired"})
            send_message(chat_id, PAIRED_OK)
            return
        remember({"at": int(time.time()), "chat": chat_id,
                  "kind": "refused", "stage": "not_allowed"})
        send_message(chat_id, NEED_CODE if PAIR_CODE else NOT_ALLOWED)
        return

    url = first_url(text)
    remember({
        "at": int(time.time()),
        "chat": chat_id,
        "kind": "link" if url else "text",
        "url": url or "",
    })
    if not url:
        send_message(chat_id, WELCOME)
        return
    if cooling_down(chat_id):
        send_message(chat_id, "استنى شوية قبل ما تبعت لينك تاني.")
        return

    send_message(chat_id, WORKING)
    fetch_and_send(chat_id, url)


# --------------------------------------------------------------------------
# Web service
# --------------------------------------------------------------------------

app = FastAPI(title="ROUBO Telegram bot")


@app.on_event("startup")
def on_startup() -> None:
    threading.Thread(target=set_webhook, daemon=True).start()


@app.get("/")
def health() -> JSONResponse:
    return JSONResponse({
        "app": "ROUBO Telegram bot",
        "status": "running",
        "version": VERSION,
        "configured": bool(TOKEN),
        "webhook_url": f"{PUBLIC_URL}/telegram" if PUBLIC_URL else "",
        "max_upload_mb": MAX_UPLOAD_MB,
        "ffmpeg": bool(roubo.FFMPEG),
        "restricted": bool(ALLOWED_CHAT_IDS),
    })


@app.get("/status")
def status() -> JSONResponse:
    """What the deployed bot looks like from Telegram's side, without the token."""
    if not TOKEN:
        return JSONResponse({"configured": False, "reason": "TELEGRAM_TOKEN is not set"})
    me = tg("getMe", timeout=30)
    hook = tg("getWebhookInfo", timeout=30)
    result = hook.get("result") or {}
    return JSONResponse({
        "configured": True,
        "bot_username": (me.get("result") or {}).get("username"),
        "webhook": {
            "url": result.get("url", ""),
            "pending_update_count": result.get("pending_update_count", 0),
            "last_error_message": result.get("last_error_message", ""),
        },
    })


def _guard(request: Request) -> None:
    """Diagnostics fail closed: no configured secret means no access at all."""
    if not WEBHOOK_SECRET:
        log.warning("refusing diagnostics: TELEGRAM_WEBHOOK_SECRET is not set")
        raise HTTPException(503, "diagnostics disabled")
    header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(header, WEBHOOK_SECRET):
        raise HTTPException(403, "forbidden")


@app.get("/stats")
def stats(request: Request) -> JSONResponse:
    """What the bot actually did, for checking a real delivery from outside."""
    _guard(request)
    cutoff = time.time() - STATS_RETENTION_SECONDS
    with _RECENT_LOCK:
        recent = [item for item in _RECENT if item.get("at", 0) >= cutoff]
    return JSONResponse({
        "version": VERSION,
        "configured": bool(TOKEN),
        "retention_seconds": STATS_RETENTION_SECONDS,
        "paired": len(_PAIRED),
        "sent": sum(1 for item in recent if item.get("sent")),
        "failed": sum(1 for item in recent if not item.get("sent")),
        "recent": recent[-10:],
    })


@app.post("/selftest")
async def selftest(request: Request) -> JSONResponse:
    """Resolve, download and probe one link on this server, without sending it.

    Used to check that the deployed server can still fetch a platform's links;
    it never talks to Telegram and never touches a chat.
    """
    _guard(request)
    payload = await request.json()
    url = payload.get("url") or ""
    quality = str(payload.get("quality") or BEST_QUALITY)
    try:
        cleaned = roubo._clean_url(url)
        info = roubo._resolve(cleaned, quality)
        path = roubo._download_file(cleaned, info["pick"], quality)
    except HTTPException as exc:
        return JSONResponse({"ok": False, "error": str(exc.detail)}, status_code=200)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": roubo._friendly_error(exc)}, status_code=200)
    try:
        probed = probe_video(path)
        return JSONResponse({
            "ok": True,
            "platform": info.get("platform"),
            "title": (info.get("title") or "")[:80],
            "bytes": os.path.getsize(path),
            "width": probed.get("width"),
            "height": probed.get("height"),
            "duration": probed.get("duration"),
        })
    finally:
        cleanup(path)


@app.get("/probe")
def probe(request: Request, url: str) -> JSONResponse:
    """Fetch one URL from this server and report what came back.

    Used while hunting for a free endpoint that this server's IP can reach;
    it returns a short head of the body, never a full response.
    """
    _guard(request)
    getter = roubo._impersonated_get_cached()
    result = {"url": url}
    for label, fn in (("impersonated", getter), ("plain", roubo.requests.get)):
        if fn is None:
            continue
        try:
            response = fn(url, headers={"User-Agent": roubo.UA,
                                        "Accept": "application/json, text/plain, */*"},
                          timeout=20)
            body = response.text or ""
            result[label] = {"status": response.status_code,
                             "bytes": len(body),
                             "head": body[:240]}
            break
        except Exception as exc:
            result[label] = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
    return JSONResponse(result)


@app.get("/diag")
def diag(request: Request, url: str) -> JSONResponse:
    """Why the region fallback did or did not work for one link."""
    _guard(request)
    info: dict = {}
    pick = roubo._region_fallback(url, info)
    return JSONResponse({"fallback_ok": bool(pick), "diag": info,
                         "play_host": (pick or {}).get("url", "").split("/")[2] if pick else ""})


@app.post("/telegram")
async def telegram_webhook(request: Request, background: BackgroundTasks) -> JSONResponse:
    if not WEBHOOK_SECRET:
        log.warning("refusing webhook: TELEGRAM_WEBHOOK_SECRET is not set")
        raise HTTPException(503, "webhook secret not configured")
    header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(header, WEBHOOK_SECRET):
        raise HTTPException(403, "forbidden")
    try:
        update = await request.json()
    except Exception:
        raise HTTPException(400, "bad update")
    background.add_task(handle_update, update)
    return JSONResponse({"ok": True})
