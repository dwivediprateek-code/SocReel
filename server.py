#!/usr/bin/env python3
"""SocReel: plan, produce, and publish social reels."""

import base64
import email
import hashlib
import html
import json
import logging
import logging.handlers
import os
import random
import re
import secrets
import shutil
import signal
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import formatdate
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import auth
import capabilities
import crypto
import database
import jobs
import object_store
import plans
import presets
import approvals
import attempts

ROOT = Path(__file__).resolve().parent
_VENDOR = ROOT / ".vendor"
if _VENDOR.is_dir():
    _vendor_path = str(_VENDOR)
    if _vendor_path not in sys.path:
        sys.path.insert(0, _vendor_path)
ENV_PATH = ROOT / ".env"
DB_PATH = ROOT / "data.sqlite"
BACKUP_DIR = ROOT / "backups"
LOG_DIR = ROOT / "logs"
CERT_PATH = ROOT / "certs" / "cert.pem"
KEY_PATH = ROOT / "certs" / "key.pem"
MEDIA_DIR = ROOT / "media"
THUMB_DIR = ROOT / "thumbs"
FONT_DIR = ROOT / "fonts"
THUMB_LOCK = threading.Lock()
MAX_THUMB = 2 * 1024 * 1024
IST = ZoneInfo("Asia/Kolkata")
MAX_UPLOAD = 100 * 1024 * 1024
SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    ("Strict-Transport-Security", "max-age=31536000"),
    (
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: https:; media-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; font-src 'self'; object-src 'none'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    ),
)
# Instagram rejects a Story video outside these bounds. A Reel can be longer.
STORY_MIN_SECONDS = 3
STORY_MAX_SECONDS = 60
STORY_MAX_BYTES = 100 * 1024 * 1024
CAPTION_LIMIT = 2200
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".flac"}
MATCH_SONG_LIMIT = 40
SONG_FALLBACK = "random song"
QUEUE_PAUSE_SECONDS = 30
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
OLLAMA_MODEL = "gemma4:12b"
OLLAMA_TIMEOUT = 90
QC_MODEL = "qwen3-vl:8b"
QC_FPS = 2
QC_BAD_SHARE = 0.40
QC_MAX_LOOKS = 24
YUNET_PATH = ROOT / "models" / "face_detection_yunet_2023mar.onnx"
WHISPER_BIN = ROOT / ".vendor" / "whisper" / "whisper-cli"
WHISPER_MODEL = ROOT / "models" / "ggml-small.bin"
WHISPER_BYTES = 487601967
HASH_CLOSE = 8
FACE_MATCH = 0.75
FACE_TRACK = 0.55
SAME_BOX_IOU = 0.5
QC_PROMPT = (
    "This is one frame from a reel that already has a new face. "
    "Mark it bad only when the picture is visibly broken: a melted face, half a face, "
    "a smear across the face, a face that is torn away, or a hard seam through the face. "
    "A normal frame with no person is not bad. A clear single face is not bad. "
    'Reply with JSON only: {"bad": false}'
)
PREPARE_LOCK = threading.Lock()
COMMENT_LOCK = threading.Lock()
IG_MESSAGE_LIMIT = 1000
IG_MESSAGE_WINDOW = timedelta(hours=24)
IG_SYNC_PAUSE = timedelta(minutes=2)
WEEKLY_LOCK = threading.Lock()
_REPLY_FIRST = threading.local()
_FB_RESUME = threading.local()


class ModelGate:
    """One local chat at a time. A waiting reply runs before the next prepare call."""

    def __init__(self):
        self._cond = threading.Condition()
        self._busy = False
        self._replies = 0

    @contextmanager
    def hold(self, reply=False):
        with self._cond:
            if reply:
                self._replies += 1
            while self._busy or (not reply and self._replies):
                self._cond.wait()
            self._busy = True
            if reply:
                self._replies -= 1
        try:
            yield
        finally:
            with self._cond:
                self._busy = False
                self._cond.notify_all()


MODEL_GATE = ModelGate()
COMMENT_THANKS_LIMIT = 5
COMMENT_SCAN_NEWEST = 8
COMMENT_SCAN_OLDER = 16
ANALYTICS_MAX_AGE = timedelta(hours=12)
ANALYTICS_RETRY_AGE = timedelta(minutes=2)
TRANSIENT_MARKERS = (
    "name resolution",
    "temporary failure",
    "temporarily",
    "timed out",
    "timeout",
    "network is unreachable",
    "connection refused",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "internal server error",
    "request processing failed",
    "still processing",
    "rate limit",
    "too many requests",
    "try again",
    "please retry",
)
TOKEN_REFRESH_WINDOW = timedelta(days=10)
TOKEN_REFRESH_LEAD = timedelta(minutes=30)
# A publish failure is retried at 1, 5, 15, 60, then 60 minutes.
PUBLISH_RETRY_DELAYS = (60, 5 * 60, 15 * 60, 60 * 60, 60 * 60)
MAX_PUBLISH_ATTEMPTS = len(PUBLISH_RETRY_DELAYS)
TOKEN_RETRY_DELAYS = (60, 5 * 60, 15 * 60)
TOKEN_RETRY_LIMIT = 24 * 60 * 60
CATCH_UP_MINUTES = int(os.environ.get("POSTER_CATCH_UP_MINUTES", "0") or "0")
WORKER_LEASE = timedelta(hours=2)
_UNSET = object()
LOGGER = logging.getLogger("personal_poster")

SCOPES = ",".join(
    [
        "business_management",
        "pages_show_list",
        "pages_read_engagement",
        "pages_read_user_content",
        "pages_manage_posts",
        "pages_manage_engagement",
        "instagram_basic",
        "instagram_content_publish",
        "instagram_manage_comments",
        "instagram_manage_engagement",
        "instagram_manage_insights",
        "instagram_manage_messages",
        "pages_manage_metadata",
    ]
)

WAKE = threading.Event()
STOP = threading.Event()


def load_env(path):
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    required = ["META_APP_ID", "META_APP_SECRET", "META_REDIRECT_URI", "META_GRAPH_VERSION"]
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise SystemExit(f"Missing {', '.join(missing)} in {path}")
    return values


ENV = load_env(ENV_PATH)
auth.configure(ENV)
database.configure(ENV)
crypto.configure(ENV)
object_store.configure(ENV)
PUBLISH_JOBS = str(os.environ.get("SOCREEL_PUBLISH_JOBS") or ENV.get("SOCREEL_PUBLISH_JOBS") or "").strip().lower() in {"1", "true", "on", "yes"}


def scrub(text):
    cleaned = re.sub(r"(access_token=)[^&\s\"']+", r"\1[redacted]", str(text))
    cleaned = re.sub(r"(refresh_token=)[^&\s\"']+", r"\1[redacted]", cleaned)
    cleaned = re.sub(r"(client_secret=)[^&\s\"']+", r"\1[redacted]", cleaned)
    cleaned = re.sub(r"\bEAA[A-Za-z0-9]+", "[redacted]", cleaned)
    cleaned = re.sub(r"\bya29\.[A-Za-z0-9_\-]+", "[redacted]", cleaned)
    return cleaned[:500]


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def expiry_iso(seconds):
    if not seconds:
        return None
    moment = datetime.now(timezone.utc) + timedelta(seconds=int(seconds))
    return moment.replace(microsecond=0).isoformat()


def parse_iso(value):
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def format_ist(value):
    moment = parse_iso(value)
    if moment is None:
        return ""
    return moment.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


def utc_now(value=None):
    if value is not None:
        return value
    return datetime.now(timezone.utc)


def retry_delay(attempts, delays=PUBLISH_RETRY_DELAYS):
    index = max(1, int(attempts or 1)) - 1
    index = min(index, len(delays) - 1)
    return timedelta(seconds=delays[index])


def classify_error(message):
    """Transient failures heal on their own. Everything else needs a person."""
    text = " ".join(str(message or "").lower().split())
    if not text:
        return "transient"
    if any(marker in text for marker in TRANSIENT_MARKERS):
        return "transient"
    if re.search(r"\b(429|500|502|503|504)\b", text):
        return "transient"
    return "permanent"


UNCERTAIN_MARKERS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "internal server error",
    "request processing failed",
    "still processing",
)


def uncertain_error(message):
    """True when a request may have reached the platform before it failed."""
    text = " ".join(str(message or "").lower().split())
    return any(marker in text for marker in UNCERTAIN_MARKERS)


def refresh_backoff(attempts):
    index = max(1, int(attempts or 1)) - 1
    index = min(index, len(TOKEN_RETRY_DELAYS) - 1)
    return timedelta(seconds=TOKEN_RETRY_DELAYS[index])


def parse_ist_local(value):
    """datetime-local has no zone. The composer asks for India time."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        raise ValueError("Use the date picker without a timezone suffix.")
    return moment.replace(tzinfo=IST).astimezone(timezone.utc).replace(microsecond=0).isoformat()


def ist_input_value(value):
    moment = parse_iso(value)
    if moment is None:
        return ""
    return moment.astimezone(IST).strftime("%Y-%m-%dT%H:%M")


def public_base():
    return (ENV.get("META_PUBLIC_BASE_URL") or "").rstrip("/")


def reachable_https(url):
    if not url or not url.startswith("https://"):
        return False
    host = (urlparse(url).hostname or "").lower()
    return host not in {"localhost", "127.0.0.1", "::1"}


def media_kind_for(filename):
    extension = Path(filename or "").suffix.lower()
    if extension in IMAGE_EXTENSIONS:
        return "image"
    if extension in VIDEO_EXTENSIONS:
        return "video"
    return None


def instagram_image_url(public_image_url, media_path, media_kind):
    if reachable_https(public_image_url):
        return public_image_url
    base = public_base()
    if media_kind == "image" and media_path and reachable_https(base):
        return f"{base}/media/{quote(Path(media_path).name)}"
    return None


def combined_text(hook, caption):
    hook = (hook or "").strip()
    caption = (caption or "").strip()
    if hook and caption:
        return hook + "\n" + caption
    return hook or caption


def validate_compose(caption, networks, media_kind, public_image_url, has_instagram, publish_at, hook="", media_size=None, media_details=None):
    errors = []
    text = combined_text(hook, caption)
    networks = list(networks or [])
    if not networks:
        errors.append("Choose Facebook, Instagram, or both.")
    if len(text) > capabilities.caption_limit_for(networks, CAPTION_LIMIT):
        limit = capabilities.caption_limit_for(networks, CAPTION_LIMIT)
        errors.append(f"Caption is longer than {limit} characters.")
    if public_image_url and not reachable_https(public_image_url):
        errors.append("The image URL has to be a public https address. localhost is not visible to Meta.")
    if media_kind == "video" and public_image_url:
        errors.append("Use a video file or an image URL, not both.")
    if not text and not media_kind and not public_image_url:
        errors.append("Write a caption or attach a photo or video.")
    image_url_available = bool(
        instagram_image_url(
            public_image_url,
            "photo.jpg" if media_kind == "image" else None,
            media_kind,
        )
    )
    duration_seconds = None
    if media_details and media_details.get("duration_ms"):
        duration_seconds = float(media_details["duration_ms"]) / 1000
    for network in networks:
        errors.extend(
            capabilities.reasons(
                network,
                media_kind,
                public_image_url=public_image_url,
                image_url_available=image_url_available,
                connected=bool(has_instagram),
            )
        )
        errors.extend(
            capabilities.media_reasons(
                network, media_kind, size_bytes=media_size,
                duration_seconds=duration_seconds,
            )
        )
    scheduled = parse_iso(publish_at)
    if scheduled is not None and scheduled < datetime.now(timezone.utc) - timedelta(minutes=1):
        errors.append("That time is already in the past.")
    return errors


def validate_draft(caption, media_kind, public_image_url, hook=""):
    text = combined_text(hook, caption)
    if len(text) > CAPTION_LIMIT:
        return [f"Caption is longer than {CAPTION_LIMIT} characters."]
    if public_image_url and not reachable_https(public_image_url):
        return ["The image URL has to be a public https address. localhost is not visible to Meta."]
    if not text and not media_kind and not public_image_url:
        return ["Add a caption, a photo, or a video before saving a draft."]
    return []


def graph_error_message(raw):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return scrub(raw)
    if isinstance(payload, dict) and payload.get("debug_info"):
        return scrub(payload["debug_info"].get("message") or "Upload failed")
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return scrub(payload["error"].get("message") or "Meta returned an error")
    return scrub(raw)


def read_response(response):
    raw = response.read().decode(errors="replace")
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(scrub(raw)) from None
    if isinstance(body, dict) and body.get("debug_info") and not body.get("success", True):
        raise RuntimeError(graph_error_message(raw))
    if isinstance(body, dict) and "error" in body:
        raise RuntimeError(graph_error_message(raw))
    return body


def open_request(request):
    try:
        with urlopen(request, timeout=120) as response:
            return read_response(response)
    except HTTPError as error:
        raise RuntimeError(graph_error_message(error.read().decode(errors="replace"))) from None
    except URLError as error:
        raise RuntimeError(scrub(error.reason)) from None


def _open_limited(request, timeout):
    try:
        with urlopen(request, timeout=timeout) as response:
            return read_response(response)
    except HTTPError as error:
        raise RuntimeError(graph_error_message(error.read().decode(errors="replace"))) from None
    except URLError as error:
        raise RuntimeError(scrub(error.reason)) from None


def graph(path, params, timeout=120):
    query = urlencode(params)
    url = f"https://graph.facebook.com/{ENV['META_GRAPH_VERSION']}/{path}?{query}"
    request = Request(url, method="GET")
    if timeout == 120:
        return open_request(request)
    return _open_limited(request, timeout)


def graph_post(path, token, fields, timeout=120):
    payload = dict(fields)
    payload["access_token"] = token
    body = urlencode(payload).encode()
    url = f"https://graph.facebook.com/{ENV['META_GRAPH_VERSION']}/{path}"
    request = Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if timeout == 120:
        return open_request(request)
    return _open_limited(request, timeout)


def graph_multipart(path, token, fields, file_field, filename, content_type, data):
    boundary = "----PersonalPoster" + secrets.token_hex(8)
    chunks = []
    form = dict(fields)
    form["access_token"] = token
    for name, value in form.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
        )
    chunks.append(
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        + data
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    url = f"https://graph.facebook.com/{ENV['META_GRAPH_VERSION']}/{path}"
    request = Request(
        url,
        data=b"".join(chunks),
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return open_request(request)


def upload_bytes(url, token, file_path):
    """Reels upload uses Authorization: OAuth, not Bearer, on rupload.facebook.com."""
    data = Path(file_path).read_bytes()
    request = Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"OAuth {token}",
            "offset": "0",
            "file_size": str(len(data)),
            "Content-Type": "application/octet-stream",
        },
    )
    body = open_request(request)
    if isinstance(body, dict) and body.get("success") is False:
        raise RuntimeError(scrub(body.get("message") or "Upload failed"))
    return body


def ensure_column(connection, table, name, definition):
    """Add a column when an older database is missing it."""
    return database.ensure_column(connection, table, name, definition)


def relax_single_row(connection, table):
    """Drop a legacy CHECK (id = 1) limit without losing rows or columns."""
    return database.relax_single_row(connection, table)


def init_schema(connection):
    """Apply all known schema migrations to this connection."""
    return database.migrate_schema(connection)


def initialize_database(connection):
    """Create or migrate the schema once per database file."""
    return database.migrate_schema(connection)


def connect_db():
    """Open the configured SQLite database through the migration layer."""
    return database.connect(DB_PATH)


@contextmanager
def db_session():
    connection = connect_db()
    try:
        yield connection
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def load_connection(db, account_id=None):
    if account_id is None:
        account_id = selected_account_id(db)
    if account_id is None:
        return None
    row = db.execute("SELECT * FROM connection WHERE id = ?", (account_id,)).fetchone()
    scope = current_workspace_id()
    if row is not None and scope is not None and int(row["workspace_id"] or 1) != int(scope):
        return None
    return decrypt_connection_row(row)


def decrypt_connection_row(row):
    """Return a mutable copy with token columns decrypted."""
    if row is None:
        return None
    data = row if isinstance(row, dict) else dict(row)
    data = dict(data)
    for field in ("page_token", "user_token", "refresh_token"):
        if field in data:
            data[field] = crypto.decrypt(data[field])
    return data


def decrypt_pending_login(row):
    if row is None:
        return None
    data = row if isinstance(row, dict) else dict(row)
    data = dict(data)
    if "user_token" in data:
        data["user_token"] = crypto.decrypt(data["user_token"])
    if "pages_json" in data:
        data["pages_json"] = crypto.decrypt(data["pages_json"])
    return data


def row_value(row, key, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        if key in row.keys():
            value = row[key]
            return default if value is None else value
    except (AttributeError, IndexError, TypeError):
        return default
    return default


def login_group(row):
    """One Facebook person. Rows saved before a person id existed share the original group."""
    text = str(row_value(row, "fb_user_id", "") or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", text):
        return "original"
    return text


EXTERNAL_PLATFORMS = frozenset({"youtube", "linkedin", "x"})
LOGIN_APPS = {
    "youtube": {
        "label": "YouTube",
        "keys": ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "redirect_key": "GOOGLE_REDIRECT_URI",
        "redirect_default": "https://localhost:8000/auth/youtube/callback",
        "scope": (
            "openid https://www.googleapis.com/auth/youtube.readonly "
            "https://www.googleapis.com/auth/youtube.upload "
            "https://www.googleapis.com/auth/yt-analytics.readonly"
        ),
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "extra": {"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
        "state_cookie": "yt_state",
        "add": "Add a YouTube channel",
        "connect": "Connect a YouTube channel",
    },
    "linkedin": {
        "label": "LinkedIn",
        "keys": ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET"),
        "redirect_key": "LINKEDIN_REDIRECT_URI",
        "redirect_default": "https://localhost:8000/auth/linkedin/callback",
        "scope": "openid profile email",
        "auth_url": "https://www.linkedin.com/oauth/v2/authorization",
        "token_url": "https://www.linkedin.com/oauth/v2/accessToken",
        "extra": {},
        "state_cookie": "li_state",
        "add": "Add a LinkedIn account",
        "connect": "Connect a LinkedIn account",
    },
    "x": {
        "label": "X",
        "keys": ("X_CLIENT_ID", "X_CLIENT_SECRET"),
        "redirect_key": "X_REDIRECT_URI",
        "redirect_default": "https://localhost:8000/auth/x/callback",
        "scope": "tweet.read users.read offline.access",
        "auth_url": "https://twitter.com/i/oauth2/authorize",
        "token_url": "https://api.twitter.com/2/oauth2/token",
        "extra": {},
        "state_cookie": "x_state",
        "verifier_cookie": "x_verifier",
        "basic": True,
        "add": "Add an X account",
        "connect": "Connect an X account",
    },
}
PLATFORM_LABELS = {"facebook": "Facebook", "instagram": "Instagram", "youtube": "YouTube", "threads": "Threads", "linkedin": "LinkedIn", "x": "X"}


def account_platform(row):
    """A row saved before this column existed is a Facebook Page."""
    text = str(row_value(row, "platform", "") or "").strip().lower()
    if text in EXTERNAL_PLATFORMS:
        return text
    return "facebook"


def platform_label(platform):
    return PLATFORM_LABELS.get(platform, "Facebook")


NETWORK_CHOICES = ("all", "instagram", "facebook", "youtube", "threads")
NETWORK_LABELS = {
    "all": "All",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "youtube": "YouTube",
    "threads": "Threads",
}


def clean_network(value):
    text = str(value or "").strip().lower()
    if text in NETWORK_CHOICES:
        return text
    return "all"


def account_handle(row):
    """Instagram username, or a YouTube custom URL, compared without case or @."""
    return " ".join(str(row_value(row, "ig_username", "") or "").split()).lstrip("@").casefold()


def display_handle(row):
    return " ".join(str(row_value(row, "ig_username", "") or "").split()).lstrip("@")


def matching_creator(rows, channel):
    """The Facebook Page whose Instagram username equals this channel's handle."""
    if account_platform(channel) != "youtube":
        return None
    handle = account_handle(channel)
    if not handle:
        return None
    for row in rows or []:
        if account_platform(row) == "facebook" and account_handle(row) == handle:
            return row
    return None


def creator_channel(rows, creator):
    handle = account_handle(creator)
    if not handle or account_platform(creator) != "facebook":
        return None
    for row in rows or []:
        if account_platform(row) != "youtube":
            continue
        if int(row_value(row, "active", 1) or 0) != 1:
            continue
        if account_handle(row) == handle:
            return row
    return None


def resolve_creator(db):
    """The Facebook Page on screen, and the row the menu last stored.

    A YouTube channel belongs to the Page whose Instagram username matches the
    channel handle. LinkedIn, X, and an unmatched channel have no creator.
    """
    opened = load_connection(db)
    if opened is None:
        return None, None
    if account_platform(opened) == "facebook":
        return opened, opened
    if account_platform(opened) != "youtube":
        return None, opened
    creator = matching_creator(list_accounts(db, active_only=True), opened)
    if creator is None:
        return None, opened
    return creator, opened


def remember_creator(db, creator, opened):
    """Keep the menu on the Facebook Page when a matching channel was opened."""
    if creator is None or opened is None:
        return False
    if int(row_value(creator, "id", 0) or 0) == int(row_value(opened, "id", 0) or 0):
        return False
    if account_platform(opened) != "youtube":
        return False
    state_set(db, "account_id", str(int(creator["id"])))
    return True


def query_network(query):
    query = query or {}
    if "network" not in query:
        return ""
    return clean_network((query.get("network") or [""])[0])


def posted_network(fields):
    raw = ((fields or {}).get("network") or [""])[0].strip().lower()
    if raw in NETWORK_CHOICES:
        return raw
    return ""


def hidden_network(network):
    if network in NETWORK_CHOICES:
        return f'<input type="hidden" name="network" value="{network}">'
    return ""


def home_after(fields):
    raw = posted_network(fields)
    if raw:
        return "/?network=" + raw
    return "/"


def adopted_location(page, query):
    query = query or {}
    if "network" in query:
        network = clean_network((query.get("network") or [""])[0])
    else:
        network = "youtube"
    if page == "home":
        return "/?network=" + network
    post_id = (query.get("post") or [""])[0]
    return schedule_href(
        post_id if str(post_id).isdigit() else None,
        month=(query.get("view") or [""])[0] == "month",
        network=network,
    )


def token_checked_key(group):
    return f"token_checked_on:{group}"


def token_notice_key(group):
    return f"token_notice:{group}"


def adopt_legacy_token_check(db):
    """A check already stored for today stays on the original login."""
    today = datetime.now(IST).date().isoformat()
    if state_get(db, "token_checked_on") != today:
        return
    if state_get(db, token_checked_key("original")) == today:
        return
    state_set(db, token_checked_key("original"), today)
    legacy = state_get(db, "token_notice") or ""
    if legacy and not state_get(db, token_notice_key("original")):
        state_set(db, token_notice_key("original"), legacy)


def set_login_notice(db, group, text):
    stored = text or ""
    state_set(db, token_notice_key(group), stored)
    if group == "original":
        state_set(db, "token_notice", stored)


def login_notice(db, row):
    group = login_group(row)
    notice = state_get(db, token_notice_key(group)) or ""
    if notice:
        return notice
    if group == "original":
        return state_get(db, "token_notice") or ""
    return ""


def save_connection(db, page, user_token, user_expiry, activate=True, fb_user_id="", fb_user_name=""):
    """Save one Page from this login. The token stays on this Page. The id follows the Page."""
    instagram = page.get("instagram_business_account") or {}
    moment = now_iso()
    if activate:
        db.execute("DELETE FROM pending_login")
    existing = db.execute(
        "SELECT id, fb_user_id, fb_user_name, workspace_id FROM connection WHERE page_id = ?",
        (str(page["id"]),),
    ).fetchone()
    scope = current_workspace_id()
    if existing is not None and scope is not None and int(existing["workspace_id"] or 1) != int(scope):
        raise RuntimeError("That Page belongs to another workspace.")
    workspace_id = int(existing["workspace_id"] or 1) if existing is not None else int(scope or 1)
    if str(fb_user_id or "").strip():
        stored_id = str(fb_user_id).strip()
        stored_name = " ".join(str(fb_user_name or "").split())[:80]
    elif existing is not None:
        stored_id = existing["fb_user_id"] or ""
        stored_name = existing["fb_user_name"] or ""
    else:
        stored_id = ""
        stored_name = ""
    page_name = page.get("name") or ""
    page_token = crypto.encrypt(page.get("access_token") or "")
    user_token = crypto.encrypt(user_token)
    ig_user_id = instagram.get("id")
    ig_username = instagram.get("username")
    if existing:
        account_id = existing["id"]
        active_sql = ", active = 1" if activate else ""
        db.execute(
            f"""
            UPDATE connection SET
                page_name = ?, page_token = ?, ig_user_id = ?, ig_username = ?,
                user_token = ?, user_token_expires_at = ?, updated_at = ?,
                fb_user_id = ?, fb_user_name = ?,
                next_refresh_at = NULL, refresh_attempts = 0{active_sql}
            WHERE id = ?
            """,
            (
                page_name, page_token, ig_user_id, ig_username,
                user_token, user_expiry, moment, stored_id, stored_name, account_id,
            ),
        )
    else:
        cursor = db.execute(
            """
            INSERT INTO connection (
                page_id, page_name, page_token, ig_user_id, ig_username,
                user_token, user_token_expires_at, updated_at, active,
                fb_user_id, fb_user_name, workspace_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(page["id"]), page_name, page_token, ig_user_id, ig_username,
                user_token, user_expiry, moment, 1 if activate else 0, stored_id, stored_name,
                workspace_id,
            ),
        )
        account_id = cursor.lastrowid
    if state_get(db, "legacy_account") is None:
        state_set(db, "legacy_account", str(account_id))
    if state_get(db, "account_id") is None:
        state_set(db, "account_id", str(account_id))
    db.commit()
    return account_id


def encrypt_existing_tokens(db, check_only=False):
    """Encrypt provider tokens that are still plaintext. Idempotent."""
    counts = {"connection": 0, "pending_login": 0, "pending_youtube": 0}
    rows = db.execute(
        "SELECT id, page_token, user_token, refresh_token FROM connection"
    ).fetchall()
    for row in rows:
        updates = {}
        for field in ("page_token", "user_token", "refresh_token"):
            value = row[field]
            if value and not crypto.is_encrypted(value):
                updates[field] = crypto.encrypt(value)
        if not updates:
            continue
        if not check_only:
            assignments = ", ".join(f"{field} = ?" for field in updates)
            db.execute(
                f"UPDATE connection SET {assignments} WHERE id = ?",
                (*updates.values(), int(row["id"])),
            )
        counts["connection"] += 1
    pending = db.execute(
        "SELECT id, user_token, pages_json FROM pending_login WHERE id = 1"
    ).fetchone()
    if pending is not None:
        updates = {}
        for field in ("user_token", "pages_json"):
            value = pending[field]
            if value and not crypto.is_encrypted(value):
                updates[field] = crypto.encrypt(value)
        if updates and not check_only:
            assignments = ", ".join(f"{field} = ?" for field in updates)
            db.execute(
                f"UPDATE pending_login SET {assignments} WHERE id = 1",
                tuple(updates.values()),
            )
        if updates:
            counts["pending_login"] = 1
    raw = state_get(db, PENDING_YOUTUBE)
    if raw and not crypto.is_encrypted(raw):
        if not check_only:
            state_set(db, PENDING_YOUTUBE, crypto.encrypt(raw))
        counts["pending_youtube"] = 1
    if not check_only:
        db.commit()
    return counts


def stored_tokens_plaintext(db):
    """Count token-bearing values that are still not encrypted."""
    plain = 0
    for row in db.execute("SELECT page_token, user_token, refresh_token FROM connection"):
        plain += sum(1 for value in row if value and not crypto.is_encrypted(value))
    pending = db.execute(
        "SELECT user_token, pages_json FROM pending_login WHERE id = 1"
    ).fetchone()
    if pending is not None:
        plain += sum(1 for value in pending if value and not crypto.is_encrypted(value))
    raw = state_get(db, PENDING_YOUTUBE)
    if raw and not crypto.is_encrypted(raw):
        plain += 1
    return plain


def fetch_pages(user_token):
    payload = graph(
        "me/accounts",
        {
            "fields": "id,name,access_token,instagram_business_account{id,username}",
            "access_token": user_token,
            "limit": "100",
        },
    )
    return payload.get("data") or []


def fetch_facebook_user(user_token):
    """The Facebook person's id and name. The id is stored and is not shown."""
    payload = graph("me", {"fields": "id,name", "access_token": user_token})
    user_id = str(payload.get("id") or "").strip()
    name = " ".join(str(payload.get("name") or "").split())[:80]
    if not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", user_id):
        raise RuntimeError("Meta did not name this Facebook login.")
    return user_id, name


def pages_for_login(rows, pages, group):
    """Pages this login may tick. Another login's Pages stay out of the list."""
    shown = []
    for page in pages or []:
        owner = None
        for row in rows or []:
            if str(row_value(row, "page_id", "")) == str(page.get("id")):
                owner = row
                break
        if owner is not None and login_group(owner) not in {group, "original"}:
            continue
        shown.append(page)
    return shown


def prechecked_page_ids(rows, shown, group):
    shown_ids = {str(page.get("id")) for page in shown}
    owned = [row for row in rows or [] if login_group(row) == group]
    if not owned:
        return shown_ids
    ticked = set()
    for row in owned:
        if int(row_value(row, "active", 1) or 0) != 1:
            continue
        page_id = str(row_value(row, "page_id", ""))
        if page_id in shown_ids:
            ticked.add(page_id)
    return ticked


def login_needs_choice(rows, shown, group):
    """A checkbox list is only for a Page this login does not already own."""
    owned = {
        str(row_value(row, "page_id", ""))
        for row in rows or []
        if login_group(row) == group
    }
    return any(str(page.get("id")) not in owned for page in shown or [])


def state_get(db, key):
    row = db.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def state_set(db, key, value):
    db.execute(
        """
        INSERT INTO app_state (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )
    db.commit()


ACCOUNT_KEYS = frozenset({
    "slots",
    "reel_inbox",
    "music_dir",
    "music_volume",
    "video_volume",
    "music_next",
    "music_mode",
    "music_mix",
    "caption_prompt",
    "prepare_status",
    "planner_notice",
    "comment_thanks",
    "comment_likes",
    "comment_notice",
    "comment_like_notice",
    "ig_message_notice",
    "ig_message_sync_at",
    "ig_message_watch",
    "comment_scan",
    "reply_tone",
    "weekly_note",
    "weekly_note_on",
    "qc_duplicate",
    "qc_face",
    "qc_quiet",
    "qc_caption",
    "prepare_networks",
})
QC_CHECKS = (
    ("qc_duplicate", "Duplicate reel"),
    ("qc_face", "One face"),
    ("qc_quiet", "Quiet edges"),
    ("qc_caption", "Caption match"),
)
_ACCOUNT_BAR = threading.local()
_REQUEST_SCOPE = threading.local()
THEME_COOKIE = "socreeel_theme"
THEMES = {"light", "dark"}
DEFAULT_THEME = str(ENV.get("SOCREEL_THEME") or "light").strip().lower()
if DEFAULT_THEME not in THEMES:
    DEFAULT_THEME = "light"


def set_request_theme(theme=None, path=""):
    _REQUEST_SCOPE.theme = str(theme or DEFAULT_THEME).strip().lower()
    if _REQUEST_SCOPE.theme not in THEMES:
        _REQUEST_SCOPE.theme = DEFAULT_THEME
    _REQUEST_SCOPE.path = str(path or "")


def current_theme():
    theme = getattr(_REQUEST_SCOPE, "theme", DEFAULT_THEME)
    return theme if theme in THEMES else DEFAULT_THEME


def current_path():
    return getattr(_REQUEST_SCOPE, "path", "")


def set_request_scope(workspace_id=None, account_id=None, role=None):
    _REQUEST_SCOPE.workspace_id = int(workspace_id) if workspace_id is not None else None
    _REQUEST_SCOPE.account_id = int(account_id) if account_id is not None else None
    _REQUEST_SCOPE.role = str(role) if role else None


def clear_request_scope():
    _REQUEST_SCOPE.workspace_id = None
    _REQUEST_SCOPE.account_id = None
    _REQUEST_SCOPE.role = None
    _REQUEST_SCOPE.theme = None
    _REQUEST_SCOPE.path = ""


def current_workspace_id():
    return getattr(_REQUEST_SCOPE, "workspace_id", None)


def current_account_id():
    return getattr(_REQUEST_SCOPE, "account_id", None)


def current_role():
    return getattr(_REQUEST_SCOPE, "role", None)


def list_accounts(db, active_only=True, workspace_id=_UNSET):
    scope = current_workspace_id() if workspace_id is _UNSET else workspace_id
    clauses = []
    values = []
    if active_only:
        clauses.append("COALESCE(active, 1) = 1")
    if scope is not None:
        clauses.append("workspace_id = ?")
        values.append(int(scope))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        "SELECT * FROM connection" + where + " ORDER BY id", tuple(values)
    ).fetchall()
    return [decrypt_connection_row(row) for row in rows]


def list_campaigns(db, workspace_id=None, account_id=None):
    scope = current_workspace_id() if workspace_id is None else workspace_id
    clauses = []
    values = []
    if scope is not None:
        clauses.append("workspace_id = ?")
        values.append(int(scope))
    if account_id is not None:
        clauses.append("account_id = ?")
        values.append(int(account_id))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return db.execute(
        "SELECT * FROM campaign" + where + " ORDER BY name, id", tuple(values)
    ).fetchall()


def campaign_color(raw):
    value = str(raw or "").strip()
    return value if re.fullmatch(r"#[0-9A-Fa-f]{6}", value) else "#7C6CF0"


def campaign_date(raw):
    text = str(raw or "").strip()
    return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else ""


def create_campaign(db, workspace_id, name, color="#7C6CF0", start_date="", end_date="", account_id=None):
    clean = " ".join(str(name or "").split())[:80]
    if not clean:
        raise ValueError("Give the campaign a name.")
    moment = now_iso()
    cursor = db.execute(
        """
        INSERT INTO campaign (workspace_id, account_id, name, color, start_date, end_date, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (int(workspace_id or 1), int(account_id) if account_id is not None else selected_account_id(db), clean, campaign_color(color), campaign_date(start_date), campaign_date(end_date), moment, moment),
    )
    db.commit()
    return cursor.lastrowid


def delete_campaign(db, campaign_id, workspace_id, account_id=None):
    row = db.execute(
        "SELECT id FROM campaign WHERE id = ? AND workspace_id = ?"
        + (" AND (account_id IS NULL OR account_id = ?)" if account_id is not None else ""),
        (int(campaign_id), int(workspace_id), *( [int(account_id)] if account_id is not None else [] )),
    ).fetchone()
    if row is None:
        return False
    db.execute("UPDATE post SET campaign_id = NULL WHERE campaign_id = ?", (int(campaign_id),))
    db.execute("DELETE FROM campaign WHERE id = ?", (int(campaign_id),))
    db.commit()
    return True


def assign_campaign(db, post_id, campaign_id, workspace_id):
    post = db.execute(
        "SELECT id FROM post WHERE id = ? AND workspace_id = ?",
        (int(post_id), int(workspace_id)),
    ).fetchone()
    if post is None:
        return False
    chosen = None
    if str(campaign_id or "").isdigit():
        chosen = db.execute(
            "SELECT id, account_id FROM campaign WHERE id = ? AND workspace_id = ?",
            (int(campaign_id), int(workspace_id)),
        ).fetchone()
        if chosen is None:
            return False
        post_account = db.execute(
            "SELECT account_id FROM post WHERE id = ?", (int(post_id),)
        ).fetchone()
        if post_account is not None and chosen["account_id"] is not None and int(chosen["account_id"]) != int(post_account["account_id"] or 1):
            return False
    db.execute(
        "UPDATE post SET campaign_id = ?, updated_at = ? WHERE id = ?",
        (int(chosen["id"]) if chosen else None, now_iso(), int(post_id)),
    )
    db.commit()
    return True


def legacy_account_id(db):
    raw = state_get(db, "legacy_account")
    if raw and str(raw).isdigit():
        return int(raw)
    return None


def selected_account_id(db):
    scope = current_workspace_id()
    preferred = current_account_id()
    if preferred is not None:
        row = db.execute(
            "SELECT id, workspace_id FROM connection WHERE id = ? AND COALESCE(active, 1) = 1",
            (preferred,),
        ).fetchone()
        if row is not None and (scope is None or int(row["workspace_id"] or 1) == int(scope)):
            return row["id"]
    raw = state_get(db, "account_id")
    if raw and str(raw).isdigit():
        row = db.execute(
            "SELECT id, workspace_id FROM connection WHERE id = ? AND COALESCE(active, 1) = 1",
            (int(raw),),
        ).fetchone()
        if row is not None and (scope is None or int(row["workspace_id"] or 1) == int(scope)):
            return row["id"]
    if scope is None:
        first = db.execute(
            "SELECT id FROM connection WHERE COALESCE(active, 1) = 1 ORDER BY id LIMIT 1"
        ).fetchone()
    else:
        first = db.execute(
            "SELECT id FROM connection WHERE workspace_id = ? AND COALESCE(active, 1) = 1 ORDER BY id LIMIT 1",
            (int(scope),),
        ).fetchone()
    return first["id"] if first else None


def scoped_state_key(account_id, key):
    return f"acct:{int(account_id)}:{key}"


def mirrors_bare_settings(db, account_id):
    """The first saved account still reads and writes the original setting keys."""
    if account_id is None:
        return True
    legacy = legacy_account_id(db)
    if legacy is None:
        return int(account_id) == 1
    return int(account_id) == legacy


def read_setting(db, key, account_id=None):
    if account_id is None or key not in ACCOUNT_KEYS:
        return state_get(db, key)
    # The first account keeps the original keys, so a direct state_set still applies.
    if mirrors_bare_settings(db, account_id):
        bare = state_get(db, key)
        if bare is not None:
            return bare
    return state_get(db, scoped_state_key(account_id, key))


def write_setting(db, key, value, account_id=None):
    if account_id is None or key not in ACCOUNT_KEYS:
        state_set(db, key, value)
        return
    state_set(db, scoped_state_key(account_id, key), value)
    if mirrors_bare_settings(db, account_id):
        state_set(db, key, value)


def bind_account_bar(accounts, selected_id):
    copied = []
    for row in accounts or []:
        if isinstance(row, dict):
            copied.append(dict(row))
        else:
            copied.append({key: row[key] for key in row.keys()})
    _ACCOUNT_BAR.accounts = copied
    _ACCOUNT_BAR.selected_id = selected_id


def clear_account_bar():
    _ACCOUNT_BAR.accounts = None
    _ACCOUNT_BAR.selected_id = None
    _ACCOUNT_BAR.authenticated = False
    _ACCOUNT_BAR.workspaces = None
    _ACCOUNT_BAR.workspace_id = None


def bind_request_accounts():
    try:
        with db_session() as db:
            bind_account_bar(list_accounts(db, active_only=True), selected_account_id(db))
    except Exception:
        clear_account_bar()


def account_label(row, show_person=False):
    platform = account_platform(row)
    name = (row.get("page_name") if isinstance(row, dict) else row["page_name"]) or "Page"
    username = (row.get("ig_username") if isinstance(row, dict) else row["ig_username"]) or ""
    if platform == "youtube":
        return f"{name} · YouTube"
    if platform == "linkedin":
        return f"{name} · LinkedIn"
    if platform == "x":
        return f"@{username} · X" if username else f"{name} · X"
    label = f"{name} · @{username}" if username else name
    if show_person:
        person = " ".join(str(row_value(row, "fb_user_name", "") or "").split())
        if person:
            label = f"{label} · {person}"
    return label


def auth_account_html():
    if not auth.enabled() or not getattr(_ACCOUNT_BAR, "authenticated", False):
        return ""
    return (
        '<a class="auth-account" href="/settings/workspaces">Workspaces</a>'
        '<a class="auth-account" href="/settings/plan">Plan</a>'
        '<a class="auth-account" href="/settings/brand">Brand</a>'
        '<a class="auth-account" href="/reports">Reports</a>'
        '<a class="auth-account" href="/settings/activity">Activity</a>'
        '<a class="auth-account" href="/settings/account">Account</a>'
    )


def auth_logout_html():
    if not auth.enabled() or not getattr(_ACCOUNT_BAR, "authenticated", False):
        return ""
    return '<form class="auth-out" method="post" action="/logout"><button type="submit">Sign out</button></form>'


def current_avatar_initial():
    accounts = getattr(_ACCOUNT_BAR, "accounts", None) or []
    selected = getattr(_ACCOUNT_BAR, "selected_id", None)
    for row in accounts:
        if selected is not None and int(row.get("id", 0) or 0) == int(selected):
            name = str(row.get("page_name") or "").strip()
            if name:
                return html.escape(name[:1].upper())
    workspaces = getattr(_ACCOUNT_BAR, "workspaces", None) or []
    current = getattr(_ACCOUNT_BAR, "workspace_id", None)
    for item in workspaces:
        if current is not None and int(item.get("id", 0) or 0) == int(current):
            name = str(item.get("name") or "").strip()
            if name:
                return html.escape(name[:1].upper())
    return "S"


def avatar_menu_html():
    if not auth.enabled() or not getattr(_ACCOUNT_BAR, "authenticated", False):
        return ""
    initial = current_avatar_initial()
    return (
        '<details class="avatar-menu">'
        f'<summary class="avatar-summary" aria-label="Account menu"><span class="avatar">{initial}</span></summary>'
        '<div class="avatar-pop">'
        '<a href="/settings/account">Account settings</a>'
        '<a href="/settings/workspaces">Workspaces</a>'
        '<a href="/settings/plan">Plan &amp; usage</a>'
        '<a href="/settings/brand">Brand</a>'
        '<a href="/reports">Reports</a>'
        '<a href="/settings/activity">Activity</a>'
        '<form method="post" action="/logout"><button type="submit">Sign out</button></form>'
        '</div></details>'
    )


def notifications_html():
    return (
        '<a class="icon-btn" href="/queue?status=failed" title="Needs attention" aria-label="Needs attention">'
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">'
        '<path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.5 21a2 2 0 0 0 3 0"/>'
        '</svg></a>'
    )


def rail_plan_html():
    if not auth.enabled():
        return ""
    try:
        with db_session() as db:
            key = plans.workspace_plan(db, current_workspace_id() or 1)
            spec = plans.plan_spec(key)
        return (
            '<a class="rail-plan" href="/settings/plan">'
            f'<b>{html.escape(spec["label"])} plan</b>'
            '<span>Private beta · usage and billing</span>'
            '</a>'
        )
    except Exception:
        return ""


def workspace_switch_html():
    workspaces = getattr(_ACCOUNT_BAR, "workspaces", None) or []
    if not auth.enabled() or len(workspaces) < 2:
        return ""
    current = getattr(_ACCOUNT_BAR, "workspace_id", None)
    options = "".join(
        f'<option value="{int(item["id"])}"{" selected" if int(item["id"]) == int(current or 0) else ""}>'
        f'{html.escape(item["name"])}</option>'
        for item in workspaces
    )
    return (
        '<form class="ws-pick" method="post" action="/settings/workspaces/switch">'
        '<select name="workspace_id" aria-label="Workspace" onchange="this.form.submit()">'
        + options
        + "</select></form>"
    )


def account_switch_html(title):
    accounts = getattr(_ACCOUNT_BAR, "accounts", None) or []
    if not accounts:
        return ""
    if title in {"Create post", "Compose"}:
        nxt = "/schedule"
    elif title in {"Planning", "Schedule"}:
        nxt = "/schedule"
    elif title == "Connections":
        nxt = "/connections"
    else:
        nxt = "/"
    selected = getattr(_ACCOUNT_BAR, "selected_id", None)
    facebook_rows = [row for row in accounts if account_platform(row) == "facebook"]
    if not facebook_rows:
        return ""
    show_person = len({login_group(row) for row in facebook_rows}) > 1
    highlight = selected
    for row in accounts:
        if row.get("id") == selected and account_platform(row) == "youtube":
            creator = matching_creator(facebook_rows, row)
            highlight = creator.get("id") if creator is not None else None
            break
    options = []
    for row in facebook_rows:
        label = account_label(row, show_person=show_person)
        chosen = " selected" if highlight is not None and row.get("id") == highlight else ""
        options.append(
            f'<option value="{int(row["id"])}"{chosen}>{html.escape(label)}</option>'
        )
    active_row = next(
        (row for row in facebook_rows if highlight is not None and row.get("id") == highlight),
        facebook_rows[0],
    )
    initial_name = active_row.get("page_name") if isinstance(active_row, dict) else active_row["page_name"]
    initial = connection_initial(initial_name)
    return (
        '<div class="ws-switch">'
        f'<span class="ws-avatar" aria-hidden="true">{html.escape(initial)}</span>'
        '<form class="account-switch" method="post" action="/account">'
        '<select name="account_id" aria-label="Account" onchange="this.form.submit()">'
        + "".join(options)
        + "</select>"
        + f'<input type="hidden" name="next" value="{html.escape(nxt)}">'
        + "</form>"
        + "</div>"
    )


def post_on_account(db, post_id, account_id):
    if account_id is None:
        return not auth.enabled()
    if not str(post_id).isdigit():
        return False
    row = db.execute(
        """
        SELECT post.account_id, connection.workspace_id
        FROM post LEFT JOIN connection ON connection.id = post.account_id
        WHERE post.id = ?
        """,
        (int(post_id),),
    ).fetchone()
    if row is None:
        return False
    scope = current_workspace_id()
    if scope is not None and row["workspace_id"] is not None and int(row["workspace_id"]) != int(scope):
        return False
    return int(row["account_id"] or 1) == int(account_id)


def remember_media(db, name, account_id, kind="", size=None, sha256="", tags="", created_at=None, width=None, height=None, duration_ms=None):
    if not name or account_id is None:
        return
    safe = Path(name).name
    if not re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", safe):
        return
    account = db.execute(
        "SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)
    ).fetchone()
    workspace_id = int(account["workspace_id"] or 1) if account else 1
    db.execute(
        """
        INSERT INTO media_file
            (name, account_id, workspace_id, kind, size, sha256, tags, created_at,
             width, height, duration_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            kind = CASE WHEN excluded.kind != '' THEN excluded.kind ELSE media_file.kind END,
            size = COALESCE(excluded.size, media_file.size),
            sha256 = CASE WHEN excluded.sha256 != '' THEN excluded.sha256 ELSE media_file.sha256 END,
            tags = CASE WHEN excluded.tags != '' THEN excluded.tags ELSE media_file.tags END,
            created_at = CASE WHEN excluded.created_at != '' THEN excluded.created_at ELSE media_file.created_at END,
            width = COALESCE(excluded.width, media_file.width),
            height = COALESCE(excluded.height, media_file.height),
            duration_ms = COALESCE(excluded.duration_ms, media_file.duration_ms)
        """,
        (
            safe, int(account_id), workspace_id,
            str(kind or media_kind_for(safe) or ""),
            int(size) if size is not None else None,
            str(sha256 or ""), str(tags or ""),
            str(created_at or now_iso()),
            int(width) if width else None,
            int(height) if height else None,
            int(duration_ms) if duration_ms else None,
        ),
    )
    db.commit()


def media_allowed(db, name, account_id):
    if not name or account_id is None:
        return True
    row = db.execute(
        "SELECT account_id, workspace_id FROM media_file WHERE name = ?",
        (Path(name).name,),
    ).fetchone()
    if row is None:
        return True
    scope = current_workspace_id()
    if scope is not None and int(row["workspace_id"] or 1) != int(scope):
        return False
    return int(row["account_id"]) == int(account_id)


def resolved_folder(raw):
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def folder_taken(db, raw, account_id):
    target = resolved_folder(raw)
    if not target:
        return False
    for other in list_accounts(db, active_only=False):
        if account_id is not None and int(other["id"]) == int(account_id):
            continue
        for key in ("reel_inbox", "music_dir"):
            if resolved_folder(read_setting(db, key, other["id"])) == target:
                return True
    return False


def variants_from_fields(fields, networks):
    chosen = set(networks or ())
    result = {}
    for network in VARIANT_NETWORKS:
        if network not in chosen:
            continue
        enabled = str((fields.get(f"variant_on_{network}") or [""])[0]).lower() in {"1", "on", "true", "yes"}
        if not enabled:
            continue
        media = (fields.get(f"variant_media_{network}") or [""])[0]
        if not re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", media or ""):
            media = ""
        result[network] = {
            "enabled": True,
            "caption": (fields.get(f"variant_caption_{network}") or [""])[0],
            "hook": " ".join((fields.get(f"variant_hook_{network}") or [""])[0].split())[:180],
            "media_path": media,
            "media_kind": media_kind_for(media) if media else "",
            "public_image_url": (fields.get(f"variant_public_image_url_{network}") or [""])[0].strip(),
        }
    return result


def insert_post(
    db,
    caption,
    media_path,
    media_kind,
    public_image_url,
    networks,
    publish_at,
    status="queued",
    tags="",
    audio_label="",
    source_name="",
    hook="",
    prepare_note="",
    cover_ms=None,
    frame_ms="",
    account_id=None,
):
    if status not in {"queued", "draft"}:
        raise ValueError("A new post has to be queued or a draft.")
    if account_id is None:
        account_id = selected_account_id(db) or 1
    account = db.execute(
        "SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)
    ).fetchone()
    workspace_id = int(account["workspace_id"] or 1) if account else 1
    moment = now_iso()
    cursor = db.execute(
        """
        INSERT INTO post (
            caption, media_path, media_kind, public_image_url, networks,
            publish_at, status, created_at, updated_at, tags, audio_label,
            source_name, hook, prepare_note, cover_ms, frame_ms, account_id, workspace_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            caption,
            media_path,
            media_kind,
            public_image_url or None,
            ",".join(networks),
            publish_at,
            status,
            moment,
            moment,
            tags or "",
            audio_label or "",
            source_name or "",
            hook or "",
            prepare_note or "",
            cover_ms,
            frame_ms or "",
            int(account_id),
            workspace_id,
        ),
    )
    post_id = cursor.lastrowid
    if status == "queued":
        for network in networks:
            db.execute(
                """
                INSERT INTO delivery (post_id, network, status, updated_at, workspace_id)
                VALUES (?, ?, 'queued', ?, ?)
                """,
                (post_id, network, moment, workspace_id),
            )
    db.commit()
    return post_id


VARIANT_NETWORKS = ("facebook", "instagram", "youtube")
VARIANT_FIELDS = ("caption", "hook", "media_path", "media_kind", "public_image_url")


def list_variants(db, post_id):
    rows = db.execute(
        "SELECT * FROM post_variant WHERE post_id = ? ORDER BY network",
        (int(post_id),),
    ).fetchall()
    return {row["network"]: dict(row) for row in rows}


def variant_post(db, post, network):
    """Master post plus the saved variant for one destination."""
    data = dict(post) if not isinstance(post, dict) else dict(post)
    row = db.execute(
        "SELECT * FROM post_variant WHERE post_id = ? AND network = ?",
        (int(post_field(post, "id", 0) or 0), str(network)),
    ).fetchone()
    if row is None:
        return data
    for field in ("caption", "hook"):
        if row[field] is not None:
            data[field] = row[field]
    for field in ("media_path", "media_kind", "public_image_url"):
        if row[field]:
            data[field] = row[field]
    return data


def save_variants(db, post_id, workspace_id, variants):
    """Replace the variants for a post. A missing/empty entry keeps master content."""
    for network in VARIANT_NETWORKS:
        values = (variants or {}).get(network)
        if not values or not values.get("enabled"):
            db.execute(
                "DELETE FROM post_variant WHERE post_id = ? AND network = ?",
                (int(post_id), network),
            )
            continue
        media_path = values.get("media_path") or ""
        media_kind = values.get("media_kind") or (media_kind_for(media_path) if media_path else "")
        draft = {
            "caption": str(values.get("caption") or ""),
            "hook": str(values.get("hook") or ""),
            "media_path": media_path or None,
            "media_kind": media_kind or None,
            "public_image_url": values.get("public_image_url") or None,
            "settings_json": json.dumps(values.get("settings") or {}, separators=(",", ":")),
        }
        moment = now_iso()
        db.execute(
            """
            INSERT INTO post_variant (
                workspace_id, post_id, network, caption, hook, media_path,
                media_kind, public_image_url, settings_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(post_id, network) DO UPDATE SET
                workspace_id = excluded.workspace_id,
                caption = excluded.caption,
                hook = excluded.hook,
                media_path = excluded.media_path,
                media_kind = excluded.media_kind,
                public_image_url = excluded.public_image_url,
                settings_json = excluded.settings_json,
                updated_at = excluded.updated_at
            """,
            (
                int(workspace_id or 1), int(post_id), network,
                draft["caption"], draft["hook"], draft["media_path"],
                draft["media_kind"], draft["public_image_url"],
                draft["settings_json"], moment, moment,
            ),
        )
    db.commit()


def update_saved_post(db, post_id, caption, media_path, media_kind, public_image_url, networks, publish_at, tags, status, hook=None):
    if status not in {"queued", "draft"}:
        return False
    current = db.execute(
        "SELECT media_path, audio_label, hook, cover_ms, frame_ms, prepare_note FROM post WHERE id = ?",
        (post_id,),
    ).fetchone()
    same_file = current is not None and current["media_path"] == media_path
    audio_label = (current["audio_label"] or "") if same_file else ""
    cover_ms = current["cover_ms"] if same_file else None
    frame_ms = (current["frame_ms"] or "") if same_file else ""
    prepare_note = (current["prepare_note"] or "") if same_file else ""
    if hook is None:
        hook = (current["hook"] or "") if current is not None else ""
    moment = now_iso()
    cursor = db.execute(
        """
        UPDATE post SET
            caption = ?, media_path = ?, media_kind = ?, public_image_url = ?,
            networks = ?, publish_at = ?, tags = ?, audio_label = ?, hook = ?,
            cover_ms = ?, frame_ms = ?, prepare_note = ?, status = ?, updated_at = ?
        WHERE id = ? AND status IN ('queued', 'draft')
        """,
        (
            caption,
            media_path,
            media_kind,
            public_image_url or None,
            ",".join(networks),
            publish_at,
            tags or "",
            audio_label,
            hook or "",
            cover_ms,
            frame_ms,
            prepare_note,
            status,
            moment,
            post_id,
        ),
    )
    if cursor.rowcount != 1:
        return False
    db.execute("DELETE FROM delivery WHERE post_id = ? AND status != 'published'", (post_id,))
    owner = db.execute("SELECT workspace_id FROM post WHERE id = ?", (post_id,)).fetchone()
    workspace_id = int(owner["workspace_id"] or 1) if owner else 1
    if status == "queued":
        for network in networks:
            db.execute(
                """
                INSERT INTO delivery (post_id, network, status, updated_at, workspace_id)
                VALUES (?, ?, 'queued', ?, ?)
                ON CONFLICT(post_id, network) DO UPDATE SET
                    status = 'queued', error = NULL, updated_at = excluded.updated_at
                WHERE delivery.status != 'published'
                """,
                (post_id, network, moment, workspace_id),
            )
    db.commit()
    return True


def update_queued_post(db, post_id, caption, media_path, media_kind, public_image_url, networks, publish_at):
    current = db.execute("SELECT tags FROM post WHERE id = ?", (post_id,)).fetchone()
    tags = current["tags"] if current and current["tags"] else ""
    return update_saved_post(
        db,
        post_id,
        caption,
        media_path,
        media_kind,
        public_image_url,
        networks,
        publish_at,
        tags,
        "queued",
    )


CLAIM_OWNER = secrets.token_hex(8)


def claim_due(db, moment, owner=None):
    owner = owner or CLAIM_OWNER
    try:
        lease_until = (parse_iso(moment) + WORKER_LEASE).replace(microsecond=0).isoformat()
    except TypeError:
        lease_until = (datetime.now(timezone.utc) + WORKER_LEASE).replace(microsecond=0).isoformat()
    rows = db.execute(
        """
        SELECT post.id FROM post
        LEFT JOIN connection ON connection.id = post.account_id
        WHERE post.status IN ('queued', 'retrying')
          AND post.publish_at <= ?
          AND (connection.id IS NULL OR COALESCE(connection.active, 1) = 1)
        ORDER BY post.publish_at, post.id
        """,
        (moment,),
    ).fetchall()
    claimed = []
    for row in rows:
        cursor = db.execute(
            """
            UPDATE post SET status = 'publishing', lease_owner = ?, lease_until = ?, updated_at = ?
            WHERE id = ? AND status IN ('queued', 'retrying')
            """,
            (owner, lease_until, moment, row["id"]),
        )
        if cursor.rowcount == 1:
            claimed.append(row["id"])
    db.commit()
    return claimed


def mark_delivery(
    db,
    post_id,
    network,
    status,
    remote_id=None,
    container_id=None,
    error=None,
    attempts=None,
    next_attempt_at=_UNSET,
    error_kind=None,
):
    db.execute(
        """
        UPDATE delivery SET
            status = ?,
            remote_id = COALESCE(?, remote_id),
            container_id = COALESCE(?, container_id),
            error = ?,
            attempts = COALESCE(?, attempts),
            error_kind = COALESCE(?, error_kind),
            updated_at = ?
        WHERE post_id = ? AND network = ?
        """,
        (
            status, remote_id, container_id, scrub(error) if error else None,
            attempts, error_kind, now_iso(), post_id, network,
        ),
    )
    if next_attempt_at is not _UNSET:
        db.execute(
            "UPDATE delivery SET next_attempt_at = ? WHERE post_id = ? AND network = ?",
            (next_attempt_at, post_id, network),
        )
    db.commit()


def mark_delivery_published(db, post_id, network, remote_id=None, container_id=None):
    mark_delivery(
        db, post_id, network, "published", remote_id=remote_id, container_id=container_id,
        error=None, attempts=0, next_attempt_at=None, error_kind="",
    )


def sync_post_status(db, post_id):
    rows = db.execute(
        "SELECT network, status, error, next_attempt_at FROM delivery WHERE post_id = ?",
        (post_id,),
    ).fetchall()
    # A Story is recorded beside the Reel. It does not decide whether the post went out.
    rows = [row for row in rows if row["network"] in {"facebook", "instagram", "youtube"}]
    statuses = [row["status"] for row in rows]
    errors = [row["error"] for row in rows if row["error"]]
    retrying = [row for row in rows if row["status"] == "retry"]
    pending_retry = [
        parse_iso(row["next_attempt_at"])
        for row in retrying
        if row["next_attempt_at"]
    ]
    # Non-terminal work outranks a failed sibling. A post with one failed
    # network and one network still publishing, retrying, or queued is not
    # finished; marking it failed would stop claim_due from ever trying again.
    if statuses and all(status == "published" for status in statuses):
        overall = "published"
    elif statuses and all(status == "cancelled" for status in statuses):
        overall = "cancelled"
    elif any(status == "publishing" for status in statuses):
        overall = "publishing"
    elif retrying:
        overall = "retrying"
    elif any(status == "queued" for status in statuses):
        overall = "queued"
    elif any(status == "failed" for status in statuses):
        overall = "failed"
    else:
        overall = "queued"
    publish_at = min(pending_retry).replace(microsecond=0).isoformat() if pending_retry else None
    if publish_at:
        db.execute(
            "UPDATE post SET status = ?, error = ?, publish_at = ?, updated_at = ? WHERE id = ?",
            (overall, " ".join(errors)[:500] if errors else None, publish_at, now_iso(), post_id),
        )
    else:
        db.execute(
            "UPDATE post SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (overall, " ".join(errors)[:500] if errors else None, now_iso(), post_id),
        )
    db.commit()
    return overall


def cancel_post(db, post_id):
    cursor = db.execute(
        "UPDATE post SET status = 'cancelled', updated_at = ? WHERE id = ? AND status IN ('queued', 'draft')",
        (now_iso(), post_id),
    )
    if cursor.rowcount != 1:
        db.rollback()
        return False
    db.execute(
        """
        UPDATE delivery SET status = 'cancelled', updated_at = ?
        WHERE post_id = ? AND status = 'queued'
        """,
        (now_iso(), post_id),
    )
    db.commit()
    return True


def cancel_delivery(db, post_id, network):
    """Cancel one destination without touching the others."""
    row = db.execute("SELECT status FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if row is None or row["status"] in {"published", "publishing", "cancelled"}:
        return False
    cursor = db.execute(
        """
        UPDATE delivery SET status = 'cancelled', error = 'Cancelled by you.',
               next_attempt_at = NULL, error_kind = '', updated_at = ?
        WHERE post_id = ? AND network = ? AND status IN ('queued', 'retry', 'failed')
        """,
        (now_iso(), int(post_id), str(network or "")),
    )
    if cursor.rowcount != 1:
        db.rollback()
        return False
    sync_post_status(db, int(post_id))
    return True


def retry_post(db, post_id, network=None):
    row = db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()
    if row is None or row["status"] not in {"failed", "retrying"}:
        return False
    moment = now_iso()
    if network:
        cursor = db.execute(
            """
            UPDATE delivery SET status = 'queued', error = NULL, attempts = 0,
                   next_attempt_at = NULL, error_kind = '', updated_at = ?
            WHERE post_id = ? AND network = ? AND status IN ('failed', 'retry')
            """,
            (moment, post_id, network),
        )
    else:
        cursor = db.execute(
            """
            UPDATE delivery SET status = 'queued', error = NULL, attempts = 0,
                   next_attempt_at = NULL, error_kind = '', updated_at = ?
            WHERE post_id = ? AND status IN ('failed', 'retry')
            """,
            (moment, post_id),
        )
    if cursor.rowcount == 0:
        db.rollback()
        return False
    attempts.supersede(db, post_id, network)
    db.execute(
        """
        UPDATE post SET status = 'queued', error = NULL, publish_at = ?, updated_at = ?,
               lease_owner = '', lease_until = NULL
        WHERE id = ?
        """,
        (moment, moment, post_id),
    )
    db.commit()
    return True


def duplicate_post(db, post_id):
    row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
    if row is None:
        return None
    networks = [item for item in (row["networks"] or "").split(",") if item]
    owned = row["account_id"] if "account_id" in row.keys() else None
    new_id = insert_post(
        db,
        row["caption"],
        row["media_path"],
        row["media_kind"],
        row["public_image_url"],
        networks,
        row["publish_at"] or now_iso(),
        status="draft",
        tags=row["tags"] or "",
        audio_label=row["audio_label"] if "audio_label" in row.keys() else "",
        source_name=row["source_name"] if "source_name" in row.keys() else "",
        hook=row["hook"] if "hook" in row.keys() else "",
        prepare_note=row["prepare_note"] if "prepare_note" in row.keys() else "",
        cover_ms=row["cover_ms"] if "cover_ms" in row.keys() else None,
        frame_ms=row["frame_ms"] if "frame_ms" in row.keys() else "",
        account_id=owned,
    )
    copy_post_frames(row["id"], new_id, row["frame_ms"] if "frame_ms" in row.keys() else "")
    copied_variants = {}
    for variant in list_variants(db, row["id"]).values():
        if variant["network"] in VARIANT_NETWORKS:
            copied_variants[variant["network"]] = {
                "enabled": True,
                "caption": variant["caption"] or "",
                "hook": variant["hook"] or "",
                "media_path": variant["media_path"] or "",
                "media_kind": variant["media_kind"] or "",
                "public_image_url": variant["public_image_url"] or "",
            }
    if copied_variants:
        save_variants(db, new_id, row["workspace_id"] if "workspace_id" in row.keys() else 1, copied_variants)
    question = row["comment_ask"] if "comment_ask" in row.keys() else ""
    ask_flag = 1 if "ask_comment" in row.keys() and str(row["ask_comment"] or "0") == "1" else 0
    db.execute(
        "UPDATE post SET comment_ask = ?, ask_comment = ?, trial = '' WHERE id = ?",
        (question or "", ask_flag, new_id),
    )
    db.commit()
    return new_id


def clean_tags(raw):
    found = []
    for bit in (raw or "").replace(",", " ").split():
        tag = re.sub(r"[^a-z0-9_-]", "", bit.strip().lower())[:24]
        if tag and tag not in found:
            found.append(tag)
        if len(found) == 8:
            break
    return found


def parse_slots(raw):
    found = []
    for hour, minute in re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", raw or ""):
        label = f"{int(hour):02d}:{minute}"
        if label not in found:
            found.append(label)
        if len(found) == 8:
            break
    return found


def next_slot(slots, now=None):
    now = now or datetime.now(IST)
    patterns = slots or ["18:00"]
    for offset in range(8):
        day = (now + timedelta(days=offset)).date()
        for label in patterns:
            hour, minute = (int(part) for part in label.split(":"))
            moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)
            if moment > now + timedelta(minutes=1):
                return moment
    return None


def best_times(posts, limit=3):
    buckets = {}
    for post in posts or []:
        when = post.get("when") or ""
        try:
            moment = datetime.strptime(when, "%d %b %Y, %H:%M IST")
        except ValueError:
            continue
        score = int(post.get("likes") or 0) + int(post.get("comments") or 0)
        key = (moment.weekday(), moment.hour)
        buckets.setdefault(key, []).append(score)
    ranked = sorted(buckets.items(), key=lambda item: sum(item[1]) / len(item[1]), reverse=True)
    return ranked[:limit]


def smart_times(db, account_id, days=90, limit=3):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
    rows = db.execute(
        """
        SELECT posted_at, likes, comments, saves, shares, views
        FROM post_stat WHERE account_id = ? AND posted_at != '' AND posted_at >= ?
        """,
        (int(account_id), cutoff),
    ).fetchall()
    samples = []
    for row in rows:
        moment = parse_iso(row["posted_at"])
        if moment is None:
            continue
        local = moment.astimezone(IST)
        engagement = sum(int(row[key] or 0) for key in ("likes", "comments", "saves", "shares"))
        if engagement <= 0:
            engagement = int(row["views"] or 0)
        samples.append((local.weekday(), local.hour, engagement))
    if len(samples) < 5:
        return {"enough": False, "samples": len(samples), "times": []}
    overall = sum(score for _day, _hour, score in samples) / len(samples)
    buckets = {}
    for day, hour, score in samples:
        buckets.setdefault((day, hour), []).append(score)
    ranked = []
    for (day, hour), scores in buckets.items():
        if len(scores) < 2:
            continue
        average = sum(scores) / len(scores)
        lift = ((average - overall) / overall * 100) if overall else 0
        confidence = "high" if len(scores) >= 10 else "medium" if len(scores) >= 5 else "low"
        ranked.append({
            "weekday": day, "hour": hour, "sample": len(scores),
            "average": round(average, 1), "lift": round(lift, 1),
            "confidence": confidence,
        })
    if not ranked:
        hours = {}
        for _day, hour, score in samples:
            hours.setdefault(hour, []).append(score)
        for hour, scores in hours.items():
            if len(scores) < 2:
                continue
            average = sum(scores) / len(scores)
            lift = ((average - overall) / overall * 100) if overall else 0
            confidence = "high" if len(scores) >= 10 else "medium" if len(scores) >= 5 else "low"
            ranked.append({
                "weekday": None, "hour": hour, "sample": len(scores),
                "average": round(average, 1), "lift": round(lift, 1),
                "confidence": confidence,
            })
    ranked.sort(key=lambda item: (item["average"], item["sample"]), reverse=True)
    return {"enough": True, "samples": len(samples), "times": ranked[:max(1, int(limit))]}


def smart_times_html(times):
    if not times or not times.get("enough"):
        samples = (times or {}).get("samples", 0)
        return (f'<section class="panel"><h2>Smart times</h2><p class="hint">'
                f'Need at least 5 dated posts with engagement. This Page has {int(samples)}. '
                'Nothing is changed automatically.</p></section>')
    names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    rows = "".join(
        f'<tr><td>{(names[item["weekday"]] if item["weekday"] is not None else "Any day")} {item["hour"]:02d}:00</td>'
        f'<td>{item["average"]:.0f}</td><td>{item["sample"]}</td>'
        f'<td>{item["lift"]:+.0f}%</td><td>{html.escape(item["confidence"])}</td>'
        f'<td><a class="pill" href="/compose?at={item["hour"]:02d}:00" '
        f'aria-label="Use {(names[item["weekday"]] if item["weekday"] is not None else "any day")} {item["hour"]:02d}:00">'
        f'Use {item["hour"]:02d}:00</a></td></tr>'
        for item in times["times"]
    )
    return f"""
    <section class="panel"><h2>Smart times</h2>
      <p class="hint">Measured from {int(times["samples"])} dated posts over the last 90 days. Confidence reflects sample size. Your saved schedule is not changed.</p>
      <table class="table"><thead><tr><th>India time</th><th>Avg engagement</th><th>Posts</th><th>Vs Page average</th><th>Confidence</th><th></th></tr></thead>
      <tbody>{rows}</tbody></table>
    </section>
    """


def best_time_summary(posts):
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    labels = []
    weekdays = set()
    for (weekday, hour), _scores in best_times(posts):
        weekdays.add(weekday)
        labels.append(f"{names[weekday]} {hour:02d}:00")
    return labels, weekdays


def home_directory():
    return Path("/home/prateekdwivedi").resolve()


SKIP_FS = {
    "proc", "sysfs", "devtmpfs", "devpts", "cgroup2", "cgroup", "tmpfs",
    "securityfs", "pstore", "bpf", "tracefs", "debugfs", "configfs",
    "fusectl", "mqueue", "hugetlbfs", "ramfs", "nsfs", "autofs",
    "binfmt_misc", "rpc_pipefs", "overlay",
}
OUTSIDE_FOLDER = "That folder has to stay inside your home directory or on a mounted drive."
BROWSE_NOTICES = {
    "window": "The folder window could not open.",
    "outside": OUTSIDE_FOLDER,
    "file": "Use a jpg, png, or webp image, or an mp4 or mov video.",
    "missing": "That file is not available.",
    "large": "That file is larger than 100 MB.",
}


def path_under_roots(path, roots):
    for root in roots:
        if path == root or root in path.parents:
            return True
    return False


def storage_roots():
    """Home, plus mounted drives the folder window can open."""
    roots = [home_directory()]
    try:
        lines = Path("/proc/mounts").read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or parts[2] in SKIP_FS:
            continue
        mount = (
            parts[1]
            .replace("\\040", " ")
            .replace("\\011", "\t")
            .replace("\\012", "\n")
            .replace("\\134", "\\")
        )
        try:
            path = Path(mount).resolve()
        except OSError:
            continue
        text = str(path)
        mounted = (
            text == "/mnt" or text.startswith("/mnt/")
            or text == "/media" or text.startswith("/media/")
            or text.startswith("/run/media/")
            or "/gvfs/" in text or text.endswith("/gvfs")
        )
        if mounted and path not in roots:
            roots.append(path)
    return roots


def path_under_storage(path):
    return path_under_roots(path, storage_roots())


def storage_directory(raw):
    if not (raw or "").strip():
        return None, None
    try:
        root = Path(raw).expanduser().resolve()
    except OSError:
        return None, "That folder could not be opened."
    if not path_under_storage(root):
        return None, OUTSIDE_FOLDER
    if not root.is_dir():
        return None, "That folder is not a directory."
    return root, None


def storage_file(raw):
    if not (raw or "").strip():
        return None, None
    try:
        path = Path(raw).expanduser().resolve()
    except OSError:
        return None, "That file could not be opened."
    if not path_under_storage(path):
        return None, OUTSIDE_FOLDER
    if not path.is_file():
        return None, "That file is not available."
    if media_kind_for(path.name) is None:
        return None, "Use a jpg, png, or webp image, or an mp4 or mov video."
    try:
        size = path.stat().st_size
    except OSError:
        return None, "That file could not be opened."
    if size > MAX_UPLOAD:
        return None, "That file is larger than 100 MB."
    return path, None


def picked_file_fields(query):
    chosen = (query.get("file") or [""])[0]
    if not chosen:
        return {}, None
    path, error = storage_file(chosen)
    if error or path is None:
        return {}, error or "That file is not available."
    return {"local_file": str(path), "local_name": path.name}, None


def session_env():
    """Let a service process open a window on this login's desktop."""
    env = os.environ.copy()
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = runtime
    runtime_path = Path(runtime)
    if not env.get("WAYLAND_DISPLAY"):
        for name in ("wayland-0", "wayland-1"):
            if (runtime_path / name).exists():
                env["WAYLAND_DISPLAY"] = name
                break
    if not env.get("DISPLAY"):
        for name in ("X0", "X1"):
            if (Path("/tmp/.X11-unix") / name).exists():
                env["DISPLAY"] = ":" + name[1:]
                break
    bus = runtime_path / "bus"
    if bus.exists() and not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def open_picker(directory, start=""):
    """Open the system folder or file window. Returns (path, error). Cancel is empty."""
    if directory:
        command = ["zenity", "--file-selection", "--directory", "--title=Choose a folder"]
    else:
        command = [
            "zenity",
            "--file-selection",
            "--title=Choose a photo or video",
            "--file-filter=Photos and videos | *.mp4 *.MP4 *.mov *.MOV *.m4v *.M4V *.jpg *.jpeg *.JPG *.JPEG *.png *.webp",
        ]
    if start:
        folder = str(Path(start))
        if directory and not folder.endswith("/"):
            folder += "/"
        command.append("--filename=" + folder)
    try:
        result = subprocess.run(
            command,
            env=session_env(),
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", "The folder window could not open."
    if result.returncode == 1:
        return "", ""
    if result.returncode != 0 or not (result.stdout or "").strip():
        return "", "The folder window could not open."
    return (result.stdout or "").strip().split("\n", 1)[0], ""


def safe_reel_root(raw):
    root, error = storage_directory(raw)
    if error == "That folder is not a directory.":
        return None, "That reel folder is not a directory."
    return root, error


def list_reels(raw, limit=24):
    root, error = safe_reel_root(raw)
    if error or root is None:
        return [], error
    found = []
    for path in root.iterdir():
        try:
            if not path.is_file():
                continue
            # A symlink can point outside the folder. Keep only files that stay inside it.
            if path.resolve().parent != root:
                continue
            if media_kind_for(path.name) != "video":
                continue
            found.append((path.stat().st_mtime, path.name))
        except OSError:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    names = [name for _mtime, name in found]
    if limit is not None:
        names = names[:limit]
    return names, None


def list_library(db=None, account_id=None):
    if not MEDIA_DIR.is_dir():
        return []
    if db is None or account_id is None:
        found = []
        for path in MEDIA_DIR.iterdir():
            if path.is_file() and re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", path.name):
                try:
                    found.append((path.stat().st_mtime, path.name))
                except OSError:
                    continue
        found.sort(key=lambda item: item[0], reverse=True)
        return [name for _mtime, name in found[:8]]
    workspace_id = current_workspace_id()
    if workspace_id is None:
        owner = db.execute(
            "SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)
        ).fetchone()
        workspace_id = int(owner["workspace_id"] or 1) if owner is not None else 1
    names = [asset["name"] for asset in library_assets(db, int(workspace_id), account_id=account_id)]
    seen = set(names)
    for row in db.execute(
        """
        SELECT media_path FROM post
        WHERE account_id = ? AND media_path IS NOT NULL AND media_path != ''
        ORDER BY publish_at DESC, id DESC
        """,
        (int(account_id),),
    ):
        name = row["media_path"]
        if name not in seen and (MEDIA_DIR / name).is_file():
            seen.add(name)
            names.append(name)
    return names[:8]


def safe_music_root(raw):
    root, error = storage_directory(raw)
    if error == "That folder is not a directory.":
        return None, "That music folder is not a directory."
    return root, error


def folder_inside_home(raw):
    return storage_directory(raw)


def browse_listing(raw, kind):
    """Folders and matching files inside the home directory. Nothing is saved."""
    home = home_directory()
    requested = (raw or "").strip()
    error = ""
    if requested:
        current, error = folder_inside_home(requested)
        if current is None:
            current = home
    else:
        current = home
    parent = current.parent if current != home and home in current.parents else None
    folders = []
    files = []
    try:
        entries = sorted(current.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        entries = []
        error = error or "That folder could not be read."
    for path in entries:
        if path.name.startswith("."):
            continue
        if len(folders) >= 200 and len(files) >= 200:
            break
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved != home and home not in resolved.parents:
            continue
        if resolved.is_dir():
            if len(folders) < 200:
                folders.append((path.name, str(resolved)))
            continue
        if not resolved.is_file() or resolved.parent != current.resolve():
            continue
        if kind == "music":
            keep = resolved.suffix.lower() in AUDIO_EXTENSIONS
        else:
            keep = media_kind_for(path.name) == "video"
        if keep and len(files) < 200:
            files.append(path.name)
    return {
        "current": str(current),
        "parent": str(parent) if parent else "",
        "folders": folders,
        "files": files,
        "error": error or "",
    }


def parse_volume(raw, default):
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    return max(0, min(100, value))


def stored_volume(db, key, default, account_id=None):
    return parse_volume(read_setting(db, key, account_id), default)


def track_files(root):
    if root is None:
        return []
    parent = Path(root).resolve()
    found = []
    for path in sorted(parent.iterdir(), key=lambda item: item.name.lower()):
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved.parent != parent or resolved.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        found.append(resolved)
    return found


def track_index(db, count, account_id=None):
    if count <= 0:
        return 0
    raw = read_setting(db, "music_next", account_id) or "0"
    try:
        index = int(raw)
    except ValueError:
        index = 0
    return index % count


def music_mode(db, account_id=None):
    raw = (read_setting(db, "music_mode", account_id) or "order").strip()
    if raw not in {"order", "random", "match"}:
        return "order"
    return raw


def music_mix_on(db, account_id=None):
    """Missing and any value other than 1 leave the reel's own audio in place."""
    return read_setting(db, "music_mix", account_id) == "1"


def qc_enabled(db, key, account_id=None):
    """A missing quality check stays on. Only a saved 0 turns it off."""
    return read_setting(db, key, account_id) != "0"


def qc_choices(db, account_id=None):
    return {key: qc_enabled(db, key, account_id) for key, _label in QC_CHECKS}


def save_qc_choices(db, fields, account_id=None):
    for key, _label in QC_CHECKS:
        write_setting(db, key, "1" if (fields.get(key) or [""])[0] == "1" else "0", account_id)


def choose_track(root, db, account_id=None, avoid=None):
    files = track_files(root)
    if not files:
        return None
    if music_mode(db, account_id) == "order":
        return files[track_index(db, len(files), account_id)]
    skipped = {str(name) for name in (avoid or [])}
    pool = [item for item in files if item.name not in skipped] or files
    return random.choice(pool)


def advance_track(db, root, account_id=None):
    count = len(track_files(root))
    if count <= 0:
        return
    write_setting(db, "music_next", str((track_index(db, count, account_id) + 1) % count), account_id)


def song_choices(tracks):
    """Keep the prompt small. A long folder is sampled evenly across name order."""
    files = list(tracks or [])
    if len(files) <= MATCH_SONG_LIMIT:
        return files
    step = (len(files) - 1) / (MATCH_SONG_LIMIT - 1)
    picked = []
    seen = set()
    for index in range(MATCH_SONG_LIMIT):
        choice = files[min(len(files) - 1, int(round(index * step)))]
        if choice.name in seen:
            continue
        seen.add(choice.name)
        picked.append(choice)
    return picked


_LOUDNESS = {}


def track_energy_label(path):
    path = Path(path)
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return ""
    if key in _LOUDNESS:
        return _LOUDNESS[key]
    label = ""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            result = subprocess.run(
                [ffmpeg, "-nostdin", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                check=False,
                capture_output=True,
                timeout=8,
            )
            text = (result.stderr or b"").decode(errors="replace")
            found = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", text)
            if found:
                mean = float(found.group(1))
                if mean >= -16:
                    label = "driving"
                elif mean >= -28:
                    label = "medium"
                else:
                    label = "calm"
        except (subprocess.SubprocessError, OSError, ValueError):
            label = ""
    _LOUDNESS[key] = label
    return label


def named_track(tracks, wanted):
    cleaned = " ".join(str(wanted or "").replace("\\", "/").split())
    name = Path(cleaned).name
    if not name or name in {".", ".."}:
        return None
    by_name = {path.name: path for path in tracks}
    if name in by_name:
        return by_name[name]
    folded = [path for item, path in by_name.items() if item.lower() == name.lower()]
    if len(folded) == 1:
        return folded[0]
    return None


def match_track(video_path, tracks, asker=None):
    """Ask gemma4 which saved song fits this reel. The queue thread never calls this."""
    choices = song_choices(tracks)
    if not choices:
        return None
    lines = []
    for path in choices:
        bits = [" ".join(path.name.split())]
        seconds = media_seconds(path)
        if seconds:
            total = int(seconds)
            bits.append(f"{total // 60}:{total % 60:02d}")
        energy = track_energy_label(path)
        if energy:
            bits.append(energy)
        lines.append(" | ".join(bits))
    frames = []
    try:
        grabbed = grab_frames(video_path)
    except (OSError, subprocess.SubprocessError):
        grabbed = []
    if grabbed:
        indexes = {0, len(grabbed) // 2, len(grabbed) - 1}
        frames = [grabbed[index][1] for index in sorted(indexes)]
    prompt = (
        "You are choosing background music for one short reel. "
        "The attached pictures are frames from that reel, in time order. "
        "Pick the one song that fits the pace and the mood. "
        "A calm or quiet reel needs a calmer song. A fast or busy reel needs a driving song. "
        "The file name is a hint when it describes the music. "
        'Reply with JSON only: {"song": "exact-file-name"}. '
        "Copy the song value from this list:\n"
        + "\n".join(f"- {line}" for line in lines)
    )
    asker = asker or ollama_chat
    try:
        parsed = asker(prompt, frames or None)
    except Exception as error:
        print("music:", scrub(error), file=sys.stderr)
        return None
    if not isinstance(parsed, dict):
        return None
    return named_track(choices, parsed.get("song"))


def probe_value(path, args):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return ""
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", *args, str(path)],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout.decode(errors="replace").strip()


def media_probe(path):
    """Width, height, and duration used by the media library."""
    details = {"width": None, "height": None, "duration_ms": None}
    if not path or not Path(path).is_file():
        return details
    raw = probe_value(
        path,
        ["-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x"],
    )
    if "x" in raw:
        width, _, height = raw.partition("x")
        try:
            details["width"] = int(width) or None
            details["height"] = int(height) or None
        except ValueError:
            pass
    seconds = media_seconds(path)
    if seconds:
        details["duration_ms"] = int(round(seconds * 1000))
    return details


def file_has_audio(path):
    return "audio" in probe_value(path, ["-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0"])


def media_seconds(path):
    raw = probe_value(path, ["-show_entries", "format=duration", "-of", "csv=p=0"])
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return seconds


def mix_music(video_path, audio_path, music_volume, video_volume, dest):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not available")
    music_gain = f"{max(0, min(100, int(music_volume))) / 100:.2f}"
    video_gain = f"{max(0, min(100, int(video_volume))) / 100:.2f}"
    use_original = file_has_audio(video_path) and int(video_volume) > 0
    if use_original:
        graph = (
            f"[0:a]volume={video_gain}[a0];"
            f"[1:a]volume={music_gain}[a1];"
            "[a0][a1]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
        )
    else:
        graph = f"[1:a]volume={music_gain}[aout]"
    seconds = media_seconds(video_path)
    base = [
        ffmpeg, "-nostdin", "-y",
        "-i", str(video_path),
        "-stream_loop", "-1", "-i", str(audio_path),
        "-filter_complex", graph,
        "-map", "0:v:0", "-map", "[aout]",
    ]
    if seconds:
        base.extend(["-t", f"{seconds:.3f}"])
    audio_args = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(dest)]
    attempts = [
        base + ["-c:v", "copy"] + audio_args,
        base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"] + audio_args,
    ]
    last_error = ""
    for command in attempts:
        if dest.is_file():
            dest.unlink()
        try:
            result = subprocess.run(command, check=False, capture_output=True, timeout=180)
        except (subprocess.SubprocessError, OSError) as error:
            last_error = str(error)
            continue
        if result.returncode == 0 and dest.is_file() and file_has_audio(dest):
            return
        last_error = (result.stderr or b"").decode(errors="replace")[-400:]
    raise RuntimeError(last_error or "ffmpeg failed")


def mix_into_media(video_path, audio_path, music_volume, video_volume):
    MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
    stored = secrets.token_hex(8) + ".mp4"
    dest = MEDIA_DIR / stored
    try:
        mix_music(video_path, audio_path, music_volume, video_volume, dest)
    except (RuntimeError, OSError) as error:
        if dest.is_file():
            dest.unlink()
        print("music:", scrub(error), file=sys.stderr)
        if str(error) == "ffmpeg is not available":
            return None, "ffmpeg is not available."
        return None, "Could not mix the song into that video."
    size = dest.stat().st_size if dest.is_file() else 0
    if size < 32 or size > MAX_UPLOAD:
        if dest.is_file():
            dest.unlink()
        return None, "The mixed video was empty or larger than 100 MB."
    os.chmod(dest, 0o600)
    return stored, None


def account_has_instagram(db, account_id):
    """True or False for a saved Page. None when that account row does not exist."""
    if account_id is None:
        return None
    row = db.execute(
        "SELECT ig_user_id FROM connection WHERE id = ?",
        (int(account_id),),
    ).fetchone()
    if row is None:
        return None
    return bool(row["ig_user_id"])


def account_has_youtube(db, account_id):
    """True when this Page has a turned-on YouTube channel with the same handle."""
    if account_id is None:
        return False
    row = load_connection(db, account_id)
    if row is None:
        return False
    return creator_channel(list_accounts(db, active_only=True), row) is not None


def network_choice_message(has_youtube=False):
    if has_youtube:
        return "Choose Facebook, Instagram, or YouTube."
    return "Choose Facebook, Instagram, or both."


def networks_from_fields(fields, instagram_key, facebook_key, has_instagram, youtube_key="", has_youtube=False):
    chosen = []
    if (fields.get(facebook_key) or ["0"])[-1] == "1":
        chosen.append("facebook")
    if has_instagram and (fields.get(instagram_key) or ["0"])[-1] == "1":
        chosen.append("instagram")
    if has_youtube and youtube_key and (fields.get(youtube_key) or ["0"])[-1] == "1":
        chosen.append("youtube")
    return chosen


def stored_prepare_networks(db, account_id, has_instagram, has_youtube=False):
    """Missing means both networks, or Facebook alone when this Page has no Instagram.

    YouTube is not added until this Page saves it. A saved YouTube choice is
    dropped when no matching channel is turned on.
    """
    raw = read_setting(db, "prepare_networks", account_id)
    if raw is None:
        if has_instagram is False:
            return ["facebook"]
        return ["facebook", "instagram"]
    chosen = [item for item in raw.split(",") if item in {"facebook", "instagram", "youtube"}]
    if has_instagram is False:
        chosen = [item for item in chosen if item != "instagram"]
    if not has_youtube:
        chosen = [item for item in chosen if item != "youtube"]
    return chosen


def save_prepare_networks(db, fields, account_id, has_instagram, has_youtube=False):
    chosen = networks_from_fields(
        fields, "prepare_instagram", "prepare_facebook", has_instagram, "prepare_youtube", has_youtube,
    )
    write_setting(db, "prepare_networks", ",".join(chosen), account_id)
    return chosen


def set_draft_networks(db, post_id, networks, account_id=None):
    """Change where a draft will go. A queued post stays as it was queued."""
    if not str(post_id).isdigit():
        return "Only a draft can change where it posts."
    row = db.execute("SELECT status, account_id FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if row is None or row["status"] != "draft":
        return "Only a draft can change where it posts."
    if account_id is not None and int(row["account_id"] or 1) != int(account_id):
        return "Only a draft can change where it posts."
    stored = ",".join(networks)
    if "instagram" in networks:
        db.execute(
            "UPDATE post SET networks = ?, updated_at = ? WHERE id = ? AND status = 'draft'",
            (stored, now_iso(), int(post_id)),
        )
    else:
        db.execute(
            """
            UPDATE post SET networks = ?, trial = '', ask_comment = 0, updated_at = ?
            WHERE id = ? AND status = 'draft'
            """,
            (stored, now_iso(), int(post_id)),
        )
    db.commit()
    approvals.note_material_change(db, int(post_id))
    return None


def make_reel_draft(db, filename, publish_at=None, account_id=None, avoid_tracks=None):
    if account_id is None:
        account_id = selected_account_id(db)
    root, error = safe_reel_root(read_setting(db, "reel_inbox", account_id))
    if error:
        return None, error
    if root is None:
        return None, "Set a reel folder first."
    safe = Path(filename or "").name
    if safe != (filename or "") or media_kind_for(safe) != "video":
        return None, "Choose a video file from the folder."
    source = (root / safe).resolve()
    if source.parent != root or not source.is_file():
        return None, "That file is not in the reel folder."
    if source.stat().st_size > MAX_UPLOAD:
        return None, "That file is larger than 100 MB."
    digest = reel_frame_hash(source)
    if digest and qc_enabled(db, "qc_duplicate", account_id) and reel_hash_taken(db, account_id or 1, digest):
        return None, "Duplicate reel."
    label = ""
    track = None
    if music_mix_on(db, account_id):
        music_root, music_error = safe_music_root(read_setting(db, "music_dir", account_id))
        if music_error:
            return None, music_error
    else:
        music_root = None
    mode = music_mode(db, account_id)
    if music_root is None:
        stored, kind = save_upload({"filename": safe, "data": source.read_bytes()})
    else:
        music_volume = stored_volume(db, "music_volume", 80, account_id)
        video_volume = stored_volume(db, "video_volume", 40, account_id)
        if music_volume == 0 and video_volume == 0:
            return None, "Set a volume above 0 for the song or the original audio."
        tracks = track_files(music_root)
        matched = None
        if mode == "match":
            matched = match_track(source, tracks)
        track = matched or choose_track(music_root, db, account_id, avoid=avoid_tracks)
        if track is None:
            return None, "The music folder has no audio files."
        stored, error = mix_into_media(source, track, music_volume, video_volume)
        if error:
            return None, error
        kind = "video"
        label = f"{track.name} · music {music_volume} · original {video_volume}"
        if mode == "match" and matched is None:
            label = f"{label} · {SONG_FALLBACK}"
        if mode == "order":
            advance_track(db, music_root, account_id)
    owner = account_id or 1
    has_youtube = account_has_youtube(db, owner)
    networks = stored_prepare_networks(db, owner, account_has_instagram(db, owner), has_youtube)
    if not networks:
        return None, network_choice_message(has_youtube)
    post_id = insert_post(
        db,
        "",
        stored,
        kind,
        None,
        networks,
        publish_at or now_iso(),
        status="draft",
        audio_label=label,
        source_name=safe,
        account_id=owner,
    )
    remember_media(db, stored, owner)
    if digest:
        db.execute("UPDATE post SET frame_hash = ? WHERE id = ?", (digest, post_id))
        db.commit()
    if avoid_tracks is not None and track is not None:
        avoid_tracks.append(track.name)
    return post_id, None


def minute_key(moment):
    return moment.astimezone(IST).replace(second=0, microsecond=0)


def placement_hours(labels, slots):
    """Saved posting slots are the placement times. Better hours are only a fallback."""
    saved = [item for item in (slots or []) if re.fullmatch(r"\d{2}:\d{2}", item)]
    if saved:
        return sorted(saved)
    found = []
    for label in labels or []:
        match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", str(label))
        if not match:
            continue
        clock = f"{int(match.group(1)):02d}:{match.group(2)}"
        if clock not in found:
            found.append(clock)
    return sorted(found) or ["10:00", "18:00"]


def next_open_times(hours, taken, count, now=None):
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    blocked = set(taken or [])
    clocks = hours or ["10:00", "18:00"]
    found = []
    for offset in range(120):
        day = (now + timedelta(days=offset)).date()
        for label in clocks:
            hour, minute = (int(part) for part in label.split(":"))
            moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)
            if moment <= now + timedelta(minutes=1):
                continue
            key = minute_key(moment)
            if key in blocked:
                continue
            found.append(moment)
            blocked.add(key)
            if len(found) >= count:
                return found
    return found


def move_post(db, post_id, day, account_id=None):
    """Move a draft or queued post onto another day. The clock time stays."""
    if not str(post_id).isdigit():
        return "That post can no longer be changed."
    if account_id is not None and not post_on_account(db, int(post_id), account_id):
        return "That post can no longer be changed."
    row = db.execute(
        "SELECT id, status, publish_at, account_id FROM post WHERE id = ?",
        (int(post_id),),
    ).fetchone()
    if row is None or row["status"] not in {"draft", "queued"}:
        return "Only a draft or a queued post can be moved."
    try:
        target = datetime.strptime(str(day or ""), "%Y-%m-%d").date()
    except ValueError:
        return "Pick a day on the calendar."
    current = parse_iso(row["publish_at"])
    if current is None:
        return "That post can no longer be changed."
    local = current.astimezone(IST)
    moved = datetime(target.year, target.month, target.day, local.hour, local.minute, tzinfo=IST)
    if moved <= datetime.now(IST) + timedelta(minutes=1):
        return "Pick a time that is still ahead."
    key = minute_key(moved)
    if key != minute_key(local):
        owner = int(row["account_id"] or 1)
        if key in taken_minutes(db, owner):
            return "That minute is already used."
        publish_at = moved.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        updated = db.execute(
            """
            UPDATE post SET publish_at = ?, updated_at = ?
            WHERE id = ? AND status IN ('draft', 'queued')
            """,
            (publish_at, now_iso(), int(post_id)),
        )
        if updated.rowcount != 1:
            db.rollback()
            return "Only a draft or a queued post can be moved."
        db.commit()
    return None


def taken_minutes(db, account_id=None):
    if account_id is None:
        rows = db.execute(
            "SELECT publish_at FROM post WHERE status != 'cancelled' AND publish_at IS NOT NULL"
        ).fetchall()
    else:
        rows = db.execute(
            """
            SELECT publish_at FROM post
            WHERE status != 'cancelled' AND publish_at IS NOT NULL AND account_id = ?
            """,
            (int(account_id),),
        ).fetchall()
    taken = set()
    for row in rows:
        moment = parse_iso(row["publish_at"])
        if moment is not None:
            taken.add(minute_key(moment))
    return taken


def drafted_sources(db, account_id=None):
    if account_id is None:
        rows = db.execute(
            "SELECT source_name FROM post WHERE status != 'cancelled' AND source_name != ''"
        ).fetchall()
    else:
        rows = db.execute(
            """
            SELECT source_name FROM post
            WHERE status != 'cancelled' AND source_name != '' AND account_id = ?
            """,
            (int(account_id),),
        ).fetchall()
    return {row["source_name"] for row in rows}


def best_labels_from_db(db, account_id=None):
    snapshot_id = account_id if account_id is not None else (selected_account_id(db) or 1)
    row = db.execute(
        "SELECT payload_json FROM metric_snapshot WHERE id = ?",
        (snapshot_id,),
    ).fetchone()
    if row is None:
        return []
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError:
        return []
    labels, _weekdays = best_time_summary((payload.get("instagram") or {}).get("posts") or [])
    return labels


def fill_reels(db, count, labels, slots, now=None, progress=None, account_id=None):
    try:
        wanted = int(count)
    except (TypeError, ValueError):
        wanted = 7
    wanted = max(1, min(wanted, 14))
    if account_id is None:
        account_id = selected_account_id(db)
    inbox = read_setting(db, "reel_inbox", account_id) or ""
    root, error = safe_reel_root(inbox)
    if error:
        return [], [{"file": "", "error": error}]
    if root is None:
        return [], [{"file": "", "error": "Set a reel folder first."}]
    names, error = list_reels(inbox, limit=None)
    if error:
        return [], [{"file": "", "error": error}]
    if not names:
        return [], [{"file": "", "error": "The reel folder has no videos."}]
    candidates = [name for name in names if name not in drafted_sources(db, account_id)]
    if not candidates:
        return [], [{"file": "", "error": "Every video in the folder already has a draft."}]
    mode = music_mode(db, account_id)
    if music_mix_on(db, account_id) and mode == "random":
        random.shuffle(candidates)
    hours = placement_hours(labels, slots)
    taken = taken_minutes(db, account_id)
    created = []
    skipped = []
    used_songs = []
    for name in candidates:
        if len(created) >= wanted:
            break
        moments = next_open_times(hours, taken, 1, now=now)
        if not moments:
            skipped.append({"file": name, "error": "No open time in the next few months."})
            break
        moment = moments[0]
        publish_at = moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        if progress:
            when = format_ist(publish_at)
            progress({
                "stage": "fill",
                "file": name,
                "done": len(created),
                "total": wanted,
                "when": when,
                "created": list(created),
                "skipped": list(skipped),
                **progress_fields("Saving the draft."),
            })
        post_id, draft_error = make_reel_draft(
            db, name, publish_at=publish_at, account_id=account_id, avoid_tracks=used_songs,
        )
        if draft_error:
            skipped.append({"file": name, "error": draft_error})
            continue
        taken.add(minute_key(moment))
        created.append({"file": name, "post_id": post_id, "when": format_ist(publish_at)})
    return created, skipped


def post_field(post, name, default=None):
    if post is None:
        return default
    try:
        keys = post.keys()
    except AttributeError:
        return default
    if name not in keys:
        return default
    value = post[name]
    return default if value is None else value


def outgoing_caption(post):
    text = combined_text(post_field(post, "hook", ""), post_field(post, "caption", ""))
    found = {item.lower() for item in re.findall(r"#([A-Za-z0-9_]+)", text)}
    extra = []
    for tag in (post_field(post, "tags", "") or "").split(","):
        cleaned = tag.strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+", cleaned) or cleaned.lower() in found:
            continue
        extra.append("#" + cleaned)
        found.add(cleaned.lower())
    if extra:
        suffix = " ".join(extra)
        text = f"{text}\n\n{suffix}" if text else suffix
    return text[:CAPTION_LIMIT]


def instagram_caption(post):
    """Instagram caption without the hashtag block. Those go out as the first comment."""
    return combined_text(post_field(post, "hook", ""), post_field(post, "caption", ""))[:CAPTION_LIMIT]


def trial_value(post):
    value = str(post_field(post, "trial", "") or "").strip()
    if value in {"manual", "performance"}:
        return value
    return ""


def trial_label(post):
    value = trial_value(post)
    if value == "manual":
        return "Trial"
    if value == "performance":
        return "Trial · shares if it does well"
    return ""


def trial_note(post):
    value = trial_value(post)
    if value == "manual":
        text = "Trial on Instagram, until you share it in the app."
    elif value == "performance":
        text = "Trial on Instagram. Instagram can share it if it does well."
    else:
        return ""
    if "facebook" in str(post_field(post, "networks", "") or "").split(","):
        text += " Facebook still publishes a normal Reel."
    return text


def ask_comment_on(post):
    return str(post_field(post, "ask_comment", 0) or "0") == "1"


def clean_comment_ask(raw):
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.replace("#", "").split())[:120]


def comment_ask_text(post):
    return clean_comment_ask(str(post_field(post, "comment_ask", "") or ""))


def instagram_publish_caption(post):
    """Caption sent to Instagram. A comment prompt keeps the question on its own line."""
    text = instagram_caption(post)
    if ask_comment_on(post):
        ask = comment_ask_text(post)
        if ask and ask.lower() not in text.lower():
            text = f"{text}\n{ask}".strip() if text else ask
    return text[:CAPTION_LIMIT]


def audience_marks(post):
    bits = []
    label = trial_label(post)
    if label:
        bits.append(f'<span class="mini">{html.escape(label)}</span>')
    if ask_comment_on(post):
        bits.append('<span class="mini">Asks for a comment</span>')
    return "".join(bits)


def trial_already_posted(db, post):
    """A trial has to be a new video. Match the source name of a Reel already published on this Page."""
    name = str(post_field(post, "source_name", "") or "").strip()
    if not name:
        return False
    post_id = int(post_field(post, "id", 0) or 0)
    account_id = post_field(post, "account_id", None)
    sql = """
        SELECT 1 FROM post
        JOIN delivery ON delivery.post_id = post.id
        WHERE post.source_name = ?
          AND post.id != ?
          AND delivery.network = 'instagram'
          AND delivery.status = 'published'
    """
    args = [name, post_id]
    if account_id:
        sql += " AND post.account_id = ?"
        args.append(int(account_id))
    return db.execute(sql, args).fetchone() is not None


def hashtag_comment(post):
    full = outgoing_caption(post)
    body = instagram_caption(post)
    if not body:
        extra = full.strip()
    elif full.startswith(body):
        extra = full[len(body):].strip()
    else:
        extra = ""
    if not extra.startswith("#"):
        return ""
    return extra[:2200]


def cover_offset(post):
    value = post_field(post, "cover_ms", None)
    if value is None or value == "":
        return None
    try:
        offset = int(value)
    except (TypeError, ValueError):
        return None
    if offset < 0:
        return None
    return offset


def write_thumb(key, data):
    if not data or not data.startswith(b"\xff\xd8") or not (32 <= len(data) <= MAX_THUMB):
        return None
    with THUMB_LOCK:
        THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
        name = thumb_digest(key) + ".jpg"
        path = THUMB_DIR / name
        path.write_bytes(data)
        os.chmod(path, 0o600)
    return name


def copy_post_frames(source_id, dest_id, frame_ms):
    if source_id == dest_id:
        return
    try:
        cover = thumb_file(f"cover:{source_id}")
        if cover:
            write_thumb(f"cover:{dest_id}", (THUMB_DIR / cover).read_bytes())
        parts = [part for part in (frame_ms or "").split(",") if part.strip()]
        for index in range(len(parts)):
            name = thumb_file(f"frame:{source_id}:{index}")
            if name:
                write_thumb(f"frame:{dest_id}:{index}", (THUMB_DIR / name).read_bytes())
    except OSError:
        return


def frame_offsets(seconds):
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        seconds = 1.0
    if seconds <= 0:
        seconds = 1.0
    last = max(seconds - 0.05, 0)
    points = [min(1.0, last)]
    for fraction in (0.2, 0.45, 0.7, 0.9):
        points.append(min(seconds * fraction, last))
    found = []
    for point in points:
        ms = int(round(point * 1000))
        if ms not in found:
            found.append(ms)
        if len(found) == 5:
            break
    return found or [0]


def grab_frame_bytes(path, ms):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
    tmp = THUMB_DIR / (".frame-" + secrets.token_hex(6) + ".jpg")
    try:
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-y",
                "-ss", f"{max(0, int(ms)) / 1000:.3f}",
                "-i", str(path),
                "-frames:v", "1",
                "-update", "1",
                "-vf", "scale=480:-2",
                "-q:v", "5",
                str(tmp),
            ],
            check=False,
            timeout=20,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        data = tmp.read_bytes() if tmp.is_file() else b""
    except (subprocess.SubprocessError, OSError):
        data = b""
    finally:
        if tmp.is_file():
            tmp.unlink()
    if data.startswith(b"\xff\xd8") and 32 <= len(data) <= MAX_THUMB:
        return data
    return None


def grab_frames(path):
    path = Path(path)
    if not path.is_file():
        return []
    frames = []
    for ms in frame_offsets(media_seconds(path) or 1):
        data = grab_frame_bytes(path, ms)
        if data:
            frames.append((ms, data))
    return frames


def speech_excerpt(path):
    if not file_has_audio(path):
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
    dest = THUMB_DIR / (".speech-" + secrets.token_hex(6) + ".wav")
    try:
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-y",
                "-ss", "1", "-t", "12",
                "-i", str(path),
                "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le",
                str(dest),
            ],
            check=False,
            capture_output=True,
            timeout=30,
        )
        data = dest.read_bytes() if dest.is_file() else b""
    except (subprocess.SubprocessError, OSError):
        data = b""
    finally:
        if dest.is_file():
            dest.unlink()
    if data.startswith(b"RIFF") and b"WAVE" in data[:16] and len(data) > 44:
        return data
    return None


def transcribe_speech(wav_bytes):
    """Words spoken in the excerpt. Empty when Whisper is not installed."""
    try:
        model_ready = WHISPER_BIN.is_file() and WHISPER_MODEL.is_file() and WHISPER_MODEL.stat().st_size == WHISPER_BYTES
    except OSError:
        model_ready = False
    if not wav_bytes or len(wav_bytes) < 8000 or not model_ready:
        return ""
    work = Path(tempfile.mkdtemp(prefix="pp-whisper-"))
    wav = work / "speech.wav"
    try:
        wav.write_bytes(wav_bytes)
        result = subprocess.run(
            [
                str(WHISPER_BIN), "-m", str(WHISPER_MODEL), "-f", str(wav),
                "-np", "-nt", "-l", "auto", "-ng", "-t", "4",
            ],
            check=False,
            capture_output=True,
            timeout=90,
            env={**os.environ, "LD_LIBRARY_PATH": str(WHISPER_BIN.parent)},
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    finally:
        shutil.rmtree(work, ignore_errors=True)
    text = (result.stdout or b"").decode(errors="replace")
    return " ".join(text.split())[:800]


def image_dhash(data):
    if not data:
        return ""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return ""
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        return ""
    small = cv2.resize(image, (9, 8), interpolation=cv2.INTER_AREA)
    diff = small[:, 1:] > small[:, :-1]
    value = 0
    for bit in diff.flatten():
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def hash_distance(left, right):
    try:
        return (int(str(left), 16) ^ int(str(right), 16)).bit_count()
    except (TypeError, ValueError):
        return 64


def reel_frame_hash(path):
    seconds = media_seconds(path) or 1
    data = grab_frame_bytes(path, int(max(seconds, 0) * 500)) or grab_frame_bytes(path, 0)
    return image_dhash(data)


def reel_hash_taken(db, account_id, digest, except_id=None):
    if not digest or account_id is None:
        return False
    rows = db.execute(
        """
        SELECT id, frame_hash FROM post
        WHERE status != 'cancelled' AND frame_hash != '' AND account_id = ?
        """,
        (int(account_id),),
    ).fetchall()
    for row in rows:
        if except_id is not None and int(row["id"]) == int(except_id):
            continue
        if hash_distance(digest, row["frame_hash"]) <= HASH_CLOSE:
            return True
    return False


def parse_silence_edges(text, duration):
    """Leading and trailing quiet, in seconds. Middle quiet stays."""
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        return 0.0, 0.0
    starts = [float(item) for item in re.findall(r"silence_start:\s*([0-9.]+)", text or "")]
    ends = [float(item) for item in re.findall(r"silence_end:\s*([0-9.]+)", text or "")]
    lead = 0.0
    trail = 0.0
    for index, start in enumerate(starts):
        end = ends[index] if index < len(ends) else duration
        if start <= 0.08:
            lead = max(lead, end)
        if end >= duration - 0.08:
            trail = max(trail, duration - start)
    if lead < 0.35:
        lead = 0.0
    if trail < 0.35:
        trail = 0.0
    if duration - lead - trail < 1:
        return 0.0, 0.0
    return lead, trail


def trim_edge_silence(path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return ""
    seconds = media_seconds(path)
    if not seconds or seconds < 2:
        return ""
    try:
        result = subprocess.run(
            [
                ffmpeg, "-nostdin", "-i", str(path),
                "-af", "silencedetect=noise=-35dB:d=0.35",
                "-f", "null", "-",
            ],
            check=False,
            capture_output=True,
            timeout=60,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    log = (result.stderr or b"").decode(errors="replace")
    lead, trail = parse_silence_edges(log, seconds)
    if lead <= 0 and trail <= 0:
        return ""
    try:
        rewrite_kept(path, [(lead, max(lead + 0.2, seconds - trail))])
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        return ""
    where = " and ".join(part for part, flag in (("the start", lead), ("the end", trail)) if flag)
    return f"Trimmed quiet at {where}."


def parse_model_json(message):
    if isinstance(message, dict):
        return message
    text = str(message or "").strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        text = match.group(0)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise RuntimeError("The model did not return cover text.") from error
    if not isinstance(parsed, dict):
        raise RuntimeError("The model did not return cover text.")
    return parsed


def ollama_chat(prompt, images):
    encoded = [base64.b64encode(item).decode("ascii") for item in (images or []) if item]
    payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "format": "json",
        "think": False,
        "messages": [{"role": "user", "content": prompt, "images": encoded}],
    }
    request = Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    reply_first = bool(getattr(_REPLY_FIRST, "on", False))
    with MODEL_GATE.hold(reply=reply_first):
        try:
            with urlopen(request, timeout=OLLAMA_TIMEOUT) as response:
                body = json.loads(response.read().decode(errors="replace"))
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as error:
            raise RuntimeError(scrub(error)) from None
    content = ""
    if isinstance(body, dict):
        content = (body.get("message") or {}).get("content") or ""
    return parse_model_json(content)


def cover_prompt(count):
    return (
        "You are choosing the clearest cover frame for an Instagram Reel. "
        f"There are {int(count)} frames, numbered from 0 in the order they are attached. "
        "Pick the sharpest frame that shows a person or the main subject. "
        'Reply with JSON only: {"frame": 0}'
    )


DEFAULT_CAPTION_ASK = "Write a short Instagram Reel."


def caption_ask(prompt):
    text = " ".join((prompt or "").split())[:800]
    return text or DEFAULT_CAPTION_ASK


def stored_caption_prompt(db, account_id):
    return read_setting(db, "caption_prompt", account_id) or ""


def caption_prompt_notice(db, account_id):
    return ""


BRAND_FIELDS = ("brand_name", "industry", "audience", "personality", "tone", "languages", "avoid_words", "cta", "hashtags")


def get_brand_profile(db, account_id):
    row = db.execute(
        "SELECT * FROM brand_profile WHERE account_id = ?", (int(account_id),)
    ).fetchone()
    if row is None:
        return {field: "" for field in BRAND_FIELDS}
    return {field: str(row[field] or "") for field in BRAND_FIELDS}


def save_brand_profile(db, workspace_id, account_id, values):
    current = get_brand_profile(db, account_id)
    clean = {}
    for field in BRAND_FIELDS:
        clean[field] = " ".join(str((values or {}).get(field) or "").split())[:500]
    moment = now_iso()
    db.execute(
        """
        INSERT INTO brand_profile (
            workspace_id, account_id, brand_name, industry, audience, personality,
            tone, languages, avoid_words, cta, hashtags, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(workspace_id, account_id) DO UPDATE SET
            brand_name = excluded.brand_name, industry = excluded.industry,
            audience = excluded.audience, personality = excluded.personality,
            tone = excluded.tone, languages = excluded.languages,
            avoid_words = excluded.avoid_words, cta = excluded.cta,
            hashtags = excluded.hashtags, updated_at = excluded.updated_at
        """,
        (
            int(workspace_id or 1), int(account_id), clean["brand_name"], clean["industry"],
            clean["audience"], clean["personality"], clean["tone"], clean["languages"],
            clean["avoid_words"], clean["cta"], clean["hashtags"], moment, moment,
        ),
    )
    db.commit()
    return clean


def brand_profile_text(db, account_id):
    profile = get_brand_profile(db, account_id)
    bits = []
    if profile["brand_name"]:
        bits.append("Brand: " + profile["brand_name"] + ".")
    if profile["industry"]:
        bits.append("Industry: " + profile["industry"] + ".")
    if profile["audience"]:
        bits.append("Audience: " + profile["audience"] + ".")
    if profile["personality"]:
        bits.append("Personality: " + profile["personality"] + ".")
    if profile["tone"]:
        bits.append("Voice: " + profile["tone"] + ".")
    if profile["languages"]:
        bits.append("Languages: " + profile["languages"] + ".")
    if profile["avoid_words"]:
        bits.append("Avoid these words or claims: " + profile["avoid_words"] + ".")
    if profile["cta"]:
        bits.append("Preferred call to action: " + profile["cta"] + ".")
    if profile["hashtags"]:
        bits.append("Preferred hashtags: " + profile["hashtags"] + ".")
    return " ".join(bits)[:1600]


BRAND_SOURCE_KINDS = ("note", "faq", "product", "brief", "reference")
BRAND_SOURCE_MAX_CHARS = 200_000
BRAND_SOURCE_MAX_BYTES = 5 * 1024 * 1024
BRAND_SOURCE_TEXT_SUFFIXES = {".txt", ".text", ".md", ".markdown", ".csv", ".json", ".srt"}
BRAND_SOURCE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "you",
    "are", "was", "were", "our", "their", "they", "them", "but", "not", "all",
    "can", "will", "have", "has", "had", "about", "what", "when", "where", "who",
    "how", "why", "use", "using", "make", "made", "each", "every", "any", "may",
})


def brand_source_kind(value):
    text = str(value or "").strip().lower()
    return text if text in BRAND_SOURCE_KINDS else "note"


def account_workspace_id(db, account_id, default=1):
    row = db.execute(
        "SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)
    ).fetchone()
    if row is not None:
        return int(row["workspace_id"] or default or 1)
    scope = current_workspace_id()
    return int(scope or default or 1)


def brand_source_text(upload):
    """Read a brand document as UTF-8 text. PDFs need pdftotext."""
    filename = str((upload or {}).get("filename") or "")
    suffix = Path(filename).suffix.lower()
    data = (upload or {}).get("data") or b""
    if not data:
        raise ValueError("Choose a document with text.")
    if len(data) > BRAND_SOURCE_MAX_BYTES:
        raise ValueError("That document is larger than 5 MB.")
    if suffix == ".pdf":
        try:
            result = subprocess.run(
                ["pdftotext", "-", "-"], input=data, capture_output=True, timeout=30
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Could not read that PDF. Save it as text and try again.")
        if result.returncode != 0:
            raise ValueError("Could not read text from that PDF.")
        text = result.stdout.decode("utf-8", errors="replace")
    elif suffix in BRAND_SOURCE_TEXT_SUFFIXES:
        text = data.decode("utf-8", errors="replace")
    else:
        raise ValueError("Use a PDF, txt, md, csv, json, or srt document.")
    text = text.replace("\x00", "").strip()
    if not text:
        raise ValueError("That document has no readable text.")
    if len(text) > BRAND_SOURCE_MAX_CHARS:
        raise ValueError("That document is longer than 200,000 characters.")
    return text, Path(filename).name


def list_brand_sources(db, workspace_id, account_id):
    rows = db.execute(
        """
        SELECT id, workspace_id, account_id, title, kind, filename, chars, created_at, updated_at
        FROM brand_source
        WHERE workspace_id = ? AND account_id = ?
        ORDER BY updated_at DESC, id DESC
        """,
        (int(workspace_id), int(account_id)),
    ).fetchall()
    return [dict(row) for row in rows]


def get_brand_source(db, workspace_id, account_id, source_id):
    row = db.execute(
        """
        SELECT * FROM brand_source
        WHERE id = ? AND workspace_id = ? AND account_id = ?
        """,
        (int(source_id), int(workspace_id), int(account_id)),
    ).fetchone()
    return dict(row) if row is not None else None


def save_brand_source(db, workspace_id, account_id, title, kind, body, filename=""):
    text = str(body or "").replace("\x00", "").strip()
    if not text:
        raise ValueError("Add the source text or choose a document.")
    if len(text) > BRAND_SOURCE_MAX_CHARS:
        raise ValueError("That source is longer than 200,000 characters.")
    title = " ".join(str(title or "").split())[:160]
    filename = Path(str(filename or "")).name[:200]
    if not title:
        title = Path(filename).stem[:160] if filename else "Untitled source"
    moment = now_iso()
    cursor = db.execute(
        """
        INSERT INTO brand_source (
            workspace_id, account_id, title, kind, filename, body, chars, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(workspace_id), int(account_id), title, brand_source_kind(kind),
            filename, text, len(text), moment, moment,
        ),
    )
    db.commit()
    return int(cursor.lastrowid or 0)


def delete_brand_source(db, workspace_id, account_id, source_id):
    cursor = db.execute(
        "DELETE FROM brand_source WHERE id = ? AND workspace_id = ? AND account_id = ?",
        (int(source_id), int(workspace_id), int(account_id)),
    )
    db.commit()
    return cursor.rowcount > 0


def brand_source_terms(text):
    words = re.findall(r"[a-z0-9]+", str(text or "").casefold())
    seen = []
    for word in words:
        if len(word) < 3 or word in BRAND_SOURCE_STOPWORDS or word in seen:
            continue
        seen.append(word)
        if len(seen) >= 80:
            break
    return seen


def brand_source_excerpt(body, terms, size=320):
    text = " ".join(str(body or "").split())
    if not text:
        return ""
    low = text.casefold()
    pos = -1
    for term in terms:
        pos = low.find(term)
        if pos >= 0:
            break
    if pos < 0:
        return text[:size]
    start = max(0, pos - 90)
    end = min(len(text), start + size)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def brand_knowledge_text(db, account_id, query="", limit=1800):
    """Retrieve this Page's approved sources. Other Pages and workspaces never match."""
    if account_id is None:
        return ""
    workspace_id = account_workspace_id(db, account_id)
    rows = db.execute(
        """
        SELECT id, title, kind, body, updated_at FROM brand_source
        WHERE workspace_id = ? AND account_id = ?
        ORDER BY updated_at DESC, id DESC
        """,
        (int(workspace_id), int(account_id)),
    ).fetchall()
    if not rows:
        return ""
    terms = brand_source_terms(query)
    scored = []
    for row in rows:
        title = str(row["title"] or "").casefold()
        body = str(row["body"] or "").casefold()
        if terms:
            score = sum(6 for term in terms if term in title)
            score += sum(min(body.count(term), 5) for term in terms)
            if score == 0:
                continue
        else:
            score = 1
        scored.append((score, str(row["updated_at"] or ""), int(row["id"]), row))
    scored.sort(key=lambda item: (item[1], item[2]), reverse=True)
    scored.sort(key=lambda item: item[0], reverse=True)
    parts = []
    used = 0
    for _score, _when, _source_id, row in scored:
        excerpt = brand_source_excerpt(row["body"], terms)
        block = f"[{row['title'] or 'Source'}] {excerpt}"
        remaining = int(limit) - used
        if remaining < 80:
            break
        if len(block) > remaining:
            block = block[:remaining].rstrip()
        parts.append(block)
        used += len(block) + 1
    return " ".join(parts)[:int(limit)]


def render_plan(current, usage, notice="", can_change=True):
    current_key = plans.plan_key(current)
    current_spec = plans.plan_spec(current_key)
    over = [
        plans.METRIC_LABELS[metric]
        for metric in plans.METRICS
        if int(usage.get(metric, 0)) > int(current_spec[metric])
    ]
    usage_cards = "".join(
        f'<div class="plan-usage"><span>{html.escape(plans.METRIC_LABELS[metric])}</span>'
        f'<b>{int(usage.get(metric, 0))} / {int(current_spec[metric])}</b>'
        f'<div class="usage"><span style="width:{min(100, int(usage.get(metric, 0)) * 100 / max(1, int(current_spec[metric]))):.0f}%"></span></div></div>'
        for metric in plans.METRICS
    )
    cards = []
    for key, spec in plans.PLANS.items():
        badge = ""
        if key == current_key:
            badge = '<span class="chip chip-ok"><span class="dot"></span>Current plan</span>'
        elif key == "pro":
            badge = '<span class="chip chip-accent"><span class="dot"></span>Recommended</span>'
        if key == current_key:
            action = '<span class="plan-current">Current plan</span>'
        elif can_change:
            label = "Upgrade to Pro" if key == "pro" else f'Choose {spec["label"]}'
            primary = " btn-primary" if key == "pro" else ""
            action = (
                '<form method="post" action="/settings/plan">'
                f'<input type="hidden" name="plan" value="{key}">'
                f'<button class="btn{primary}" type="submit">{html.escape(label)}</button>'
                '</form>'
            )
        else:
            action = '<p class="hint">Only an owner or admin can change the plan.</p>'
        features = "".join(
            f'<li>{html.escape(plans.METRIC_LABELS[metric]).capitalize()}: {int(spec[metric]):,}</li>'
            for metric in plans.METRICS
        )
        cards.append(
            f'<article class="plan-card{" recommended" if key == "pro" else ""}">'
            f'<div class="plan-top"><b>{html.escape(spec["label"])}</b>{badge}</div>'
            f'<div class="price">{html.escape(spec["price"])}</div>'
            f'<p class="hint">{html.escape(spec["note"])}</p>'
            f'<ul>{features}</ul>{action}</article>'
        )
    warning = ""
    if over:
        warning = (
            '<div class="callout warn">This workspace is above the current plan for '
            + html.escape(", ".join(over))
            + '. Existing content is kept. New items are blocked until usage is under the limit or the plan is raised.</div>'
        )
    return f"""
    <div class="page-head"><div><h1>Plan and usage</h1>
      <p class="sub">{html.escape(current_spec["label"])} plan · changing a plan never deletes content</p></div>
      <div class="head-actions"><a class="pill" href="/settings/workspaces">Workspace settings</a></div>
    </div>
    {f'<p class="hint">{html.escape(notice)}</p>' if notice else ''}
    {warning}
    <section class="panel"><h2>Current usage</h2><div class="plan-usage-grid">{usage_cards}</div></section>
    <div class="plan-grid">{''.join(cards)}</div>
    """


def render_brand(account, profile, sources, notice="", caption_prompt=""):
    fields = "".join(
        f'<label class="field">{label}<input type="text" name="{field}" maxlength="500" value="{html.escape(profile[field], quote=True)}"></label>'
        for field, label in (
            ("brand_name", "Brand name"), ("industry", "Industry"),
            ("audience", "Audience"), ("personality", "Personality"),
            ("tone", "Voice and tone"), ("languages", "Languages"),
            ("avoid_words", "Avoid words or claims"), ("cta", "Preferred CTA"),
            ("hashtags", "Preferred hashtags"),
        )
    )
    source_cards = []
    for source in sources:
        source_cards.append(
            f'<article class="source-card">'
            f'<div><span class="section-label">{html.escape(source["kind"])}</span>'
            f'<b>{html.escape(source["title"])}</b>'
            f'<span class="hint">{int(source["chars"]):,} characters'
            + (f' · {html.escape(source["filename"])}' if source["filename"] else "")
            + '</span></div>'
            '<div class="row">'
            f'<a class="pill" href="/settings/brand/source?id={int(source["id"])}">View</a>'
            '<form method="post" action="/settings/brand/source/delete">'
            f'<input type="hidden" name="source_id" value="{int(source["id"])}">'
            '<button class="pill btn-danger" type="submit">Delete</button></form>'
            '</div></article>'
        )
    kind_options = "".join(
        f'<option value="{kind}">{kind.title()}</option>' for kind in BRAND_SOURCE_KINDS
    )
    page_name = html.escape(account["page_name"] if account else "No Page selected")
    notice_html = f'<p class="hint">{html.escape(notice)}</p>' if notice else ""
    tone = profile.get("tone") or "warm and confident"
    audience = profile.get("audience") or "your audience"
    brand_name = profile.get("brand_name") or "this Page"
    preferred_tags = clean_tags(profile.get("hashtags") or "")[:3] or ["outfit", "style", "summer"]
    tag_chips = "".join(f'<span class="chip"><span class="dot"></span>{html.escape(tag)}</span>' for tag in preferred_tags)
    preview = f"""
    <section class="panel brand-preview">
      <h2>Live preview</h2>
      <p class="hint">How AI will write for this Page.</p>
      <div class="preview-card">
        <span class="section-label">Hook</span>
        <p>POV: the {html.escape(tone)} moment everyone stopped for.</p>
        <span class="section-label">Caption</span>
        <p>{html.escape(brand_name)} for {html.escape(audience)}. Save this for your next idea.</p>
        <span class="section-label">Tags</span>
        <div class="row">{tag_chips}</div>
      </div>
    </section>"""
    knowledge = f"""
    <section class="panel"><h2>Brand knowledge</h2>
      <p class="hint">{page_name} · approved sources are retrieved for this Page only. Prepare, AI ideas, and Write with AI use the most relevant excerpts.</p>
      {''.join(source_cards) or '<p class="hint">No sources yet. Add a FAQ, product document, or brief below.</p>'}
      <form method="post" action="/settings/brand/source" enctype="multipart/form-data">
        <label class="field">Title<input type="text" name="title" maxlength="160" placeholder="Product FAQ"></label>
        <label class="field">Type<select name="kind">{kind_options}</select></label>
        <label class="field">Paste text<textarea name="body" rows="6" maxlength="200000" placeholder="Approved facts, answers, or product details."></textarea></label>
        <label class="field">Or choose a document<input type="file" name="document" accept=".pdf,.txt,.md,.markdown,.csv,.json,.srt"></label>
        <p class="hint">PDF, txt, md, csv, json, or srt. Up to 200,000 characters. A document title is used when the title is blank.</p>
        <button type="submit">Add source</button>
      </form>
    </section>"""
    return f"""
    <div class="page-head"><div><h1>Brand</h1>
      <p class="sub">{page_name} · this profile is used only for this Page’s captions and ideas</p></div>
    </div>
    <div class="two-col brand-grid">
      <div>
        <section class="panel"><h2>Brand profile</h2>
          {notice_html}
          <form method="post" action="/settings/brand">
            <div class="brand-fields">{fields}</div>
            <button type="submit">Save brand profile</button>
          </form>
        </section>
        <section class="panel"><h2>Caption prompt</h2>
          <p class="hint">Tell Prepare what kind of caption to write. Leave it empty for the usual short Reel caption.</p>
          <form method="post" action="/planner/settings">
            <input type="hidden" name="action" value="caption_prompt">
            <input type="hidden" name="next" value="/settings/brand">
            <label class="field">Prompt
              <textarea name="caption_prompt" maxlength="800" placeholder="One short line, then a sentence about what is on screen.">{html.escape(caption_prompt or "")}</textarea>
            </label>
            <button type="submit">Save prompt</button>
          </form>
          <form method="post" action="/planner/settings">
            <input type="hidden" name="action" value="caption_prompt">
            <input type="hidden" name="next" value="/settings/brand">
            <input type="hidden" name="clear" value="1">
            <button class="quiet" type="submit">Clear prompt</button>
          </form>
        </section>
        {knowledge}
      </div>
      <div>{preview}</div>
    </div>"""


def render_brand_source(account, source):
    page_name = html.escape(account["page_name"] if account else "No Page selected")
    filename = (' · ' + html.escape(source["filename"])) if source["filename"] else ''
    return f"""
    <section class="panel"><h1>{html.escape(source["title"])}</h1>
      <p class="hint">{page_name} · {html.escape(source["kind"])} · {int(source["chars"]):,} characters{filename}</p>
      <p class="hint">Updated {html.escape(format_ist(source["updated_at"]))}</p>
      <pre style="white-space:pre-wrap;word-break:break-word">{html.escape(source["body"])}</pre>
      <form method="post" action="/settings/brand/source/delete">
        <input type="hidden" name="source_id" value="{int(source["id"])}">
        <button class="pill" type="submit">Delete source</button>
      </form>
      <p><a href="/settings/brand">Back to Brand</a></p>
    </section>"""


def caption_prompt(instruction, liked, spoken="", brand="", knowledge=""):
    liked_line = ""
    if liked:
        liked_line = "These hashtags already earned likes on this account: " + " ".join(f"#{tag}" for tag in liked) + ". "
    spoken_line = ""
    if (spoken or "").strip():
        spoken_line = "Words spoken in the reel: " + " ".join(spoken.split())[:800] + " "
    return (
        caption_ask(instruction)
        + " "
        + liked_line
        + spoken_line
        + (("Brand rules: " + brand + " ") if brand else "")
        + (("Approved brand sources: " + knowledge + " ") if knowledge else "")
        + "Use the cover image and the short audio clip when they are attached. "
        'Reply with JSON only: {"hook": "", "caption": "", "tags": ["tag"], "ask": ""}. '
        "hook is one short line. caption is the post text without repeating the hook. "
        "tags are words without the # sign, at most 8. "
        "ask is one short question people can answer in a comment. It is not a hashtag."
    )


def match_prompt(hook, caption):
    return (
        "You are checking an Instagram caption against the attached frames. "
        "matches is false only when the words describe a place, object, or action that is not in the frames. "
        'Reply with JSON only: {"matches": true}\n\n'
        f"Hook: {hook}\nCaption: {caption}"
    )


def caption_matches(verdict):
    if not isinstance(verdict, dict) or "matches" not in verdict:
        return True
    value = verdict.get("matches")
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no"}
    return bool(value)


def liked_tags(db, account_id=None):
    if account_id is None:
        rows = db.execute(
            """
            SELECT post.tags AS tags, post.caption AS caption
            FROM post
            JOIN delivery ON delivery.post_id = post.id
            WHERE COALESCE(delivery.likes, 0) > 0
            """
        ).fetchall()
    else:
        rows = db.execute(
            """
            SELECT post.tags AS tags, post.caption AS caption
            FROM post
            JOIN delivery ON delivery.post_id = post.id
            WHERE COALESCE(delivery.likes, 0) > 0 AND post.account_id = ?
            """,
            (int(account_id),),
        ).fetchall()
    found = []
    for row in rows:
        for item in clean_tags(row["tags"] or ""):
            if item not in found:
                found.append(item)
        for match in re.findall(r"#([A-Za-z0-9_]+)", row["caption"] or ""):
            for item in clean_tags(match):
                if item not in found:
                    found.append(item)
        if len(found) >= 16:
            break
    return found[:16]


def merge_tags(model_tags, liked):
    bits = []
    if isinstance(model_tags, list):
        bits.extend(str(item) for item in model_tags)
    elif isinstance(model_tags, str):
        bits.append(model_tags)
    bits.extend(liked or [])
    return clean_tags(" ".join(bits))


def chosen_index(value, count):
    try:
        index = int(value)
    except (TypeError, ValueError):
        return 0
    if index < 0 or index >= count:
        return 0
    return index


def clip_caption(hook, caption):
    hook = hook or ""
    caption = caption or ""
    if len(combined_text(hook, caption)) <= CAPTION_LIMIT:
        return hook, caption
    hook_text = hook.strip()
    caption_text = caption.strip()
    if hook_text and caption_text:
        room = CAPTION_LIMIT - len(hook_text) - 1
        if room < 0:
            return hook_text[:CAPTION_LIMIT], ""
        return hook, caption_text[:room]
    if hook_text:
        return hook_text[:CAPTION_LIMIT], ""
    return "", caption_text[:CAPTION_LIMIT]


def store_prepare_fields(db, post_id, hook, caption, tags, cover_ms, frame_ms, note, comment_ask=""):
    """Save model text onto a draft. Text the user already typed is left alone."""
    current = db.execute(
        "SELECT hook, caption, tags, cover_ms, frame_ms, status, comment_ask FROM post WHERE id = ?",
        (post_id,),
    ).fetchone()
    if current is None or current["status"] != "draft":
        db.rollback()
        return False
    hook_is_user = bool((current["hook"] or "").strip())
    caption_is_user = bool((current["caption"] or "").strip())
    if hook_is_user:
        hook = current["hook"]
    if caption_is_user:
        caption = current["caption"]
    if not caption_is_user:
        hook, caption = clip_caption(hook, caption)
    elif not hook_is_user and len(combined_text(hook, caption)) > CAPTION_LIMIT:
        hook = ""
    if (current["tags"] or "").strip():
        tags = current["tags"]
    if (current["comment_ask"] or "").strip():
        comment_ask = current["comment_ask"]
    else:
        comment_ask = clean_comment_ask(comment_ask)
    if current["cover_ms"] is not None:
        cover_ms = current["cover_ms"]
    if not (frame_ms or "").strip() and (current["frame_ms"] or "").strip():
        frame_ms = current["frame_ms"]
    cursor = db.execute(
        """
        UPDATE post SET
            hook = ?, caption = ?, tags = ?, cover_ms = ?, frame_ms = ?,
            prepare_note = ?, comment_ask = ?, updated_at = ?
        WHERE id = ? AND status = 'draft'
        """,
        (hook or "", caption or "", tags or "", cover_ms, frame_ms or "", note or "", comment_ask or "", now_iso(), post_id),
    )
    if cursor.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    approvals.note_material_change(db, post_id)
    return True


_FACE_DETECTOR = None


def yunet_detector(width, height):
    global _FACE_DETECTOR
    import cv2
    if not YUNET_PATH.is_file():
        raise RuntimeError("The face model is missing.")
    if _FACE_DETECTOR is None:
        _FACE_DETECTOR = cv2.FaceDetectorYN.create(
            str(YUNET_PATH), "", (int(width), int(height)), 0.8, 0.3, 5000,
        )
    _FACE_DETECTOR.setInputSize((int(width), int(height)))
    return _FACE_DETECTOR


def align_frame(image):
    import cv2
    height, width = image.shape[:2]
    width = max(32, (width // 32) * 32)
    height = max(32, (height // 32) * 32)
    if (image.shape[1], image.shape[0]) != (width, height):
        image = cv2.resize(image, (width, height))
    return image


def detect_face_rows(frame):
    _count, rows = yunet_detector(frame.shape[1], frame.shape[0]).detect(frame)
    if rows is None or len(rows) == 0:
        return []
    return [tuple(float(item) for item in row) for row in rows]


def face_is_clear(frame, row):
    box_x, box_y, box_w, box_h = (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
    score = float(row[14]) if len(row) > 14 else 1.0
    width, height = frame.shape[1], frame.shape[0]
    clipped_x = box_x <= 1 or box_x + box_w >= width - 1
    clipped_y = box_y <= 1 or box_y + box_h >= height - 1
    tiny = box_w < width * 0.08 or box_h < height * 0.08
    return not (score < 0.85 or tiny or (clipped_x and clipped_y))


def sample_kind(image):
    """Cover frames still use one sample. 'bad' here means that still shows two faces."""
    frame = align_frame(image)
    rows = detect_face_rows(frame)
    if not rows:
        return "odd"
    if len(rows) >= 2:
        return "bad"
    if face_is_clear(frame, rows[0]):
        return "clear"
    return "odd"


def unit_vector(values):
    try:
        total = sum(float(item) * float(item) for item in values) ** 0.5
    except (TypeError, ValueError):
        return None
    if total < 1e-6:
        return None
    return tuple(float(item) / total for item in values)


def vector_dot(left, right):
    if not left or not right or len(left) != len(right):
        return -1.0
    return sum(a * b for a, b in zip(left, right))


def blend_unit(mean, vector, count):
    mixed = tuple((((count - 1) * left) + right) / count for left, right in zip(mean, vector))
    return unit_vector(mixed) or mean


def box_iou(left, right):
    lx, ly, lw, lh = left
    rx, ry, rw, rh = right
    x1 = max(lx, rx)
    y1 = max(ly, ry)
    x2 = min(lx + lw, rx + rw)
    y2 = min(ly + lh, ry + rh)
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (lw * lh) + (rw * rh) - inter
    if union <= 0:
        return 0.0
    return inter / union


def centers_close(left, right):
    if not left or not right:
        return False
    lx, ly, lw, lh = left
    rx, ry, rw, rh = right
    gap = max(lw, lh, rw, rh, 1.0) * 1.25
    dx = (lx + lw / 2) - (rx + rw / 2)
    dy = (ly + lh / 2) - (ry + rh / 2)
    return dx * dx + dy * dy <= gap * gap


def face_chip(frame, row):
    import cv2
    import numpy as np
    height, width = frame.shape[:2]
    try:
        src = np.array(
            [[float(row[4 + (2 * point)]), float(row[5 + (2 * point)])] for point in range(5)],
            dtype=np.float32,
        )
        template = np.array(
            [[11.0, 13.0], [21.0, 13.0], [16.0, 18.0], [12.5, 23.5], [19.5, 23.5]],
            dtype=np.float32,
        )
        usable = bool(np.isfinite(src).all()) and float(np.linalg.norm(src[0] - src[1])) >= 2
    except (TypeError, ValueError, IndexError):
        usable = False
        src = None
        template = None
    chip = None
    if usable:
        try:
            matrix, _inliers = cv2.estimateAffinePartial2D(src, template, method=cv2.LMEDS)
        except cv2.error:
            matrix = None
        if matrix is not None:
            chip = cv2.warpAffine(frame, matrix, (32, 32), flags=cv2.INTER_LINEAR)
    if chip is None or getattr(chip, "size", 0) == 0:
        x, y, w, h = (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
        if w < 2 or h < 2:
            return None
        left = max(0, int(x))
        top = max(0, int(y))
        right = min(width, int(x + w))
        bottom = min(height, int(y + h))
        if right - left < 2 or bottom - top < 2:
            return None
        chip = cv2.resize(frame[top:bottom, left:right], (32, 32), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(chip, cv2.COLOR_BGR2GRAY) if len(chip.shape) == 3 else chip
    small = cv2.resize(gray, (16, 16), interpolation=cv2.INTER_AREA)
    return unit_vector(float(item) - float(small.mean()) for item in small.reshape(-1))


def describe_faces(image):
    frame = align_frame(image)
    found = []
    for row in detect_face_rows(frame):
        box = (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
        found.append({
            "vector": face_chip(frame, row),
            "clear": face_is_clear(frame, row),
            "area": max(0.0, box[2] * box[3]),
            "box": box,
        })
    return found


def assign_face_ids(frames):
    """Group faces across the reel. Two separated faces in one sample stay different people."""
    means = []
    last_boxes = []
    assigned = []
    areas = []
    for faces in frames:
        ids = []
        frame_areas = []
        used = {}
        for face in faces or []:
            vector = unit_vector(face.get("vector") or ())
            box = tuple(face.get("box") or (0, 0, 0, 0))
            area = float(face.get("area") or 0)
            best = None
            best_score = -1.0
            if vector is not None:
                for index, mean in enumerate(means):
                    if index in used and box_iou(used[index], box) < SAME_BOX_IOU:
                        continue
                    threshold = FACE_TRACK if centers_close(last_boxes[index], box) else FACE_MATCH
                    score = vector_dot(mean, vector)
                    if score >= threshold and score > best_score:
                        best = index
                        best_score = score
            if vector is None or best is None:
                if vector is None:
                    ids.append(None)
                else:
                    means.append(vector)
                    last_boxes.append(box)
                    ids.append(len(means) - 1)
                    used[len(means) - 1] = box
            else:
                means[best] = blend_unit(means[best], vector, sum(1 for prior in assigned for ident in prior if ident == best) + 1)
                last_boxes[best] = box
                ids.append(best)
                used[best] = box
            frame_areas.append(area)
        assigned.append(ids)
        areas.append(frame_areas)
    return assigned, areas


def dominant_face_id(assigned, areas):
    hits = {}
    size = {}
    for ids, frame_areas in zip(assigned, areas):
        seen = {}
        for ident, area in zip(ids, frame_areas):
            if ident is None:
                continue
            seen[ident] = max(seen.get(ident, 0.0), area)
        for ident, area in seen.items():
            hits[ident] = hits.get(ident, 0) + 1
            size[ident] = size.get(ident, 0.0) + area
    if not hits:
        return None
    return max(hits, key=lambda ident: (hits[ident], size.get(ident, 0.0)))


def label_reel_faces(frames):
    """One face for the reel. A sample that shows anyone else is bad."""
    readable = [[] if frame is None else frame for frame in frames]
    assigned, areas = assign_face_ids(readable)
    dominant = dominant_face_id(assigned, areas)
    kinds = []
    for frame, ids in zip(frames, assigned):
        if frame is None:
            kinds.append("clear")
            continue
        if not frame:
            kinds.append("odd")
            continue
        known = [ident for ident in ids if ident is not None]
        extra = dominant is not None and any(ident != dominant for ident in known)
        if not extra and len(frame) >= 2 and len(known) < len(frame) and any(ident == dominant for ident in known):
            extra = True
        if extra:
            kinds.append("bad")
            continue
        if any(face.get("clear") and ident == dominant for face, ident in zip(frame, ids)):
            kinds.append("clear")
        else:
            kinds.append("odd")
    return kinds


def bad_stretches(flags):
    """Index pairs, end exclusive. One bad sample is not a stretch."""
    found = []
    start = None
    for index, flag in enumerate(flags):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            if index - start >= 2:
                found.append((start, index))
            start = None
    if start is not None and len(flags) - start >= 2:
        found.append((start, len(flags)))
    return found


def keep_spans(flags, duration, fps=QC_FPS):
    """Return ('keep'|'cut'|'leave', spans, note). A cut drops only confirmed stretches."""
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = 0
    step = 1.0 / fps
    cuts = []
    bad = 0.0
    for start, end in bad_stretches(flags):
        cut_start = start * step
        cut_end = min(duration, end * step)
        if cut_end - cut_start <= 0:
            continue
        cuts.append((cut_start, cut_end))
        bad += cut_end - cut_start
    if not cuts:
        return "keep", [], ""
    if duration <= 0 or bad / duration > QC_BAD_SHARE or duration - bad < 1:
        return "leave", [], "Too much of this reel looks bad, so the video was left as it is."
    keeps = []
    cursor = 0.0
    for start, end in cuts:
        if start - cursor >= 0.05:
            keeps.append((round(cursor, 3), round(start, 3)))
        cursor = end
    if duration - cursor >= 0.05:
        keeps.append((round(cursor, 3), round(duration, 3)))
    if not keeps:
        return "leave", [], "Too much of this reel looks bad, so the video was left as it is."
    shown = f"{bad:.1f}".rstrip("0").rstrip(".")
    return "cut", keeps, f"Cut {shown} seconds that showed two people or a broken face."


def look_indexes(start, end):
    """Every frame in an odd stretch. The look budget stops the pass when it is full."""
    if end <= start:
        return []
    return list(range(start, end))


def planned_looks(kinds, limit):
    """How many odd frames the vision check will look at, capped by the look budget."""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return 0
    planned = 0
    index = 0
    count = len(kinds)
    while index < count:
        if kinds[index] != "odd":
            index += 1
            continue
        end = index
        while end < count and kinds[end] == "odd":
            end += 1
        planned += min(end - index, limit - planned)
        if planned >= limit:
            return planned
        index = end
    return planned


def judge_samples(kinds, jpegs, ask, limit, progress=None):
    """Mark a whole odd stretch bad when any looked-at frame in it is broken."""
    flags = [kind == "bad" for kind in kinds]
    looks = 0
    unchecked = 0
    seen = 0
    planned = planned_looks(kinds, limit)
    index = 0
    count = len(kinds)
    while index < count:
        if kinds[index] != "odd" or flags[index]:
            index += 1
            continue
        end = index
        while end < count and kinds[end] == "odd" and not flags[end]:
            end += 1
        broken = False
        for pick in look_indexes(index, end):
            if looks >= limit:
                unchecked += 1
                continue
            seen += 1
            shown = min(seen, planned or seen)
            total_shown = planned or shown
            if progress:
                progress(
                    f"Looking at frame {shown} of {total_shown}.",
                    look=shown,
                    looks=total_shown,
                )
            try:
                broken = broken or bool(ask(jpegs[pick]))
            except Exception as error:
                print("prepare:", scrub(error), file=sys.stderr)
                unchecked += 1
            else:
                looks += 1
        if broken:
            for cursor in range(index, end):
                flags[cursor] = True
        index = end
    return flags, unchecked


def parse_bad_flag(text):
    matches = list(re.finditer(r"\{[^{}]*\}", str(text or "")))
    if not matches:
        raise RuntimeError("The reel check did not return an answer.")
    try:
        parsed = json.loads(matches[-1].group(0))
    except json.JSONDecodeError as error:
        raise RuntimeError("The reel check did not return an answer.") from error
    if not isinstance(parsed, dict) or "bad" not in parsed:
        raise RuntimeError("The reel check did not return an answer.")
    return bool(parsed["bad"])


def qwen_frame_bad(jpeg):
    payload = {
        "model": QC_MODEL,
        "stream": False,
        "format": "json",
        "think": False,
        "keep_alive": "3m",
        "messages": [{
            "role": "user",
            "content": QC_PROMPT,
            "images": [base64.b64encode(jpeg).decode("ascii")],
        }],
        "options": {"temperature": 0, "num_predict": 300},
    }
    request = Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with MODEL_GATE.hold(reply=False):
        try:
            with urlopen(request, timeout=OLLAMA_TIMEOUT) as response:
                body = json.loads(response.read().decode(errors="replace"))
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as error:
            raise RuntimeError(scrub(error)) from None
    message = body.get("message") if isinstance(body, dict) else {}
    content = (message or {}).get("content") or ""
    if not str(content).strip():
        content = (message or {}).get("thinking") or ""
    return parse_bad_flag(content)


def read_reel_samples(path):
    import cv2
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not available")
    if not YUNET_PATH.is_file():
        raise RuntimeError("The face model is missing.")
    work = Path(tempfile.mkdtemp(prefix="pp-qc-"))
    try:
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-y",
                "-i", str(path),
                "-vf", f"fps={QC_FPS},scale=320:-2",
                "-q:v", "5",
                str(work / "f-%04d.jpg"),
            ],
            check=False,
            capture_output=True,
            timeout=120,
        )
        files = sorted(work.glob("f-*.jpg"))
        if not files:
            raise RuntimeError("The reel check found no frames.")
        found = []
        jpegs = []
        for item in files:
            data = item.read_bytes()
            image = cv2.imread(str(item))
            found.append(None if image is None else describe_faces(image))
            jpegs.append(data)
        return label_reel_faces(found), jpegs
    finally:
        shutil.rmtree(work, ignore_errors=True)


def rewrite_kept(path, keeps):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not available")
    has_audio = file_has_audio(path)
    chains = []
    labels = []
    for index, (start, end) in enumerate(keeps):
        chains.append(
            f"[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS[v{index}]"
        )
        if has_audio:
            chains.append(
                f"[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{index}]"
            )
            labels.append(f"[v{index}][a{index}]")
        else:
            labels.append(f"[v{index}]")
    if has_audio:
        chains.append(f"{''.join(labels)}concat=n={len(keeps)}:v=1:a=1[v][a]")
        maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    else:
        chains.append(f"{''.join(labels)}concat=n={len(keeps)}:v=1:a=0[v]")
        maps = ["-map", "[v]"]
    dest = path.parent / (".qc-" + secrets.token_hex(4) + ".mp4")
    command = [
        ffmpeg, "-nostdin", "-y",
        "-i", str(path),
        "-filter_complex", ";".join(chains),
        *maps,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(dest),
    ]
    try:
        result = subprocess.run(command, check=False, capture_output=True, timeout=180)
    except (subprocess.SubprocessError, OSError) as error:
        if dest.is_file():
            dest.unlink()
        raise RuntimeError(str(error)) from error
    size = dest.stat().st_size if dest.is_file() else 0
    if result.returncode != 0 or size < 32 or size > MAX_UPLOAD:
        if dest.is_file():
            dest.unlink()
        detail = (result.stderr or b"").decode(errors="replace")[-400:]
        raise RuntimeError(detail or "ffmpeg failed")
    os.chmod(dest, 0o600)
    os.replace(dest, path)
    os.chmod(path, 0o600)


def check_reel(path, ask=None, progress=None):
    """Cut bad stretches from a media copy. The reel folder is never this path."""
    path = Path(path)

    def tell(step, **extra):
        if progress:
            progress(step, **extra)

    try:
        inside = path.resolve().parent == MEDIA_DIR.resolve()
    except OSError:
        inside = False
    if not inside:
        tell("Could not check the reel.")
        return "Could not check the reel. The draft is still usable."
    seconds = media_seconds(path)
    if not seconds or seconds < 1:
        tell("The reel is too short to check.")
        return ""
    ask = ask or qwen_frame_bad
    tell("Sampling frames.")
    try:
        kinds, jpegs = read_reel_samples(path)
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        tell("Could not check the reel.")
        return "Could not check the reel. The draft is still usable."
    if len(kinds) < 2:
        tell("The reel is too short to check.")
        return ""
    tell(face_sample_step(kinds))
    flags, unchecked = judge_samples(kinds, jpegs, ask, QC_MAX_LOOKS, progress=progress)
    action, keeps, note = keep_spans(flags, seconds)
    if action == "cut" and unchecked:
        note = f"{note} Some odd frames were not checked."
    elif action == "keep" and unchecked:
        note = "Some odd frames were not checked."
    if action != "cut":
        tell(note or "Keeping this reel.")
        return note
    tell("Cutting the bad stretches.")
    try:
        rewrite_kept(path, keeps)
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        tell("Could not cut the bad frames.")
        return "Could not cut the bad frames. The draft is still usable."
    tell(note)
    return note


def face_sample_step(kinds):
    stretches = 0
    index = 0
    count = len(kinds)
    while index < count:
        if kinds[index] != "odd":
            index += 1
            continue
        stretches += 1
        while index < count and kinds[index] == "odd":
            index += 1
    bad = sum(1 for kind in kinds if kind == "bad")
    clear = sum(1 for kind in kinds if kind == "clear")
    if bad and stretches:
        noun = "stretch" if stretches == 1 else "stretches"
        return f"Another face is in this reel. {stretches} odd {noun} to check."
    if bad:
        return "Another face is in this reel."
    if stretches and clear:
        noun = "stretch" if stretches == 1 else "stretches"
        return f"One face, {stretches} odd {noun}."
    if stretches:
        noun = "stretch" if stretches == 1 else "stretches"
        return f"{stretches} odd {noun} to check."
    return "The frames look clear."


def jpeg_face_kind(data):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return ""
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return ""
    try:
        return sample_kind(image)
    except Exception:
        return ""


def pick_cover_index(frames, asker):
    """Use the one clear face. Gemma breaks a tie, or chooses when none is clear."""
    kinds = [jpeg_face_kind(data) for _ms, data in frames]
    clear = [index for index, kind in enumerate(kinds) if kind == "clear"]
    if len(clear) == 1:
        return clear[0]
    pool = clear if len(clear) > 1 else list(range(len(frames)))
    if len(pool) == 1:
        return pool[0]
    choice = asker(cover_prompt(len(pool)), [frames[index][1] for index in pool])
    picked = chosen_index(choice.get("frame", 0) if isinstance(choice, dict) else 0, len(pool))
    return pool[picked]


def prepare_draft(db, post_id, asker=None, progress=None):
    """Check the media copy, then pick a cover and a caption. The queue thread never calls this."""
    asker = asker or ollama_chat
    row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
    if row is None or row["status"] != "draft":
        return "That draft is no longer editable."
    if not safe_media_name(row["media_path"]) or row["media_kind"] != "video":
        store_prepare_fields(db, post_id, row["hook"], row["caption"], row["tags"], row["cover_ms"], row["frame_ms"], "No video to prepare.")
        return "No video to prepare."
    path = MEDIA_DIR / row["media_path"]
    if not path.is_file():
        store_prepare_fields(
            db, post_id, row["hook"], row["caption"], row["tags"], row["cover_ms"], row["frame_ms"],
            "The video file is missing. The draft is still usable.",
        )
        return "The video file is missing. The draft is still usable."
    owner = row["account_id"] if "account_id" in row.keys() and row["account_id"] else None
    instruction = stored_caption_prompt(db, owner)
    liked = liked_tags(db, owner)
    face_on = qc_enabled(db, "qc_face", owner)
    quiet_on = qc_enabled(db, "qc_quiet", owner)
    caption_on = qc_enabled(db, "qc_caption", owner)
    phases = job_phases("prepare", {"qc_face": face_on, "qc_quiet": quiet_on, "qc_caption": caption_on})
    db.commit()

    def tell(step, name, look=None, looks=None):
        if not progress or not step:
            return
        phase = phases.index(name) if name in phases else None
        progress(
            step,
            phase=phase,
            phase_name=name if phase is not None else "",
            look=look,
            looks=looks,
            phases=len(phases),
        )

    qc_note = ""
    if face_on:
        def face_progress(step, look=None, looks=None):
            tell(step, "face", look=look, looks=looks)

        try:
            if progress:
                qc_note = check_reel(path, progress=face_progress) or ""
            else:
                qc_note = check_reel(path) or ""
        except Exception as error:
            print("prepare:", scrub(error), file=sys.stderr)
            qc_note = "Could not check the reel. The draft is still usable."
            tell(qc_note, "face")
    note = qc_note
    silence_note = ""
    if quiet_on:
        tell("Checking quiet edges.", "quiet")
        silence_note = trim_edge_silence(path) or ""
        tell(silence_note or "Quiet edges look fine.", "quiet")
    if silence_note:
        note = f"{note} {silence_note}".strip()
    hook = ""
    caption = ""
    tags = ""
    comment_ask = ""
    cover_ms = None
    frame_ms = ""
    tell("Grabbing cover frames.", "frames")
    try:
        frames = grab_frames(path)
    except (OSError, subprocess.SubprocessError) as error:
        print("prepare:", scrub(error), file=sys.stderr)
        frames = []
    if not frames:
        video_still(path, "media:" + path.name, MEDIA_DIR)
        extra = "Could not grab cover frames. The draft is still usable."
        note = f"{note} {extra}".strip() if note else extra
        tell("Could not grab cover frames.", "frames")
        store_prepare_fields(
            db, post_id, row["hook"], row["caption"], row["tags"], row["cover_ms"], row["frame_ms"], note,
        )
        return note
    for index, (ms, data) in enumerate(frames):
        write_thumb(f"frame:{post_id}:{index}", data)
    frame_ms = ",".join(str(ms) for ms, _data in frames)
    if not store_prepare_fields(db, post_id, row["hook"], row["caption"], row["tags"], row["cover_ms"], frame_ms, note):
        return "That draft is no longer editable."
    chosen = 0
    tell("Choosing a cover.", "cover")
    try:
        chosen = pick_cover_index(frames, asker)
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        chosen = 0
        extra = "Could not choose a cover. The first frame is used."
        note = f"{note} {extra}".strip() if note else extra
        tell("Could not choose a cover.", "cover")
    cover_ms = frames[chosen][0]
    cover_bytes = frames[chosen][1]
    fresh = db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()
    if fresh is None or fresh["status"] != "draft":
        return "That draft is no longer editable."
    images = [cover_bytes]
    spoken = ""
    try:
        speech = speech_excerpt(path)
    except (OSError, subprocess.SubprocessError):
        speech = None
    if speech:
        images.append(speech)
        spoken = transcribe_speech(speech)
    tell("Writing the caption.", "caption")
    try:
        knowledge = brand_knowledge_text(
            db, owner, " ".join([instruction, spoken, " ".join(liked)])
        )
        text = asker(caption_prompt(instruction, liked, spoken, brand_profile_text(db, owner), knowledge), images)
        hook = " ".join(str(text.get("hook") or "").split())[:180]
        caption = str(text.get("caption") or "").strip()
        tags = ",".join(merge_tags(text.get("tags"), liked))
        comment_ask = clean_comment_ask(text.get("ask") if isinstance(text, dict) else "")
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        extra = "Could not write a caption. The draft is still usable."
        note = f"{note} {extra}".strip() if note else extra
        hook = ""
        caption = ""
        tags = ""
        comment_ask = ""
        tell("Could not write a caption.", "caption")
    if caption_on and (hook or caption):
        tell("Checking the caption.", "match")
        try:
            verdict = asker(match_prompt(hook, caption), [data for _ms, data in frames])
            if not caption_matches(verdict):
                extra = "The caption may not match this reel."
                note = f"{note} {extra}".strip() if note else extra
                tell("The caption may not match this reel.", "match")
            else:
                tell("The caption matches.", "match")
        except Exception as error:
            print("prepare:", scrub(error), file=sys.stderr)
    digest = image_dhash(cover_bytes)
    if digest:
        db.execute(
            "UPDATE post SET frame_hash = ? WHERE id = ? AND status = 'draft'",
            (digest, post_id),
        )
        db.commit()
    fresh = db.execute("SELECT status, cover_ms FROM post WHERE id = ?", (post_id,)).fetchone()
    if fresh is None or fresh["status"] != "draft":
        return "That draft is no longer editable."
    if fresh["cover_ms"] is None:
        write_thumb(f"cover:{post_id}", cover_bytes)
    else:
        cover_ms = fresh["cover_ms"]
    if not store_prepare_fields(db, post_id, hook, caption, tags, cover_ms, frame_ms, note, comment_ask=comment_ask):
        return "That draft is no longer editable."
    return note or None


def choose_frame(db, post_id, index):
    if not str(post_id).isdigit():
        return "That frame is not on this draft."
    row = db.execute("SELECT status, frame_ms FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if row is None or row["status"] != "draft":
        return "Only a draft can change its cover."
    parts = [part for part in (row["frame_ms"] or "").split(",") if part.strip()]
    try:
        index = int(index)
    except (TypeError, ValueError):
        return "That frame is not on this draft."
    if index < 0 or index >= len(parts):
        return "That frame is not on this draft."
    name = thumb_file(f"frame:{int(post_id)}:{index}")
    if not name:
        return "That frame is not on this draft."
    try:
        data = (THUMB_DIR / name).read_bytes()
        cover_ms = int(parts[index])
    except (OSError, ValueError):
        return "That frame is not on this draft."
    if not write_thumb(f"cover:{int(post_id)}", data):
        return "That frame could not be saved."
    db.execute(
        """
        UPDATE post SET cover_ms = ?, prepare_note = ?, updated_at = ?
        WHERE id = ? AND status = 'draft'
        """,
        (cover_ms, "Cover frame updated.", now_iso(), int(post_id)),
    )
    db.commit()
    approvals.note_material_change(db, int(post_id))
    return None


def queue_drafts(db, ids, now=None, account_id=None):
    moment_now = now or datetime.now(timezone.utc)
    if moment_now.tzinfo is None:
        moment_now = moment_now.replace(tzinfo=timezone.utc)
    has_youtube = account_has_youtube(db, account_id)
    queued = []
    skipped = []
    seen = set()
    for raw in ids or []:
        if not str(raw).isdigit():
            continue
        post_id = int(raw)
        if post_id in seen:
            continue
        seen.add(post_id)
        row = db.execute(
            "SELECT id, status, publish_at, networks, account_id, workspace_id FROM post WHERE id = ?",
            (post_id,),
        ).fetchone()
        if row is None or row["status"] != "draft":
            skipped.append({"id": post_id, "error": "Only a draft can be queued."})
            continue
        if account_id is not None and int(row["account_id"] or 1) != int(account_id):
            skipped.append({"id": post_id, "error": "Only a draft can be queued."})
            continue
        when = parse_iso(row["publish_at"])
        if when is None or when <= moment_now + timedelta(minutes=1):
            skipped.append({"id": post_id, "error": "Set a future time before queueing this draft."})
            continue
        blocked = approvals.queue_block(db, post_id)
        if blocked:
            skipped.append({"id": post_id, "error": blocked})
            continue
        networks = [item for item in (row["networks"] or "").split(",") if item in {"facebook", "instagram", "youtube"}]
        if not has_youtube:
            networks = [item for item in networks if item != "youtube"]
        if not networks:
            skipped.append({"id": post_id, "error": network_choice_message(has_youtube)})
            continue
        cursor = db.execute(
            "UPDATE post SET status = 'queued', updated_at = ? WHERE id = ? AND status = 'draft'",
            (now_iso(), post_id),
        )
        if cursor.rowcount != 1:
            skipped.append({"id": post_id, "error": "Only a draft can be queued."})
            continue
        stamp = now_iso()
        workspace_id = int(row["workspace_id"] or 1)
        for network in networks:
            db.execute(
                """
                INSERT INTO delivery (post_id, network, status, updated_at, workspace_id)
                VALUES (?, ?, 'queued', ?, ?)
                ON CONFLICT(post_id, network) DO UPDATE SET
                    status = 'queued', error = NULL, updated_at = excluded.updated_at
                WHERE delivery.status != 'published'
                """,
                (post_id, network, stamp, workspace_id),
            )
        queued.append(post_id)
    db.commit()
    return queued, skipped


def unlink_thumb(key):
    try:
        name = thumb_file(key)
        if not name:
            return
        path = THUMB_DIR / name
        if path.is_file():
            path.unlink()
    except OSError:
        return


def remove_draft_files(db, post_id, media_path, frame_ms):
    try:
        delete_media(media_path, db)
    except OSError:
        pass
    safe = Path(media_path).name if media_path else ""
    if safe_media_name(safe) and not (MEDIA_DIR / safe).is_file():
        unlink_thumb("media:" + safe)
    unlink_thumb(f"cover:{post_id}")
    parts = [part for part in (frame_ms or "").split(",") if part.strip()]
    for index in range(max(len(parts), 8)):
        unlink_thumb(f"frame:{post_id}:{index}")


def delete_drafts(db, ids, account_id=None):
    deleted = []
    skipped = []
    cleanup = []
    seen = set()
    for raw in ids or []:
        if not str(raw).isdigit():
            continue
        post_id = int(raw)
        if post_id in seen:
            continue
        seen.add(post_id)
        row = db.execute(
            "SELECT id, status, media_path, frame_ms, account_id FROM post WHERE id = ?",
            (post_id,),
        ).fetchone()
        if row is None or row["status"] != "draft":
            skipped.append({"id": post_id, "error": "Only a draft can be deleted."})
            continue
        if account_id is not None and int(row["account_id"] or 1) != int(account_id):
            skipped.append({"id": post_id, "error": "Only a draft can be deleted."})
            continue
        cursor = db.execute("DELETE FROM post WHERE id = ? AND status = 'draft'", (post_id,))
        if cursor.rowcount != 1:
            skipped.append({"id": post_id, "error": "Only a draft can be deleted."})
            continue
        db.execute("DELETE FROM post_variant WHERE post_id = ?", (post_id,))
        db.execute("DELETE FROM delivery WHERE post_id = ?", (post_id,))
        cleanup.append((post_id, row["media_path"] or "", row["frame_ms"] or ""))
        deleted.append(post_id)
    db.commit()
    for post_id, media_path, frame_ms in cleanup:
        remove_draft_files(db, post_id, media_path, frame_ms)
    return deleted, skipped


def mark_sentence(count, action):
    noun = "draft" if count == 1 else "drafts"
    if action == "trial_keep":
        stay = (
            "It stays a trial until you share it in the Instagram app."
            if count == 1
            else "They stay a trial until you share them in the Instagram app."
        )
        return f"Marked {count} {noun} as a trial. {stay}"
    if action == "trial_share":
        stay = (
            "Instagram can share it if it does well."
            if count == 1
            else "Instagram can share them if they do well."
        )
        return f"Marked {count} {noun} as a trial. {stay}"
    if action == "trial_clear":
        return f"Cleared the trial on {count} {noun}."
    if action == "ask_on":
        return f"Marked {count} {noun} to ask for a comment."
    if action == "ask_off":
        return f"Cleared the comment prompt on {count} {noun}."
    return f"Marked {count} {noun}."


def mark_drafts(db, ids, action, account_id=None):
    """Mark drafts before they are queued. Does not wake the publisher."""
    marked = []
    skipped = []
    seen = set()
    for raw in ids or []:
        if not str(raw).isdigit():
            continue
        post_id = int(raw)
        if post_id in seen:
            continue
        seen.add(post_id)
        row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
        if row is None or row["status"] != "draft":
            skipped.append({"id": post_id, "error": "Only a draft can be marked."})
            continue
        if account_id is not None and int(row["account_id"] or 1) != int(account_id):
            skipped.append({"id": post_id, "error": "Only a draft can be marked."})
            continue
        networks = [item for item in (row["networks"] or "").split(",") if item]
        if action in {"trial_keep", "trial_share"}:
            if "instagram" not in networks:
                skipped.append({"id": post_id, "error": "Choose Instagram before marking a trial."})
                continue
            if row["media_kind"] != "video":
                skipped.append({"id": post_id, "error": "A trial has to be a video."})
                continue
            if trial_already_posted(db, row):
                skipped.append({"id": post_id, "error": "A trial has to be a new video. This one was already posted."})
                continue
            value = "manual" if action == "trial_keep" else "performance"
            cursor = db.execute(
                "UPDATE post SET trial = ?, updated_at = ? WHERE id = ? AND status = 'draft'",
                (value, now_iso(), post_id),
            )
        elif action == "trial_clear":
            cursor = db.execute(
                "UPDATE post SET trial = '', updated_at = ? WHERE id = ? AND status = 'draft'",
                (now_iso(), post_id),
            )
        elif action in {"ask_on", "ask_off"}:
            if action == "ask_on" and "instagram" not in networks:
                skipped.append({"id": post_id, "error": "A comment prompt goes to Instagram."})
                continue
            flag = 1 if action == "ask_on" else 0
            cursor = db.execute(
                "UPDATE post SET ask_comment = ?, updated_at = ? WHERE id = ? AND status = 'draft'",
                (flag, now_iso(), post_id),
            )
        else:
            skipped.append({"id": post_id, "error": "Only a draft can be marked."})
            continue
        if cursor.rowcount != 1:
            skipped.append({"id": post_id, "error": "Only a draft can be marked."})
            continue
        marked.append(post_id)
    db.commit()
    return marked, skipped


def set_prepare_status(db, payload, account_id=None):
    if account_id is None:
        account_id = selected_account_id(db)
    write_setting(db, "prepare_status", json.dumps(payload), account_id)


def load_prepare_status(db, account_id=None):
    if account_id is None:
        account_id = selected_account_id(db)
    raw = read_setting(db, "prepare_status", account_id)
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


PROGRESS_LOG_LIMIT = 8
RUNNING_STAGES = frozenset({"fill", "prepare", "recheck"})


def job_phases(stage, checks=None):
    """Phases that take a slice of the current file. A check that is off is left out."""
    chosen = checks or {}

    def on(key):
        return bool(chosen.get(key, True))

    if stage == "prepare":
        phases = []
        if on("qc_face"):
            phases.append("face")
        if on("qc_quiet"):
            phases.append("quiet")
        phases.extend(["frames", "cover", "caption"])
        if on("qc_caption"):
            phases.append("match")
        return phases
    if stage == "recheck":
        phases = []
        for key, name in (
            ("qc_duplicate", "duplicate"),
            ("qc_face", "face"),
            ("qc_quiet", "quiet"),
            ("qc_caption", "match"),
        ):
            if on(key):
                phases.append(name)
        return phases
    return []


def progress_fields(step="", phases=0):
    text = " ".join(str(step or "").split())[:180]
    return {
        "step": text,
        "log": [],
        "phase": 0,
        "phases": int(phases or 0),
        "look": 0,
        "looks": 0,
        "phase_name": "",
    }


def progress_ratio(status):
    """Files finished, plus the current file's phase, over the batch. Fill does not split a file."""
    try:
        total = int(status.get("total") or 0)
        done = int(status.get("done") or 0)
    except (TypeError, ValueError):
        return 0.0
    if total <= 0:
        return 0.0
    done = max(0, min(done, total))
    stage = str(status.get("stage") or "")
    fraction = 0.0
    if stage not in {"fill", "done"}:
        try:
            phases = int(status.get("phases") or 0)
            phase = int(status.get("phase") or 0)
        except (TypeError, ValueError):
            phases = 0
            phase = 0
        if phases > 0:
            phase = max(0, min(phase, phases))
            fraction = phase / phases
            if str(status.get("phase_name") or "") == "face":
                try:
                    looks = int(status.get("looks") or 0)
                    look = int(status.get("look") or 0)
                except (TypeError, ValueError):
                    looks = 0
                    look = 0
                if looks > 0:
                    look = max(0, min(look, looks))
                    fraction = (phase + look / looks) / phases
    if done >= total:
        return 1.0
    return (done + min(fraction, 1.0)) / total


def note_progress(db, account_id, step, phase=None, phase_name=None, look=None, looks=None, phases=None):
    """Append one short step onto the running job. No-op when nothing is running."""
    if account_id is None:
        account_id = selected_account_id(db)
    current = load_prepare_status(db, account_id) or {}
    if str(current.get("stage") or "") not in RUNNING_STAGES:
        return
    text = " ".join(str(step or "").split())[:180]
    if text:
        current["step"] = text
        log = [line for line in (current.get("log") or []) if isinstance(line, str) and line.strip()]
        if not log or log[-1] != text:
            log.append(text)
        current["log"] = log[-PROGRESS_LOG_LIMIT:]
    if phase is not None:
        current["phase"] = int(phase)
    if phases is not None:
        current["phases"] = int(phases)
    if phase_name is not None:
        current["phase_name"] = str(phase_name)
        if phase_name != "face" and look is None and looks is None:
            current["look"] = 0
            current["looks"] = 0
    if look is not None:
        current["look"] = int(look)
    if looks is not None:
        current["looks"] = int(looks)
    set_prepare_status(db, current, account_id)


def start_prepare(count):
    if not PREPARE_LOCK.acquire(blocking=False):
        return False
    account_id = None
    try:
        wanted = 14 if int(count) == 14 else 7
    except (TypeError, ValueError):
        wanted = 7
    try:
        with db_session() as db:
            account_id = selected_account_id(db)
            set_prepare_status(db, {
                "stage": "fill",
                "file": "",
                "done": 0,
                "total": wanted,
                "when": "",
                "created": [],
                "skipped": [],
                **progress_fields("Starting the drafts."),
            }, account_id)
        thread = threading.Thread(
            target=run_prepare_job,
            args=(wanted, account_id),
            name="personal-poster-prepare",
            daemon=True,
        )
        thread.start()
    except Exception:
        try:
            with db_session() as db:
                set_prepare_status(db, {
                    "stage": "done",
                    "file": "",
                    "done": 0,
                    "total": 0,
                    "when": "",
                    "created": [],
                    "skipped": [{"file": "", "error": "The prepare stopped. Run it again."}],
                }, account_id)
        except Exception:
            pass
        PREPARE_LOCK.release()
        raise
    return True


def run_prepare_job(count, account_id=None):
    try:
        with db_session() as db:
            if account_id is None:
                account_id = selected_account_id(db)
            labels = best_labels_from_db(db, account_id)
            slots = parse_slots(read_setting(db, "slots", account_id) or "")

            def progress(payload):
                set_prepare_status(db, payload, account_id)

            def tell(step, phase=None, phase_name="", look=None, looks=None, phases=None):
                try:
                    note_progress(
                        db, account_id, step,
                        phase=phase, phase_name=phase_name, look=look, looks=looks, phases=phases,
                    )
                except Exception as error:
                    print("prepare:", scrub(error), file=sys.stderr)

            created, skipped = fill_reels(db, count, labels, slots, progress=progress, account_id=account_id)
            ids = [item["post_id"] for item in created]
            phases = job_phases("prepare", qc_choices(db, account_id))
            for index, post_id in enumerate(ids):
                row = db.execute("SELECT source_name FROM post WHERE id = ?", (post_id,)).fetchone()
                name = (row["source_name"] if row else "") or ""
                set_prepare_status(db, {
                    "stage": "prepare",
                    "file": name,
                    "done": index,
                    "total": len(ids),
                    "when": "",
                    "created": created,
                    "skipped": list(skipped),
                    **progress_fields("Checking this reel.", len(phases)),
                }, account_id)
                try:
                    note = prepare_draft(db, post_id, progress=tell)
                except Exception as error:
                    print("prepare:", scrub(error), file=sys.stderr)
                    note = "Could not prepare that draft. The draft is still usable."
                    try:
                        store_prepare_fields(db, post_id, "", "", "", None, "", note)
                    except Exception:
                        pass
                if note:
                    skipped.append({"file": name, "error": note, "post_id": post_id})
            set_prepare_status(db, {
                "stage": "done",
                "file": "",
                "done": len(ids),
                "total": len(ids),
                "when": "",
                "created": created,
                "skipped": skipped,
            }, account_id)
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        try:
            with db_session() as db:
                current = load_prepare_status(db, account_id) or {}
                skipped = list(current.get("skipped") or [])
                skipped.append({"file": "", "error": "The prepare stopped. Run it again."})
                current["stage"] = "done"
                current["file"] = ""
                current["skipped"] = skipped
                set_prepare_status(db, current, account_id)
        except Exception:
            pass
    finally:
        PREPARE_LOCK.release()


def queued_video_open(row, margin=None):
    """A queued video whose time is still far enough away to check safely."""
    if row is None or row["status"] != "queued" or row["media_kind"] != "video":
        return False
    when = parse_iso(row["publish_at"])
    if when is None:
        return False
    window = margin if margin is not None else timedelta(minutes=2)
    return when > datetime.now(timezone.utc) + window


def recheck_queued_post(db, post_id, asker=None, progress=None):
    """Run the Page's quality checks on one queued video. Caption, cover, time, and status stay."""
    asker = asker or ollama_chat
    row = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    owner = row["account_id"] if row and row["account_id"] else 1
    phases = job_phases("recheck", qc_choices(db, owner) if row else {})
    hook = (row["hook"] or "") if row else ""
    caption = (row["caption"] or "") if row else ""
    if "match" in phases and not (hook.strip() or caption.strip()):
        phases = [name for name in phases if name != "match"]

    def tell(step, name="", look=None, looks=None):
        if not progress or not step:
            return
        phase = phases.index(name) if name and name in phases else None
        progress(
            step,
            phase=phase,
            phase_name=name if phase is not None else "",
            look=look,
            looks=looks,
            phases=len(phases),
        )

    if not queued_video_open(row):
        tell("That reel is already due.")
        return "skipped", "That reel is already due."
    if not safe_media_name(row["media_path"]):
        tell("No video to check.")
        return "skipped", "No video to check."
    path = MEDIA_DIR / row["media_path"]
    if not path.is_file():
        note = "The video file is missing."
        tell(note)
        db.execute(
            "UPDATE post SET prepare_note = ?, updated_at = ? WHERE id = ? AND status = 'queued'",
            (note, now_iso(), int(post_id)),
        )
        db.commit()
        return "checked", note
    notes = []
    if qc_enabled(db, "qc_duplicate", owner):
        tell("Checking for a duplicate reel.", "duplicate")
        digest = reel_frame_hash(path)
        if digest and reel_hash_taken(db, owner, digest, except_id=row["id"]):
            notes.append("Duplicate reel.")
            tell("Duplicate reel.", "duplicate")
        else:
            tell("Not a duplicate.", "duplicate")
    fresh = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if not queued_video_open(fresh):
        tell("That reel is already due.")
        return "skipped", "That reel is already due."
    if qc_enabled(db, "qc_face", owner):
        def face_progress(step, look=None, looks=None):
            tell(step, "face", look=look, looks=looks)

        try:
            if progress:
                face_note = check_reel(path, progress=face_progress) or ""
            else:
                face_note = check_reel(path) or ""
        except Exception as error:
            print("prepare:", scrub(error), file=sys.stderr)
            face_note = "Could not check the reel. The draft is still usable."
            tell(face_note, "face")
        if face_note:
            notes.append(face_note)
    fresh = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if not queued_video_open(fresh):
        tell("That reel is already due.")
        return "skipped", "That reel is already due."
    if qc_enabled(db, "qc_quiet", owner):
        tell("Checking quiet edges.", "quiet")
        try:
            quiet_note = trim_edge_silence(path) or ""
        except Exception as error:
            print("prepare:", scrub(error), file=sys.stderr)
            quiet_note = ""
        tell(quiet_note or "Quiet edges look fine.", "quiet")
        if quiet_note:
            notes.append(quiet_note)
    fresh = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if not queued_video_open(fresh):
        tell("That reel is already due.")
        return "skipped", "That reel is already due."
    hook = fresh["hook"] or ""
    caption = fresh["caption"] or ""
    if "match" in phases and (hook.strip() or caption.strip()):
        tell("Checking the caption.", "match")
        try:
            frames = grab_frames(path)
        except (OSError, subprocess.SubprocessError) as error:
            print("prepare:", scrub(error), file=sys.stderr)
            frames = []
        if frames:
            try:
                verdict = asker(match_prompt(hook, caption), [data for _ms, data in frames])
                if not caption_matches(verdict):
                    notes.append("The caption may not match this reel.")
                    tell("The caption may not match this reel.", "match")
                else:
                    tell("The caption matches.", "match")
            except Exception as error:
                print("prepare:", scrub(error), file=sys.stderr)
        else:
            tell("Could not check the caption.", "match")
    note = " ".join(bit for bit in notes if bit).strip()
    digest = reel_frame_hash(path)
    cursor = db.execute(
        """
        UPDATE post SET prepare_note = ?, frame_hash = COALESCE(NULLIF(?, ''), frame_hash), updated_at = ?
        WHERE id = ? AND status = 'queued'
        """,
        (note, digest or "", now_iso(), int(post_id)),
    )
    db.commit()
    if cursor.rowcount != 1:
        return "skipped", "That reel is already due."
    return "checked", note


def scheduled_video_ids(db, account_id):
    rows = db.execute(
        """
        SELECT id, source_name FROM post
        WHERE account_id = ? AND status = 'queued' AND media_kind = 'video'
        ORDER BY publish_at, id
        """,
        (int(account_id or 1),),
    ).fetchall()
    return rows


def start_recheck():
    if not PREPARE_LOCK.acquire(blocking=False):
        return False
    account_id = None
    try:
        with db_session() as db:
            account_id = selected_account_id(db)
            total = len(scheduled_video_ids(db, account_id))
            set_prepare_status(db, {
                "stage": "recheck",
                "kind": "recheck",
                "file": "",
                "done": 0,
                "total": total,
                "when": "",
                "created": [],
                "skipped": [],
                **progress_fields("Starting the scheduled reels.", len(job_phases("recheck", qc_choices(db, account_id)))),
            }, account_id)
        thread = threading.Thread(
            target=run_recheck_job,
            args=(account_id,),
            name="personal-poster-recheck",
            daemon=True,
        )
        thread.start()
    except Exception:
        try:
            with db_session() as db:
                set_prepare_status(db, {
                    "stage": "done",
                    "kind": "recheck",
                    "file": "",
                    "done": 0,
                    "total": 0,
                    "when": "",
                    "created": [],
                    "skipped": [{"file": "", "error": "The prepare stopped. Run it again."}],
                }, account_id)
        except Exception:
            pass
        PREPARE_LOCK.release()
        raise
    return True


def run_recheck_job(account_id=None):
    try:
        with db_session() as db:
            if account_id is None:
                account_id = selected_account_id(db)
            rows = scheduled_video_ids(db, account_id)
            checked = []
            skipped = []
            phases = job_phases("recheck", qc_choices(db, account_id))

            def tell(step, phase=None, phase_name="", look=None, looks=None, phases=None):
                try:
                    note_progress(
                        db, account_id, step,
                        phase=phase, phase_name=phase_name, look=look, looks=looks, phases=phases,
                    )
                except Exception as error:
                    print("prepare:", scrub(error), file=sys.stderr)

            for index, row in enumerate(rows):
                name = (row["source_name"] or "") or "Scheduled reel"
                set_prepare_status(db, {
                    "stage": "recheck",
                    "kind": "recheck",
                    "file": name,
                    "done": index,
                    "total": len(rows),
                    "when": "",
                    "created": checked,
                    "skipped": list(skipped),
                    **progress_fields("Starting this reel.", len(phases)),
                }, account_id)
                try:
                    outcome, note = recheck_queued_post(db, row["id"], progress=tell)
                except Exception as error:
                    print("prepare:", scrub(error), file=sys.stderr)
                    outcome, note = "skipped", "Could not check the reel. The draft is still usable."
                if outcome == "checked":
                    checked.append({"file": name})
                    if note:
                        skipped.append({"file": name, "error": note})
                else:
                    skipped.append({"file": name, "error": note or "That reel is already due."})
            set_prepare_status(db, {
                "stage": "done",
                "kind": "recheck",
                "file": "",
                "done": len(checked),
                "total": len(rows),
                "when": "",
                "created": checked,
                "skipped": skipped,
            }, account_id)
    except Exception as error:
        print("prepare:", scrub(error), file=sys.stderr)
        try:
            with db_session() as db:
                current = load_prepare_status(db, account_id) or {}
                skipped = list(current.get("skipped") or [])
                skipped.append({"file": "", "error": "The prepare stopped. Run it again."})
                current["stage"] = "done"
                current["kind"] = "recheck"
                current["file"] = ""
                current["skipped"] = skipped
                set_prepare_status(db, current, account_id)
        except Exception:
            pass
    finally:
        PREPARE_LOCK.release()


def clear_stale_prepare():
    if PREPARE_LOCK.locked():
        return
    with db_session() as db:
        targets = [None]
        for row in list_accounts(db, active_only=False):
            targets.append(row["id"])
        for account_id in targets:
            status = load_prepare_status(db, account_id)
            if not status or status.get("stage") not in {"fill", "prepare", "recheck"}:
                continue
            skipped = list(status.get("skipped") or [])
            skipped.append({"file": "", "error": "The prepare stopped. Run it again."})
            status["stage"] = "done"
            status["skipped"] = skipped
            set_prepare_status(db, status, account_id)


def refresh_delivery_counts(db, account):
    rows = db.execute(
        """
        SELECT delivery.id, delivery.network, delivery.remote_id
        FROM delivery
        JOIN post ON post.id = delivery.post_id
        WHERE delivery.status = 'published' AND delivery.remote_id IS NOT NULL
          AND delivery.network IN ('facebook', 'instagram')
          AND post.account_id = ?
        ORDER BY post.publish_at DESC
        LIMIT 8
        """,
        (account.get("id"),),
    ).fetchall()
    token = account["page_token"]
    for row in rows:
        try:
            network_picture(row["network"], row["remote_id"], token)
        except OSError:
            pass
        if row["network"] == "instagram":
            payload, _error = graph_optional(
                row["remote_id"],
                {"fields": "like_count,comments_count", "access_token": token},
            )
            if not payload:
                continue
            db.execute(
                "UPDATE delivery SET likes = ?, comments = ? WHERE id = ?",
                (payload.get("like_count"), payload.get("comments_count"), row["id"]),
            )
        elif row["network"] == "facebook":
            payload, _error = graph_optional(
                row["remote_id"],
                {"fields": "likes.summary(true),comments.summary(true)", "access_token": token},
            )
            if not payload:
                continue
            likes = ((payload.get("likes") or {}).get("summary") or {}).get("total_count")
            comments = ((payload.get("comments") or {}).get("summary") or {}).get("total_count")
            db.execute(
                "UPDATE delivery SET likes = ?, comments = ? WHERE id = ?",
                (likes, comments, row["id"]),
            )
    db.commit()


def comment_is_recent(value, days=14):
    moment = parse_iso(value)
    if moment is None:
        return False
    return moment >= datetime.now(timezone.utc) - timedelta(days=days)


def comment_targets(db, account_id=None):
    """Published posts to scan for new comments.

    The newest posts are always included. Older posts are included too. When
    there are more than the scan budget, the older ones rotate so each pass
    stays short and every post is still reached.
    """
    rows = db.execute(
        """
        SELECT delivery.network, delivery.remote_id
        FROM delivery
        JOIN post ON post.id = delivery.post_id
        WHERE delivery.status = 'published' AND delivery.remote_id IS NOT NULL AND delivery.remote_id != ''
          AND delivery.network IN ('facebook', 'instagram')
        """ + (" AND post.account_id = ?" if account_id is not None else "") + """
        ORDER BY post.publish_at DESC
        """,
        ((account_id,) if account_id is not None else ()),
    ).fetchall()
    budget = COMMENT_SCAN_NEWEST + COMMENT_SCAN_OLDER
    if len(rows) <= budget:
        return rows
    newest = rows[:COMMENT_SCAN_NEWEST]
    older = rows[COMMENT_SCAN_NEWEST:]
    try:
        start = int(read_setting(db, "comment_scan", account_id) or "0")
    except ValueError:
        start = 0
    count = len(older)
    start %= count
    span = min(COMMENT_SCAN_OLDER, count)
    picked = [older[(start + offset) % count] for offset in range(span)]
    write_setting(db, "comment_scan", str((start + span) % count), account_id)
    return list(newest) + picked


def fetch_post_comments(network, remote_id, token, page_id, ig_username, recent_only=True):
    if network == "instagram":
        payload, error = graph_optional(
            f"{remote_id}/comments",
            {"fields": "id,text,username,timestamp", "limit": "20", "access_token": token},
        )
        if payload is None:
            return [], error
        found = []
        for item in payload.get("data") or []:
            username = item.get("username") or ""
            if ig_username and username.lower() == str(ig_username).lower():
                continue
            text = (item.get("text") or "").strip()
            if not item.get("id") or not text or (recent_only and not comment_is_recent(item.get("timestamp"))):
                continue
            found.append(
                {
                    "id": str(item["id"]),
                    "text": text,
                    "network": "instagram",
                    "remote_id": remote_id,
                    "author": username,
                }
            )
        return found, None
    payload, error = graph_optional(
        f"{remote_id}/comments",
        {"fields": "id,message,from,created_time", "limit": "20", "access_token": token},
    )
    if payload is None:
        return [], error
    found = []
    for item in payload.get("data") or []:
        author = str((item.get("from") or {}).get("id") or "")
        if page_id and author == str(page_id):
            continue
        text = (item.get("message") or "").strip()
        if not item.get("id") or not text or (recent_only and not comment_is_recent(item.get("created_time"))):
            continue
        name = str((item.get("from") or {}).get("name") or "")
        found.append(
            {
                "id": str(item["id"]),
                "text": text,
                "network": "facebook",
                "remote_id": remote_id,
                "author": name,
            }
        )
    return found, None


def visible_comments(network, remote_id, token, page_id, ig_username):
    """Comment text for Analytics. Keeps the account's own notes, unlike the thank-you pass."""
    if network == "instagram":
        payload, error = graph_optional(
            f"{remote_id}/comments",
            {"fields": "id,text,username,timestamp", "limit": "20", "access_token": token},
        )
        if payload is None:
            return [], error
        found = []
        for item in payload.get("data") or []:
            text = " ".join((item.get("text") or "").split())
            if not item.get("id") or not text:
                continue
            username = item.get("username") or ""
            own = bool(ig_username and username.lower() == str(ig_username).lower())
            found.append(
                {
                    "id": str(item["id"]),
                    "author": username or "Instagram",
                    "text": text[:500],
                    "at": item.get("timestamp") or "",
                    "own": own,
                }
            )
        return found, None
    payload, error = graph_optional(
        f"{remote_id}/comments",
        {"fields": "id,message,from,created_time", "limit": "20", "access_token": token},
    )
    if payload is None:
        return [], error
    found = []
    for item in payload.get("data") or []:
        text = " ".join((item.get("message") or "").split())
        if not item.get("id") or not text:
            continue
        author = item.get("from") or {}
        name = str(author.get("name") or "")
        author_id = str(author.get("id") or "")
        found.append(
            {
                "id": str(item["id"]),
                "author": name or "Facebook",
                "text": text[:500],
                "at": item.get("created_time") or "",
                "own": bool(page_id and author_id == str(page_id)),
            }
        )
    return found, None


def attach_comment_threads(posts, network, token, page_id, ig_username):
    label = "Facebook" if network == "facebook" else "Instagram"
    failed = False
    for post in posts or []:
        remote_id = str(post.get("id") or "")
        if not remote_id:
            post["thread"] = []
            continue
        thread, error = visible_comments(network, remote_id, token, page_id, ig_username)
        post["thread"] = thread
        if error:
            failed = True
    if failed:
        return f"Comments could not be read for {label}."
    return ""


def send_comment_reply(network, comment_id, token, message):
    path = f"{comment_id}/replies" if network == "instagram" else f"{comment_id}/comments"
    return graph_post(path, token, {"message": message})


def like_comment(network, comment_id, account):
    """Like as the connected account. Instagram uses the user token. Facebook uses the Page token."""
    if network == "instagram":
        ig_user_id = account.get("ig_user_id")
        token = account.get("user_token")
        if not ig_user_id or not token:
            raise RuntimeError("Instagram likes need the connected account.")
        return graph_post(f"{ig_user_id}/likes", token, {"comment_id": comment_id})
    return graph_post(f"{comment_id}/likes", account["page_token"], {})


REPLY_REFUSED = "Meta refused the thank-you. This login can read comments, but it is not allowed to reply yet."
LIKE_REFUSED = "Meta refused the like. This login can read comments, but it is not allowed to like them yet."
LIKE_REFUSED_IG = "Meta refused the Instagram like. This login can read comments, but it is not allowed to like them yet."
LIKE_REFUSED_FB = "Meta refused the Facebook like. This login can read comments, but it is not allowed to like them yet."
LIKE_FAILED_IG = "Instagram could not save the like. Meta returned an internal error."


def object_gone(error):
    text = str(error).lower()
    return "does not exist" in text or "unsupported get request" in text


def permission_refused(error):
    if object_gone(error):
        return False
    text = str(error).lower()
    return (
        "permission" in text
        or "authorization" in text
        or "(#10)" in text
        or "(#200)" in text
        or "not allowed" in text
    )


def like_refused(error):
    return permission_refused(error)


THANK_FALLBACK = "Okay you win, this comment made my whole day 😂"
REPLY_WAITING = "Replies are waiting. The local model is not answering."
STIFF_MARKERS = (
    "kind words",
    "means a lot",
    "means the world",
    "so glad",
    "glad you",
    "resonated",
    "your support",
    "thank you so much",
    "thanks so much",
    "warms my heart",
    "i appreciate",
    "delighted",
    "thank you for",
)


def comment_mention(author, network):
    raw = " ".join((author or "").split())
    if not raw:
        return ""
    if network == "instagram":
        handle = raw[1:] if raw.startswith("@") else raw
        if re.fullmatch(r"[A-Za-z0-9._]{1,30}", handle):
            return "@" + handle
        return ""
    raw = re.sub(r"<[^>]*>", " ", raw)
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in " .'-")
    cleaned = " ".join(cleaned.split())[:40]
    if not any(ch.isalpha() for ch in cleaned):
        return ""
    return cleaned


def address_reply(text, mention):
    body = " ".join((text or "").split()) or THANK_FALLBACK
    if not mention:
        return body[:220]
    if mention.lower() in body.lower():
        return body[:220]
    if len(body) >= 2 and body[0].isupper() and body[1].islower() and not body.startswith("I "):
        body = body[0].lower() + body[1:]
    prefix = f"{mention}, "
    return (prefix + body)[:220]


def has_emoji(text):
    return any("\U0001F300" <= char <= "\U0001FAFF" or "\u2600" <= char <= "\u27BF" for char in text)


def casual_line(text):
    cleaned = " ".join((text or "").split())
    if cleaned and not has_emoji(cleaned):
        cleaned = f"{cleaned} 😄"
    return cleaned[:220]


def recent_reply_lines(db, account_id, limit=6):
    rows = db.execute(
        """
        SELECT comment_reply.message AS message
        FROM comment_reply
        JOIN delivery ON delivery.remote_id = comment_reply.remote_id
        JOIN post ON post.id = delivery.post_id
        WHERE post.account_id = ?
        ORDER BY comment_reply.id DESC
        LIMIT ?
        """,
        (int(account_id), int(limit)),
    ).fetchall()
    lines = []
    for row in rows:
        text = " ".join((row["message"] or "").split())[:120]
        if text and text not in lines:
            lines.append(text)
    return lines


def store_hold(db, account_id, comment, kind):
    if kind not in {"question", "complaint", "skip"}:
        return
    owner = db.execute("SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)).fetchone()
    workspace_id = int(owner["workspace_id"] or 1) if owner else 1
    db.execute(
        """
        INSERT OR IGNORE INTO comment_hold
            (comment_id, account_id, network, remote_id, kind, body, author, created_at, workspace_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(comment.get("id") or ""),
            int(account_id),
            comment.get("network") or "",
            comment.get("remote_id") or "",
            kind,
            " ".join((comment.get("text") or "").split())[:240],
            " ".join((comment.get("author") or "").split())[:40],
            now_iso(),
            workspace_id,
        ),
    )
    db.commit()


def reply_tone_text(tone):
    return " ".join((tone or "").split())[:800]


SUGGESTION_SENTIMENTS = ("positive", "neutral", "negative")
SENSITIVE_COMMENT_WORDS = frozenset({
    "refund", "refunds", "charged", "charge", "payment", "money", "price",
    "billing", "bill", "invoice", "legal", "lawyer", "court", "police",
    "threat", "threaten", "kill", "hurt", "safety", "danger", "dangerous",
    "injury", "injured", "health", "medical", "doctor", "hospital", "illness",
    "cure", "medicine", "side", "effect", "effects", "allergic", "suicide",
    "emergency", "paisa", "paise",
})


def sensitive_comment(text):
    words = set(re.findall(r"[a-z]+", str(text or "").casefold()))
    return bool(words & SENSITIVE_COMMENT_WORDS)


def list_comment_suggestions(db, workspace_id, account_id):
    rows = db.execute(
        """
        SELECT comment_id, body, sentiment, sensitive, reason, updated_at
        FROM comment_suggestion
        WHERE workspace_id = ? AND account_id = ?
        """,
        (int(workspace_id), int(account_id)),
    ).fetchall()
    return {row["comment_id"]: dict(row) for row in rows}


def save_comment_suggestion(db, workspace_id, account_id, comment_id, body,
                            sentiment="neutral", sensitive=False, reason=""):
    comment_id = str(comment_id or "").strip()[:120]
    if not comment_id:
        raise ValueError("Choose a waiting comment.")
    sentiment = str(sentiment or "neutral").strip().lower()
    if sentiment not in SUGGESTION_SENTIMENTS:
        sentiment = "neutral"
    body = " ".join(str(body or "").split())[:500]
    reason = " ".join(str(reason or "").split())[:240]
    moment = now_iso()
    db.execute(
        """
        INSERT INTO comment_suggestion (
            workspace_id, account_id, comment_id, body, sentiment, sensitive,
            reason, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(workspace_id, account_id, comment_id) DO UPDATE SET
            body = excluded.body,
            sentiment = excluded.sentiment,
            sensitive = excluded.sensitive,
            reason = excluded.reason,
            updated_at = excluded.updated_at
        """,
        (
            int(workspace_id), int(account_id), comment_id, body, sentiment,
            1 if sensitive else 0, reason, moment, moment,
        ),
    )
    db.commit()
    return {
        "comment_id": comment_id, "body": body, "sentiment": sentiment,
        "sensitive": 1 if sensitive else 0, "reason": reason, "updated_at": moment,
    }


def suggest_comment_reply(db, account_id, hold, asker=None):
    """Draft one human-reviewed reply. Nothing is sent or liked."""
    asker = asker or ollama_chat
    comment_id = str((hold or {}).get("comment_id") or "").strip()
    if not comment_id:
        return None, "That waiting comment is no longer available."
    kind = "complaint" if (hold or {}).get("kind") == "complaint" else "question"
    body = " ".join(str((hold or {}).get("body") or "").split())[:500]
    if not body:
        return None, "That waiting comment has no text."
    workspace_id = account_workspace_id(db, account_id)
    brand = brand_profile_text(db, account_id)
    knowledge = brand_knowledge_text(db, account_id, body)
    tone = reply_tone_text(read_setting(db, "reply_tone", account_id) or "")
    prompt = (
        "Write one public reply a person would type on a phone. "
        "The reply must be editable by a human and is never sent automatically. "
        "Answer only the comment below. Do not invent facts, prices, refunds, medical outcomes, or timelines. "
        "A complaint about money, safety, health, legal issues, or a threat is sensitive and must be escalated. "
        "Return JSON only: {\"sentiment\": \"positive|neutral|negative\", \"sensitive\": false, "
        "\"reason\": \"short reason\", \"reply\": \"one reply under 500 characters\"}. "
        "No hashtags and no markdown.\n\n"
        f"Comment type: {kind}\n"
        f"Author: {(hold or {}).get('author') or 'Someone'}\n"
        f"Comment: {body}\n"
        + (("Reply tone: " + tone + " ") if tone else "")
        + (("Brand rules: " + brand + " ") if brand else "")
        + (("Approved brand sources: " + knowledge) if knowledge else "")
    )
    try:
        parsed = asker(prompt, None)
    except Exception as error:
        return None, scrub(error)
    if not isinstance(parsed, dict):
        return None, "The model did not return a reply suggestion."
    reply = " ".join(str(parsed.get("reply") or "").split())[:500]
    sentiment = str(parsed.get("sentiment") or "neutral").lower()
    if sentiment not in SUGGESTION_SENTIMENTS:
        sentiment = "neutral"
    sensitive = bool(parsed.get("sensitive")) or kind == "complaint" or sensitive_comment(body)
    reason = " ".join(str(parsed.get("reason") or "").split())[:240]
    if sensitive and not reason:
        reason = "Sensitive case. Review before replying."
    if not reply and not sensitive:
        return None, "The model did not return a usable reply."
    saved = save_comment_suggestion(
        db, workspace_id, account_id, comment_id, reply, sentiment, sensitive, reason
    )
    return saved, None


def reply_plan(comment_text, author="", network="", recent=None, tone=""):
    """kind is compliment, question, complaint, skip, or down. down means the model call failed."""
    mention = comment_mention(author, network)
    cleaned = " ".join((comment_text or "").split())[:500]
    if not cleaned:
        return {"kind": "compliment", "message": address_reply("", mention)}
    who = mention or "(none). Do not invent a name or an @handle."
    lines = [line for line in (recent or []) if line][:6]
    avoid = ""
    if lines:
        avoid = "Do not repeat these replies:\n" + "\n".join(f"- {line}" for line in lines) + "\n"
    custom = reply_tone_text(tone)
    if custom:
        voice = "Follow this tone: " + custom + " "
    else:
        voice = (
            "Be casual, funny, and a little witty. React to what they actually wrote. "
            "One or two short sentences. Use their name once if a name is given. "
            "Use one emoji, such as 😂 😄 😅 🙃 or ✨. "
        )
    prompt = (
        "Write one public reply to this comment, the way a real person types on their phone. "
        + voice
        + "Reply in the language of the comment. Hindi and Hinglish stay as they are. "
        "Do not sound like a consultant, a brand, or a generated reply. "
        "Do not say kind words, means a lot, so glad, thank you so much, or your support. "
        "Do not flirt, do not compliment a body, and do not use a pet name. "
        "kind is compliment, question, complaint, or skip. "
        "A question asks for something. A complaint is anger or a problem. "
        "skip is emoji only, spam, or giveaway bait. compliment is a comment worth a thank-you. "
        "Write reply only when kind is compliment. "
        + avoid
        + 'Reply with JSON only: {"kind": "compliment", "reply": ""}\n\n'
        f"Name: {who}\nComment:\n{cleaned}"
    )
    _REPLY_FIRST.on = True
    try:
        parsed = ollama_chat(prompt, None)
    except Exception:
        return {"kind": "down", "message": None}
    finally:
        _REPLY_FIRST.on = False
    kind = str((parsed or {}).get("kind") or "compliment").strip().lower() if isinstance(parsed, dict) else "compliment"
    if kind not in {"compliment", "question", "complaint", "skip"}:
        kind = "compliment"
    if kind != "compliment":
        return {"kind": kind, "message": ""}
    text = " ".join(str((parsed or {}).get("reply") or "").split())[:220] if isinstance(parsed, dict) else ""
    blocked = ("flirt", "babe", "sexy", "kiss", "darling", "gorgeous", "cutie", "love you", "honey", "sweetheart")
    lowered = text.lower()
    if not text or any(marker in lowered for marker in blocked) or any(marker in lowered for marker in STIFF_MARKERS):
        text = THANK_FALLBACK
    else:
        text = casual_line(text)
    return {"kind": "compliment", "message": address_reply(text, mention)}


def thankful_reply(comment_text, author="", network=""):
    plan = reply_plan(comment_text, author, network)
    if plan["kind"] == "down":
        return None
    if plan["kind"] != "compliment":
        return ""
    return plan["message"]


def thank_one_account(account, announce_wait=True):
    if account_platform(account) != "facebook":
        return 0, False
    account_id = account["id"]
    workspace_id = int(account.get("workspace_id") or 1)
    with db_session() as db:
        if read_setting(db, "comment_thanks", account_id) != "1":
            return 0, False
        targets = [dict(item) for item in comment_targets(db, account_id)]
        known = {
            item["comment_id"] for item in db.execute(
                "SELECT comment_id FROM comment_reply WHERE workspace_id = ?", (workspace_id,)
            )
        }
        held = {
            item["comment_id"]
            for item in db.execute("SELECT comment_id FROM comment_hold WHERE account_id = ?", (account_id,))
        }
        recent = recent_reply_lines(db, account_id)
        tone = read_setting(db, "reply_tone", account_id) or ""
    sent = 0
    errors = []
    model_down = False
    for target in targets:
        if sent >= COMMENT_THANKS_LIMIT:
            break
        comments, error = fetch_post_comments(
            target["network"],
            target["remote_id"],
            account["page_token"],
            account["page_id"],
            account.get("ig_username"),
        )
        if error:
            if not object_gone(error):
                errors.append(scrub(error))
            continue
        for comment in comments:
            if sent >= COMMENT_THANKS_LIMIT or comment["id"] in known or comment["id"] in held:
                continue
            plan = reply_plan(comment["text"], comment.get("author") or "", comment["network"], recent, tone)
            if plan["kind"] == "down" or (plan["kind"] == "compliment" and not plan["message"]):
                model_down = True
                break
            if plan["kind"] != "compliment":
                with db_session() as db:
                    store_hold(db, account_id, comment, plan["kind"])
                held.add(comment["id"])
                continue
            message = plan["message"]
            try:
                send_comment_reply(comment["network"], comment["id"], account["page_token"], message)
            except Exception as reply_error:
                errors.append(scrub(reply_error))
                continue
            with db_session() as db:
                db.execute(
                    """
                    INSERT OR IGNORE INTO comment_reply
                        (comment_id, network, remote_id, message, created_at, workspace_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        comment["id"], comment["network"], comment["remote_id"],
                        message, now_iso(), workspace_id,
                    ),
                )
                db.commit()
            known.add(comment["id"])
            sent += 1
        if model_down:
            break
    with db_session() as db:
        if sent:
            noun = "comment" if sent == 1 else "comments"
            write_setting(db, "comment_notice", f"Thanked {sent} {noun}.", account_id)
        elif any(permission_refused(error) for error in errors):
            write_setting(db, "comment_notice", REPLY_REFUSED, account_id)
        elif model_down:
            if announce_wait:
                print("thanks: reply model is not answering", file=sys.stderr)
            write_setting(db, "comment_notice", REPLY_WAITING, account_id)
        elif read_setting(db, "comment_notice", account_id) == REPLY_REFUSED:
            write_setting(db, "comment_notice", "", account_id)
    return sent, model_down


def thank_new_comments():
    with db_session() as db:
        accounts = [dict(row) for row in list_accounts(db, active_only=True)]
    total = 0
    announced = False
    for account in accounts:
        sent, model_down = thank_one_account(account, announce_wait=not announced)
        total += sent
        if model_down:
            announced = True
    return total


def like_one_account(account):
    if account_platform(account) != "facebook":
        return 0
    account_id = account["id"]
    workspace_id = int(account.get("workspace_id") or 1)
    with db_session() as db:
        if read_setting(db, "comment_likes", account_id) != "1":
            return 0
        targets = [dict(item) for item in comment_targets(db, account_id)]
        known = {
            item["comment_id"] for item in db.execute(
                "SELECT comment_id FROM comment_like WHERE workspace_id = ?", (workspace_id,)
            )
        }
        complaints = {
            item["comment_id"]
            for item in db.execute(
                "SELECT comment_id FROM comment_hold WHERE account_id = ? AND kind = 'complaint'",
                (account_id,),
            )
        }
        thanks_on = read_setting(db, "comment_thanks", account_id) == "1"
        tone = read_setting(db, "reply_tone", account_id) or ""
    sent = 0
    blocked = set()
    failed = set()
    for target in targets:
        if sent >= COMMENT_THANKS_LIMIT:
            break
        network = target["network"]
        if network in blocked:
            continue
        comments, error = fetch_post_comments(
            network,
            target["remote_id"],
            account["page_token"],
            account["page_id"],
            account.get("ig_username"),
            recent_only=False,
        )
        if error:
            if permission_refused(error):
                blocked.add(network)
            continue
        for comment in comments:
            if sent >= COMMENT_THANKS_LIMIT:
                break
            if comment["id"] in known or comment["id"] in complaints:
                continue
            if not thanks_on:
                plan = reply_plan(comment["text"], comment.get("author") or "", comment["network"], tone=tone)
                if plan["kind"] == "complaint":
                    with db_session() as db:
                        store_hold(db, account_id, comment, "complaint")
                    complaints.add(comment["id"])
                    continue
                if plan["kind"] in {"question", "skip"}:
                    with db_session() as db:
                        store_hold(db, account_id, comment, plan["kind"])
            try:
                like_comment(comment["network"], comment["id"], account)
            except Exception as like_error:
                if permission_refused(like_error):
                    blocked.add(comment["network"])
                    break
                failed.add(comment["network"])
                continue
            with db_session() as db:
                db.execute(
                    """
                    INSERT OR IGNORE INTO comment_like
                        (comment_id, network, remote_id, created_at, workspace_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        comment["id"], comment["network"], comment["remote_id"],
                        now_iso(), workspace_id,
                    ),
                )
                db.commit()
            known.add(comment["id"])
            sent += 1
    with db_session() as db:
        if sent:
            noun = "comment" if sent == 1 else "comments"
            notice = f"Liked {sent} {noun}."
            if "instagram" in blocked:
                notice += " Instagram likes are not allowed with this login yet."
            elif "facebook" in blocked:
                notice += " Facebook likes are not allowed with this login yet."
            write_setting(db, "comment_like_notice", notice, account_id)
        elif blocked == {"instagram"}:
            write_setting(db, "comment_like_notice", LIKE_REFUSED_IG, account_id)
        elif blocked == {"facebook"}:
            write_setting(db, "comment_like_notice", LIKE_REFUSED_FB, account_id)
        elif blocked:
            write_setting(db, "comment_like_notice", LIKE_REFUSED, account_id)
        elif "instagram" in failed:
            write_setting(db, "comment_like_notice", LIKE_FAILED_IG, account_id)
        elif read_setting(db, "comment_like_notice", account_id) in {LIKE_REFUSED, LIKE_REFUSED_IG, LIKE_REFUSED_FB, LIKE_FAILED_IG}:
            write_setting(db, "comment_like_notice", "", account_id)
    return sent


def like_new_comments():
    with db_session() as db:
        accounts = [dict(row) for row in list_accounts(db, active_only=True)]
    return sum(like_one_account(account) for account in accounts)


def run_comment_thanks():
    try:
        thank_new_comments()
    except Exception as error:
        print("thanks:", scrub(error), file=sys.stderr)
    try:
        like_new_comments()
    except Exception as error:
        print("likes:", scrub(error), file=sys.stderr)
    finally:
        if COMMENT_LOCK.locked():
            COMMENT_LOCK.release()


def start_comment_thanks():
    if not COMMENT_LOCK.acquire(blocking=False):
        return False
    thread = threading.Thread(target=run_comment_thanks, name="personal-poster-thanks", daemon=True)
    thread.start()
    return True


MESSAGE_NEEDS_RECONNECT = (
    "Reconnect Facebook and allow Instagram messages. "
    "The saved login can publish and reply to comments, but it cannot read the inbox yet."
)
MESSAGE_WINDOW_CLOSED = (
    "This chat is older than 24 hours. Instagram only accepts a reply inside that window."
)
MESSAGE_STANDARD_NOTE = (
    "Until Meta reviews this app, a reply can reach only people who have a role on the app. "
    "The other person has to message first. Nothing is sent until you press Send."
)


def graph_time(value):
    text = str(value or "").strip()
    if len(text) >= 5 and text[-5] in "+-" and text[-4:].isdigit() and ":" not in text[-5:]:
        text = text[:-2] + ":" + text[-2:]
    return text


def newer_time(left, right):
    first = parse_iso(graph_time(left))
    second = parse_iso(graph_time(right))
    if first is None:
        return graph_time(right)
    if second is None:
        return graph_time(left)
    return graph_time(left) if first >= second else graph_time(right)


def message_window_open(last_inbound_at, now=None):
    moment = parse_iso(graph_time(last_inbound_at))
    if moment is None:
        return False
    current = now or datetime.now(timezone.utc)
    return current - moment <= IG_MESSAGE_WINDOW


def ig_identity(account):
    return {str(account.get("ig_user_id") or ""), str(account.get("page_id") or "")} - {""}


def message_from_us(message, account):
    sender = message.get("from") or {}
    sender_id = str(sender.get("id") or "")
    handle = str(sender.get("username") or "").strip().lower()
    username = str(account.get("ig_username") or "").strip().lower()
    if sender_id and sender_id in ig_identity(account):
        return True
    return bool(handle and username and handle == username)


def other_participant(conversation, account):
    people = ((conversation.get("participants") or {}).get("data") or [])
    username = str(account.get("ig_username") or "").strip().lower()
    ours = ig_identity(account)
    for person in people:
        person_id = str(person.get("id") or "")
        handle = str(person.get("username") or "").strip().lower()
        if person_id in ours or (handle and handle == username):
            continue
        name = str(person.get("username") or person.get("name") or "").strip()
        return person_id, name
    return "", ""


def store_ig_conversation(db, account, conversation):
    conversation_id = str(conversation.get("id") or "").strip()
    if not conversation_id:
        return ""
    participant_id, participant_name = other_participant(conversation, account)
    updated = graph_time(conversation.get("updated_time"))
    last_inbound = ""
    for message in ((conversation.get("messages") or {}).get("data") or []):
        message_id = str(message.get("id") or "").strip()
        if not message_id:
            continue
        created = graph_time(message.get("created_time"))
        from_us = 1 if message_from_us(message, account) else 0
        sender = message.get("from") or {}
        db.execute(
            """
            INSERT OR IGNORE INTO ig_message (
                message_id, conversation_id, account_id, workspace_id,
                sender_id, sender_name, body, created_at, from_us, sent_by_app
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                message_id, conversation_id, int(account["id"]),
                int(account.get("workspace_id") or 1),
                str(sender.get("id") or ""),
                str(sender.get("username") or sender.get("name") or ""),
                str(message.get("message") or ""),
                created, from_us,
            ),
        )
        if not from_us:
            last_inbound = newer_time(last_inbound, created)
    existing = db.execute(
        "SELECT participant_id, participant_name, last_inbound_at FROM ig_conversation WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    if existing is not None:
        if not participant_id:
            participant_id = existing["participant_id"] or ""
        if not participant_name:
            participant_name = existing["participant_name"] or ""
        last_inbound = newer_time(existing["last_inbound_at"], last_inbound)
    db.execute(
        """
        INSERT INTO ig_conversation (
            conversation_id, account_id, workspace_id, participant_id,
            participant_name, updated_time, last_inbound_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(conversation_id) DO UPDATE SET
            participant_id = excluded.participant_id,
            participant_name = excluded.participant_name,
            updated_time = excluded.updated_time,
            last_inbound_at = excluded.last_inbound_at
        """,
        (
            conversation_id, int(account["id"]), int(account.get("workspace_id") or 1),
            participant_id, participant_name, updated, last_inbound,
        ),
    )
    return conversation_id


def sync_ig_account(account, db=None):
    """Read Instagram chats for one Page. This never sends a message."""
    if account_platform(account) != "facebook" or not account.get("ig_user_id"):
        return 0
    payload, error = graph_optional(
        f"{account['page_id']}/conversations",
        {
            "platform": "instagram",
            "fields": "id,updated_time,participants,messages.limit(25){id,message,from,created_time}",
            "limit": "20",
            "access_token": account["page_token"],
        },
        timeout=20,
    )

    def remember(connection):
        if error:
            notice = MESSAGE_NEEDS_RECONNECT if permission_refused(error) else scrub(error)
            write_setting(connection, "ig_message_notice", notice, account["id"])
            return 0
        count = 0
        for conversation in (payload or {}).get("data") or []:
            if store_ig_conversation(connection, account, conversation):
                count += 1
        write_setting(connection, "ig_message_notice", "", account["id"])
        write_setting(connection, "ig_message_sync_at", now_iso(), account["id"])
        connection.commit()
        return count

    if db is not None:
        return remember(db)
    with db_session() as owned:
        return remember(owned)


def sync_ig_inboxes():
    with db_session() as db:
        accounts = [dict(row) for row in list_accounts(db, active_only=True)]
        due = []
        for account in accounts:
            if account_platform(account) != "facebook" or not account.get("ig_user_id"):
                continue
            if read_setting(db, "ig_message_watch", account["id"]) != "1":
                continue
            last = parse_iso(read_setting(db, "ig_message_sync_at", account["id"]))
            if last is not None and datetime.now(timezone.utc) - last < IG_SYNC_PAUSE:
                continue
            due.append(account)
    for account in due:
        try:
            sync_ig_account(account)
        except Exception as error:
            print("messages:", scrub(error), file=sys.stderr)


def ig_conversations(db, account):
    return db.execute(
        """
        SELECT * FROM ig_conversation
        WHERE account_id = ? AND workspace_id = ?
        ORDER BY updated_time DESC, conversation_id
        """,
        (int(account["id"]), int(account.get("workspace_id") or 1)),
    ).fetchall()


def ig_thread(db, account, conversation_id):
    return db.execute(
        """
        SELECT * FROM ig_message
        WHERE conversation_id = ? AND account_id = ? AND workspace_id = ?
        ORDER BY created_at, message_id
        """,
        (conversation_id, int(account["id"]), int(account.get("workspace_id") or 1)),
    ).fetchall()


def load_ig_conversation(db, account, conversation_id):
    return db.execute(
        """
        SELECT * FROM ig_conversation
        WHERE conversation_id = ? AND account_id = ? AND workspace_id = ?
        """,
        (conversation_id, int(account["id"]), int(account.get("workspace_id") or 1)),
    ).fetchone()


def send_ig_reply(account, conversation, body):
    """Send one typed reply. Returns (message id, error)."""
    text = " ".join(str(body or "").split())
    if not text:
        return None, "Write a message before sending."
    if len(text) > IG_MESSAGE_LIMIT:
        return None, "A message can be at most 1,000 characters."
    if not message_window_open(conversation["last_inbound_at"]):
        return None, MESSAGE_WINDOW_CLOSED
    recipient = str(conversation["participant_id"] or "").strip()
    if not recipient:
        return None, "This chat has no recipient yet."
    try:
        payload = graph_post(
            f"{account['page_id']}/messages",
            account["page_token"],
            {
                "recipient": json.dumps({"id": recipient}),
                "message": json.dumps({"text": text}),
                "messaging_type": "RESPONSE",
            },
            timeout=20,
        )
    except RuntimeError as error:
        if permission_refused(error):
            return None, MESSAGE_NEEDS_RECONNECT
        return None, scrub(error)
    message_id = str((payload or {}).get("message_id") or (payload or {}).get("id") or "")
    if not message_id:
        message_id = "local-" + secrets.token_hex(8)
    return message_id, None


def store_sent_message(db, account, conversation_id, message_id, body):
    db.execute(
        """
        INSERT OR IGNORE INTO ig_message (
            message_id, conversation_id, account_id, workspace_id,
            sender_id, sender_name, body, created_at, from_us, sent_by_app
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1)
        """,
        (
            message_id, conversation_id, int(account["id"]),
            int(account.get("workspace_id") or 1),
            str(account.get("ig_user_id") or ""),
            str(account.get("ig_username") or ""),
            body, now_iso(),
        ),
    )
    db.commit()


def render_messages(account, conversations, thread, selected, notice="", error=""):
    if account is None:
        return page_shell(
            "Messages",
            '<section class="panel"><h1>Messages</h1>'
            '<p>Add a Facebook Page on Connections before reading Instagram messages.</p>'
            '<p><a class="create" href="/connections">Connections</a></p></section>',
        )
    title = html.escape(account.get("page_name") or "This Page")
    username = html.escape(account.get("ig_username") or "")
    who = f"{title} · @{username}" if username else title
    rows = []
    for item in conversations:
        label = item["participant_name"] or item["participant_id"] or "Instagram chat"
        mark = " on" if item["conversation_id"] == selected else ""
        href = "/messages?c=" + quote(item["conversation_id"], safe="")
        rows.append(
            f'<li><a class="{mark.strip()}" href="{href}">'
            f'<strong>{html.escape(label)}</strong>'
            f'<time>{html.escape(format_ist(item["updated_time"]))}</time></a></li>'
        )
    listing = "".join(rows) or "<li><p>No Instagram messages yet.</p></li>"
    bubbles = []
    for item in thread or []:
        kind = "bubble us" if item["from_us"] else "bubble"
        body = html.escape(item["body"] or "").replace("\n", "<br>") or "<em>Attachment</em>"
        bubbles.append(
            f'<div class="{kind}">{body}<time>{html.escape(format_ist(item["created_at"]))}</time></div>'
        )
    selected_row = None
    for item in conversations:
        if item["conversation_id"] == selected:
            selected_row = item
            break
    composer = "<p>Choose a chat.</p>"
    if selected and selected_row is None:
        composer = "<p>That chat is not on this Page.</p>"
    elif selected_row is not None:
        if message_window_open(selected_row["last_inbound_at"]) and selected_row["participant_id"]:
            composer = (
                '<form method="post" action="/messages/send">'
                f'<input type="hidden" name="conversation_id" value="{html.escape(selected, quote=True)}">'
                '<label class="field">Reply<textarea name="body" rows="3" maxlength="1000" '
                'placeholder="Write the reply you want to send."></textarea></label>'
                '<button class="create" type="submit">Send</button>'
                "</form>"
            )
        elif not selected_row["participant_id"]:
            composer = "<p>This chat has no recipient yet.</p>"
        else:
            composer = f"<p>{html.escape(MESSAGE_WINDOW_CLOSED)}</p>"
    alert = error_page([error]) if error else ""
    status = f'<p class="status-line">{html.escape(notice)}</p>' if notice else ""
    missing = ""
    if not account.get("ig_user_id"):
        missing = "<p>This Page has no linked Instagram account.</p>"
        listing = ""
        composer = ""
    body = f"""
    <section class="panel">
      <div class="page-head"><div>
        <h1>Messages</h1>
        <p>Instagram direct messages for {who}. A reply goes out only when you press Send.</p>
      </div>
      <form method="post" action="/messages/refresh"><button class="create" type="submit">Refresh</button></form>
      </div>
      <p class="status-line">{html.escape(MESSAGE_STANDARD_NOTE)}</p>
      {status}{alert}{missing}
      <div class="message-layout">
        <ul class="message-list">{listing}</ul>
        <div class="message-thread">{"".join(bubbles)}{composer}</div>
      </div>
    </section>
    """
    return page_shell("Messages", body)


UPDATES_POLL_SECONDS = 45
UPDATES_SCRIPT = """<script data-poll="updates">
(function () {
  var known = null, dirty = false;
  document.addEventListener("input", function () { dirty = true; }, true);
  document.addEventListener("change", function () { dirty = true; }, true);
  function busy() {
    var el = document.activeElement;
    if (document.getElementById("prepare-progress")) return true;
    return document.hidden || dirty || (el && /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  }
  function check() {
    fetch("/updates", {cache: "no-store"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (!data || typeof data.version !== "string") return;
      if (known === null) { known = data.version; return; }
      if (data.version !== known && !busy()) location.reload();
    }).catch(function () {});
  }
  check();
  setInterval(check, %d);
})();
</script>""" % (UPDATES_POLL_SECONDS * 1000)


def updates_version(db):
    row = db.execute(
        """
        SELECT
            (SELECT COALESCE(MAX(updated_at), '') || ':' || COUNT(*) FROM post),
            (SELECT COALESCE(MAX(updated_at), '') || ':' || COUNT(*) FROM delivery),
            (SELECT COALESCE(MAX(fetched_at), '') || ':' || COUNT(*) FROM metric_point),
            (SELECT COALESCE(MAX(fetched_at), '') || ':' || COUNT(*) FROM metric_snapshot),
            (SELECT COALESCE(MAX(fetched_at), '') || ':' || COUNT(*) FROM post_stat),
            (SELECT COUNT(*) FROM comment_reply),
            (SELECT COUNT(*) FROM ig_message)
        """
    ).fetchone()
    return hashlib.sha256("|".join(str(value) for value in row).encode()).hexdigest()[:16]


SHELL_CSS = r"""
  /* ============ design tokens ============ */
  :root {
    color-scheme: light;
    --ink: #16131F;
    --ink-2: #241F33;
    --body: #393347;
    --muted: #6E6880;
    --muted-2: #8B859C;
    --line: #EAE8F1;
    --line-strong: #D6D2E2;
    --control-border: #B7B1C6;
    --bg: #F6F6F9;
    --card: #FFFFFF;
    --surface-2: #FBFAFE;
    --surface-3: #F1EFF7;
    --primary: #5B4CF5;
    --primary-hover: #4A3BE0;
    --primary-soft: #EEECFF;
    --primary-ring: rgba(91, 76, 245, .26);
    --spark: #DFFF4F;
    --lime: var(--spark);
    --both: var(--primary);
    --fb: #1877F2;
    --ig: #E1306C;
    --ok: #0E9F6E;  --ok-bg: #E6F7F1;
    --warn: #B45309; --warn-bg: #FEF3C7;
    --err: #DC2626; --err-bg: #FEE2E2;
    --info: #2563EB; --info-bg: #EFF6FF;
    --draft: #7C3AED; --draft-bg: #F3E8FF;
    --good: #8CC63F; --good-2: #DDF2B8;
    --pink: #F7D7EA; --pink-strong: #E56AA4;
    --r-xs: 6px; --r-sm: 10px; --r-md: 14px; --r-lg: 18px; --r-xl: 24px; --r-full: 999px;
    --sh-1: 0 1px 2px rgba(22, 19, 31, .04), 0 1px 3px rgba(22, 19, 31, .03);
    --sh-2: 0 4px 12px rgba(22, 19, 31, .05), 0 1px 3px rgba(22, 19, 31, .03);
    --sh-3: 0 18px 44px rgba(22, 19, 31, .10), 0 4px 12px rgba(22, 19, 31, .05);
    --ease: 160ms cubic-bezier(.2, 0, 0, 1);
    --font: "Inter", "Inter var", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  }
  @font-face {
    font-family: "Inter";
    font-style: normal;
    font-weight: 100 900;
    font-display: swap;
    src: url("/fonts/inter-var.woff2") format("woff2");
  }
  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  body {
    margin: 0;
    background: var(--bg);
    background-image: radial-gradient(900px 300px at 62% -180px, rgba(91, 76, 245, .06), transparent 70%);
    color: var(--ink);
    font: 450 14px/1.5 var(--font);
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }
  ::selection { background: var(--primary-soft); color: var(--primary); }
  a:focus-visible, button:focus-visible, input:focus-visible, textarea:focus-visible,
  select:focus-visible, summary:focus-visible {
    outline: none;
    box-shadow: 0 0 0 3px var(--primary-ring);
    border-radius: var(--r-sm);
  }
  a { color: inherit; }
  svg { flex: none; }

  /* ============ top bar ============ */
  .topbar {
    position: sticky; top: 0; z-index: 40;
    height: 62px;
    display: flex; align-items: center; gap: 14px;
    padding: 0 20px;
    background: rgba(255, 255, 255, .92);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--line);
  }
  .brand {
    display: inline-flex; align-items: center; gap: 10px;
    color: var(--ink); text-decoration: none;
    font-weight: 650; font-size: 15px; letter-spacing: -0.02em;
    white-space: nowrap;
  }
  .brand i {
    width: 30px; height: 30px; border-radius: 9px;
    background: var(--ink);
    display: inline-block; position: relative; flex: none;
    box-shadow: 0 1px 2px rgba(22, 19, 31, .25);
  }
  .brand i::after {
    content: ""; position: absolute; left: 9px; top: 9px;
    width: 11px; height: 11px; border-radius: 4px; background: var(--spark);
  }
  .topbar-right { margin-left: auto; display: flex; align-items: center; gap: 8px; }
  .ws-switch { display: flex; align-items: center; gap: 8px; }
  .ws-avatar {
    width: 28px; height: 28px; border-radius: 9px;
    background: linear-gradient(135deg, #A79DFB, #5B4CF5);
    color: #fff; display: grid; place-items: center;
    font-size: 10px; font-weight: 700; flex: none;
    box-shadow: inset 0 0 0 1px rgba(255, 255, 255, .22);
  }
  .account-switch { display: flex; align-items: center; gap: 8px; margin: 0; }
  .account-switch select {
    max-width: 15rem; height: 36px;
    background: #fff; color: var(--ink);
    border: 1px solid var(--line-strong);
    border-radius: 10px;
    padding: 0 30px 0 12px;
    font: 550 12.5px var(--font);
    appearance: none;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='10' viewBox='0 0 24 24' fill='none' stroke='%236E6880' stroke-width='2.4' stroke-linecap='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 10px center;
    cursor: pointer;
    transition: border-color var(--ease), box-shadow var(--ease), background-color var(--ease);
  }
  .account-switch select:hover { border-color: var(--muted-2); background-color: var(--surface-2); }
  .topbar .create { margin-left: 0; }
  .create svg { width: 15px; height: 15px; }
  .create span { display: inline; }

  /* ============ buttons ============ */
  button, .create {
    height: 34px; padding: 0 13px;
    background: var(--primary); color: #fff;
    border: 1px solid transparent; border-radius: var(--r-sm);
    font: 600 12.5px var(--font);
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    cursor: pointer; text-decoration: none; white-space: nowrap; flex: none;
    box-shadow: 0 1px 2px rgba(91, 76, 245, .32);
    transition: background-color var(--ease), border-color var(--ease), color var(--ease),
                box-shadow var(--ease), transform var(--ease);
  }
  button:hover, .create:hover { background: var(--primary-hover); color: #fff; transform: translateY(-1px); box-shadow: 0 5px 14px rgba(91, 76, 245, .28); }
  button:active, .create:active { transform: translateY(0); }
  button:disabled, .connect-btn:disabled { opacity: .5; cursor: not-allowed; transform: none; box-shadow: none; }
  button.quiet, button.pill, a.pill {
    height: 30px; padding: 0 11px;
    background: #fff; color: var(--ink);
    border: 1px solid var(--line-strong); border-radius: var(--r-full);
    font: 600 12px var(--font);
    box-shadow: none;
  }
  button.pill:hover, a.pill:hover, .quiet:hover {
    background: var(--surface-2); border-color: var(--muted-2); color: var(--ink);
    transform: none; box-shadow: none;
  }
  a.pill.on { background: var(--ink); border-color: var(--ink); color: #fff; }
  a.pill.on:hover { background: var(--ink-2); }
  button.danger {
    background: #fff; color: var(--err);
    border: 1px solid #F3C2C2; border-radius: var(--r-full);
    box-shadow: none;
  }
  button.danger:hover { background: #FFF7F7; border-color: #E8A6A6; color: var(--err); transform: none; box-shadow: none; }
  form.inline { display: inline; margin: 0; }

  /* ============ layout: app grid, rail, main ============ */
  .app { display: grid; grid-template-columns: 248px minmax(0, 1fr); align-items: start; }
  .rail {
    position: sticky; top: 62px; align-self: start;
    height: calc(100vh - 62px);
    padding: 18px 14px 16px;
    display: flex; flex-direction: column;
    background: #fff; border-right: 1px solid var(--line);
  }
  .rail-label {
    display: block; padding: 0 10px; margin: 0 0 7px;
    font-size: 10.5px; font-weight: 650; letter-spacing: .09em;
    text-transform: uppercase; color: var(--muted-2);
  }
  .rail-label + .rail-label, .sidenav .rail-label { margin-top: 14px; }
  .sidenav { display: flex; flex-direction: column; gap: 2px; }
  .sidenav a {
    display: flex; align-items: center; gap: 10px;
    height: 38px; padding: 0 10px; border-radius: var(--r-sm);
    color: var(--muted); font-weight: 550; font-size: 13.5px;
    text-decoration: none;
    transition: background-color var(--ease), color var(--ease);
  }
  .sidenav a svg { width: 17px; height: 17px; }
  .sidenav a:hover { background: var(--surface-3); color: var(--ink); }
  .sidenav a.on { background: var(--primary-soft); color: var(--primary); font-weight: 600; }
  .rail-foot { margin-top: auto; }
  .rail-note {
    margin: 0; padding: 10px 11px;
    background: var(--surface-2); border: 1px solid var(--line); border-radius: 12px;
    color: var(--muted-2); font-size: 10.5px; line-height: 1.5;
    display: flex; gap: 9px; align-items: flex-start;
  }
  .rail-note::before {
    content: ""; width: 7px; height: 7px; border-radius: 50%;
    background: var(--ok); margin-top: 4px; flex: none;
    box-shadow: 0 0 0 3px var(--ok-bg);
  }
  main { width: min(1240px, calc(100% - 3rem)); margin: 0 auto; padding: 26px 0 64px; }
  h1 { margin: 0; font-size: 30px; line-height: 1.2; font-weight: 650; letter-spacing: -0.028em; }
  h2 { margin: 0; font-size: 16.5px; font-weight: 600; letter-spacing: -0.012em; }
  h3 { margin: 12px 0 8px; font-size: 14px; font-weight: 600; }
  .page-head { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; margin-bottom: 18px; }
  .page-head h1 + p, .page-head h1 + .hint, .page-head h1 + .muted { margin: 6px 0 0; }
  .page-head .sub { display: flex; flex-wrap: wrap; align-items: center; gap: 0 6px; margin: 6px 0 0; font-size: 12.5px; color: var(--muted); }
  .page-head .sub .sep { color: var(--line-strong); }
  .filter-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin: 0 0 18px; }
  .filter-row .network-strip { margin-top: 0; }
  .status-line { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 14px; font-size: 11.5px; color: var(--muted-2); margin: 8px 0 0; }
  .status-line p { margin: 0; font-size: 11.5px; }
  .status-line .muted, .status-line .hint { color: var(--muted-2); font-size: 11.5px; }
  .status-line .warn { display: inline-flex; margin: 0; padding: 2px 8px; font-size: 11px; border-radius: var(--r-full); background: var(--warn-bg); border-color: #FDE68A; color: var(--warn); }
  .status-line p:first-child::before {
    content: ""; display: inline-block; width: 6px; height: 6px; border-radius: 50%;
    background: var(--ok); margin-right: 6px; vertical-align: 1px;
    box-shadow: 0 0 0 3px var(--ok-bg);
  }
  .status-line p.warn::before { background: var(--warn); box-shadow: 0 0 0 3px var(--warn-bg); }
  .head-actions { display: flex; gap: 8px; align-items: center; flex: none; padding-top: 4px; }
  .muted { color: var(--muted); }
  .hint { color: var(--muted); font-size: 12.5px; }
  p.muted, p.hint { line-height: 1.55; }

  /* banners + progress */
  .error, .warn {
    display: block; border-radius: 12px; padding: 10px 13px; margin: 0 0 14px;
    font-size: 12.5px; overflow-wrap: anywhere; border: 1px solid;
  }
  .error { background: var(--err-bg); border-color: #F5C2C2; color: #7F1D1D; }
  .warn { background: var(--warn-bg); border-color: #FDE68A; color: #78350F; }
  .error ul { margin: 0; padding-left: 18px; }
  .progress-line, .progress-step { margin: 0; }
  .progress-step { margin-top: 5px; }
  .progress-bar { height: 7px; margin-top: 10px; background: var(--surface-3); border-radius: var(--r-full); overflow: hidden; }
  .progress-bar span { display: block; height: 100%; background: var(--primary); border-radius: var(--r-full); }
  .progress-log { margin: 8px 0 0; padding-left: 18px; color: var(--muted); font-size: 12px; }
  .progress-log li { margin: 2px 0; }

  /* ============ cards / panels ============ */
  .panel {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: var(--r-lg);
    padding: 18px 20px 20px;
    box-shadow: var(--sh-1);
    margin: 0 0 14px;
  }
  .panel > h2:first-child, .panel > .panel-head:first-child { margin-top: 0; }
  .panel > p:first-child { margin-top: 0; }
  .panel > p:last-child { margin-bottom: 0; }
  .panel-head { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; }
  .panel.facebook { border-left: 3px solid var(--fb); }
  .panel.instagram { border-left: 3px solid var(--ig); }
  .panel.youtube { border-left: 3px solid #FF0033; }
  .tool-fold {
    border: 1px solid var(--line); border-radius: var(--r-md);
    background: #fff; margin: 0 0 10px; padding: 2px 14px 4px;
  }
  .tool-fold > summary { cursor: pointer; font-weight: 600; font-size: 13.5px; padding: 10px 0; list-style: none; }
  .tool-fold > summary::-webkit-details-marker { display: none; }
  .tool-fold > summary::after { content: "+"; margin-left: auto; color: var(--muted-2); font-weight: 450; float: right; }
  .tool-fold[open] > summary { border-bottom: 1px solid var(--line); margin-bottom: 8px; }
  .tool-fold[open] > summary::after { content: "–"; }
  .tool-fold .panel { border: 0; box-shadow: none; padding: 0 0 8px; margin: 0; background: transparent; }
  .tool-fold .panel > h2 { display: none; }
  .settings-fold { margin: 0 0 14px; }
  .settings-fold > summary {
    cursor: pointer; font-weight: 600; font-size: 13px; color: var(--muted);
    padding: 10px 13px; border: 1px solid var(--line); border-radius: 12px; background: #fff;
    list-style: none; transition: border-color var(--ease), color var(--ease);
  }
  .settings-fold > summary:hover { border-color: var(--muted-2); color: var(--ink); }
  .settings-fold > summary::-webkit-details-marker { display: none; }
  .settings-fold > summary::before { content: "▸ "; color: var(--muted-2); }
  .settings-fold[open] > summary::before { content: "▾ "; }
  .settings-fold[open] > summary { border-radius: 12px 12px 0 0; border-bottom: 0; }
  .settings-fold .settings-body {
    border: 1px solid var(--line); border-top: 0; border-radius: 0 0 12px 12px;
    background: #fff; padding: 4px 14px 14px;
  }
  .settings-fold .settings-body > .panel { border: 0; box-shadow: none; padding: 0 0 8px; margin: 0; }

  /* ============ KPI strip ============ */
  .result-strip { padding: 18px 20px 14px; }
  .result-strip h2 { margin-bottom: 12px; }
  .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .kpi {
    position: relative;
    background: #fff; border: 1px solid var(--line); border-radius: var(--r-md);
    padding: 13px 14px 12px; min-height: 92px;
    display: flex; flex-direction: column; gap: 4px;
    transition: box-shadow var(--ease), border-color var(--ease), transform var(--ease);
  }
  .kpi .badge {
    position: absolute; top: 12px; right: 12px;
    width: 20px; height: 20px; font-size: 9px;
    color: #fff; letter-spacing: 0; text-transform: none;
  }
  .kpi > span:not(.badge) { padding-right: 24px; }
  .kpi .badge svg { width: 11px; height: 11px; }
  .kpi:hover { box-shadow: var(--sh-2); border-color: var(--line-strong); transform: translateY(-1px); }
  .kpi span { color: var(--muted-2); font-size: 10.5px; font-weight: 650; letter-spacing: .05em; text-transform: uppercase; }
  .kpi strong { margin-top: auto; font-size: 26px; line-height: 1.15; font-weight: 650; letter-spacing: -0.03em; font-variant-numeric: tabular-nums; }
  .kpi em {
    display: inline-flex; align-items: center; gap: 4px;
    width: fit-content; margin-top: 6px; padding: 3px 8px;
    border-radius: var(--r-full);
    font-style: normal; font-size: 10.5px; font-weight: 650;
    font-variant-numeric: tabular-nums;
    color: var(--muted-2); background: var(--surface-3);
  }
  .kpi em.up { color: var(--ok); background: var(--ok-bg); }
  .kpi em.down { color: var(--err); background: var(--err-bg); }
  .kpi em.up::before { content: "↑"; font-weight: 700; }
  .kpi em.down::before { content: "↓"; font-weight: 700; }
  .kpi em.none { color: var(--muted-2); background: var(--surface-3); font-weight: 550; }

  /* ============ network strip (segmented filter) ============ */
  .network-strip {
    display: inline-flex; flex-wrap: wrap; gap: 3px;
    background: var(--surface-3); border-radius: 12px; padding: 3px;
    margin-top: 14px;
  }
  .network-strip a {
    display: inline-flex; align-items: center; gap: 6px;
    border: 0; background: transparent; color: var(--muted);
    border-radius: 9px; padding: 6px 11px;
    font-weight: 550; font-size: 12.5px; text-decoration: none;
    transition: background-color var(--ease), color var(--ease), box-shadow var(--ease);
  }
  .network-strip a:hover { color: var(--ink); }
  .network-strip a.on { background: #fff; color: var(--ink); font-weight: 600; box-shadow: var(--sh-1); }
  .network-strip .badge { width: 15px; height: 15px; }
  .net-picks { display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: center; margin-top: 8px; }
  .net-picks label { display: inline-flex; gap: 6px; align-items: center; font-size: 12.5px; }
  .badge {
    width: 18px; height: 18px; border-radius: 50%;
    display: inline-flex; align-items: center; justify-content: center;
    color: #fff; font-size: 10px; font-weight: 800;
    box-shadow: inset 0 0 0 1px rgba(255, 255, 255, .22);
  }
  .badge svg { width: 11px; height: 11px; display: block; }
  .badge.facebook { background: var(--fb); }
  .badge.instagram { background: linear-gradient(135deg, #F9CE34, #EE2A7B 55%, #6228D7); }
  .badge.youtube { background: #FF0033; }
  .badge.linkedin { background: #0A66C2; }
  .badge.x { background: #111; }
  .badge.threads { background: #000; }

  /* ============ status chips ============ */
  .status, .mini {
    display: inline-flex; align-items: center; gap: 5px;
    border-radius: var(--r-full); padding: 3px 8px;
    font-size: 10.5px; font-weight: 650; line-height: 1.4;
    background: var(--surface-3); color: var(--muted);
    text-transform: capitalize;
  }
  .mini { text-transform: none; }
  .status::before { content: ""; width: 5px; height: 5px; border-radius: 50%; background: currentColor; opacity: .85; }
  .status.queued, .status.retrying { background: var(--warn-bg); color: var(--warn); }
  .status.publishing { background: var(--info-bg); color: var(--info); }
  .status.published { background: var(--ok-bg); color: var(--ok); }
  .status.failed { background: var(--err-bg); color: var(--err); }
  .status.cancelled { background: var(--surface-3); color: var(--muted-2); }
  .status.draft { background: var(--draft-bg); color: var(--draft); }

  /* ============ posts ============ */
  .post-list { display: grid; gap: 10px; }
  .post-card, .plan-card {
    display: flex; gap: 11px; align-items: flex-start;
    color: var(--ink); background: #fff;
    border: 1px solid var(--line); border-left: 3px solid var(--line-strong);
    border-radius: var(--r-md); padding: 11px 13px;
    text-decoration: none;
    transition: border-color var(--ease), box-shadow var(--ease), transform var(--ease);
  }
  .post-card { flex-wrap: wrap; }
  .post-card > div, .plan-card > div { flex: 1; min-width: 0; }
  .post-card > .post-main { display: flex; gap: 11px; align-items: flex-start; flex: 1 1 100%; min-width: 0; }
  .post-main > div { flex: 1; min-width: 0; }
  .post-card.facebook, .plan-card.facebook { border-left-color: var(--fb); }
  .post-card.instagram, .plan-card.instagram { border-left-color: var(--ig); }
  .plan-card.both { border-left-color: var(--primary); }
  .post-card img, .plan-card img { width: 60px; height: 60px; object-fit: cover; border-radius: 10px; flex: none; }
  .post-top, .plan-main { display: flex; gap: 7px; align-items: center; flex-wrap: wrap; }
  .post-card strong, .plan-card strong { display: block; margin-top: 5px; font-size: 13px; font-weight: 600; line-height: 1.4; }
  .post-card > .stats {
    flex: 1 0 100%;
    display: grid; grid-template-columns: repeat(auto-fit, minmax(96px, 132px));
    gap: 6px; justify-content: start; margin-top: 3px;
  }
  .stat {
    background: var(--surface-2); border: 1px solid var(--line);
    border-radius: 10px; padding: 6px 9px 7px; min-width: 0;
  }
  .stat span { display: block; color: var(--muted-2); font-size: 9px; font-weight: 650; letter-spacing: .05em; text-transform: uppercase; }
  .post-card .stat strong { display: block; margin: 2px 0 0; font-size: 15px; letter-spacing: -0.02em; line-height: 1.2; font-variant-numeric: tabular-nums; }
  .stat.views { background: var(--ok-bg); border-color: #B9E8D3; }
  .plan-card { display: flex; justify-content: space-between; gap: 14px; align-items: center; margin-bottom: 10px; }
  .plan-actions { display: flex; gap: 6px; align-items: center; flex: none; }
  .post-block { border: 1px solid var(--line); border-left: 3px solid var(--line-strong); border-radius: var(--r-md); background: #fff; overflow: hidden; }
  .post-block.facebook { border-left-color: var(--fb); }
  .post-block.instagram { border-left-color: var(--ig); }
  .post-block > .post-card { border: 0; border-radius: 0; }
  .thread { border-top: 1px solid var(--line); padding: 0 13px 4px; background: var(--surface-2); }
  .comment { display: flex; gap: 10px; align-items: flex-start; padding: 10px 0; border-top: 1px solid var(--line); }
  .thread .comment:first-child { border-top: 0; }
  .comment > div { min-width: 0; flex: 1; }
  .comment p { margin: 3px 0 0; overflow-wrap: anywhere; font-size: 12.5px; }
  .avatar {
    width: 32px; height: 32px; border-radius: 50%;
    background: var(--primary-soft); color: var(--primary);
    font-size: 11px; font-weight: 700;
    display: inline-flex; align-items: center; justify-content: center; flex: none;
    box-shadow: inset 0 0 0 1px rgba(22, 19, 31, .05);
  }
  .avatar.ig { background: #FDE8EF; color: var(--ig); }
  .reply { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; background: #fff; border: 1px solid var(--line); border-radius: 12px; padding: 8px 10px; }
  .trend-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
  .trend-head h2 { margin: 0; }
  .trend-head .hint { margin: 4px 0 0; }
  .trend-tabs { display: inline-flex; align-items: center; gap: 2px; background: var(--surface-3); border-radius: 9px; padding: 2px; flex: none; }
  .trend-tabs input { position: absolute; opacity: 0; pointer-events: none; }
  .trend-tabs label {
    padding: 5px 9px; border-radius: 6px; font-size: 11px; font-weight: 600;
    color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background-color var(--ease), color var(--ease), box-shadow var(--ease);
  }
  .trend-tabs label:hover { color: var(--ink); }
  .trend-tabs input:checked + label { background: #fff; color: var(--ink); box-shadow: var(--sh-1); }
  .trend-view { display: none; }
  .trend-card:has(.trend-tabs input[value="followers"]:checked) .trend-view[data-metric="followers"],
  .trend-card:has(.trend-tabs input[value="views"]:checked) .trend-view[data-metric="views"],
  .trend-card:has(.trend-tabs input[value="interactions"]:checked) .trend-view[data-metric="interactions"] { display: block; }
  .trend-legend { display: flex; flex-wrap: wrap; gap: 14px; margin: 0 0 10px; font-size: 11px; font-weight: 600; color: var(--muted); }
  .chart-plot { display: grid; grid-template-columns: 40px minmax(0, 1fr); gap: 10px; align-items: stretch; margin-top: 4px; }
  .chart-y { display: flex; flex-direction: column; justify-content: space-between; padding: 2px 0 3px; text-align: right; font-size: 10px; color: var(--muted-2); font-variant-numeric: tabular-nums; }
  .chart-canvas { min-width: 0; }
  .chart-canvas svg { width: 100%; height: auto; display: block; overflow: visible; }
  .chart-x { display: flex; justify-content: space-between; margin: 5px 0 0 50px; font-size: 10px; color: var(--muted-2); font-variant-numeric: tabular-nums; }
  .chart-dot { cursor: default; transition: r var(--ease), stroke-width var(--ease); }
  .chart-dot:hover { r: 6; stroke-width: 2.8; }
  .trend-note { margin: 8px 0 0; }
  .kpi-spark { height: 30px; margin-top: 6px; }
  .kpi-spark svg { width: 100%; height: 100%; display: block; }
  .analytics-duo { display: grid; grid-template-columns: minmax(0, 1.62fr) minmax(300px, .72fr); gap: 14px; align-items: stretch; margin-bottom: 14px; }
  .analytics-duo > .panel { margin-bottom: 0; height: 100%; }
  .best-card { display: flex; flex-direction: column; }
  .best-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 5px; margin: 12px 0 10px; }
  .best-grid .day {
    display: block; min-height: 0; padding: 8px 3px; text-align: center;
    background: var(--surface-2); border-radius: 8px; border: 1px solid var(--line);
  }
  .best-grid .day span { display: block; font-size: 8.5px; font-weight: 650; letter-spacing: .05em; text-transform: uppercase; color: var(--muted-2); }
  .best-grid .day b { display: block; margin-top: 3px; font-size: 9.5px; font-weight: 600; color: var(--body); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .best-grid .day.good { background: var(--primary-soft); border-color: #DAD5FF; }
  .best-grid .day.good b { color: var(--primary); }
  .best-grid .day b.none { color: var(--line-strong); font-weight: 450; }
  .peak { display: flex; align-items: center; gap: 9px; background: var(--primary-soft); border-radius: 10px; padding: 9px 10px; margin-top: auto; }
  .peak .peak-ico { width: 26px; height: 26px; border-radius: 8px; background: #fff; display: grid; place-items: center; color: var(--primary); flex: none; box-shadow: var(--sh-1); }
  .peak b { display: block; font-size: 11px; font-weight: 600; }
  .peak span { display: block; font-size: 10px; color: var(--muted); }
  .swatch { display: inline-block; width: 9px; height: 9px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
  .week-lines { list-style: none; padding: 0; margin: 0; display: grid; }
  .week-lines li { border-bottom: 1px solid var(--line); font-size: 12.5px; }
  .week-lines li:last-child { border-bottom: 0; }
  .week-lines li.week-row {
    display: grid; grid-template-columns: 30px minmax(0, 1fr) auto;
    align-items: center; gap: 10px; padding: 9px 8px; border-radius: 9px;
  }
  .week-lines li.week-row:hover { background: var(--surface-2); }
  .week-lines li.on { background: #FBFAFF; box-shadow: inset 2px 0 0 var(--primary); }
  .week-row .avatar { width: 30px; height: 30px; font-size: 10px; }
  .week-who { min-width: 0; }
  .week-who b { display: block; font-size: 12.5px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .week-who span { display: block; font-size: 10.5px; color: var(--muted-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .week-nums { display: flex; gap: 10px; flex-wrap: wrap; justify-content: flex-end; }
  .week-delta { font-size: 11.5px; font-weight: 600; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .week-delta.up { color: var(--ok); }
  .week-delta.down { color: var(--err); }
  .week-delta.flat { color: var(--muted-2); }
  .weekly { font-weight: 600; margin: 0 0 8px; font-size: 13px; }

  /* ============ calendar ============ */
  .week-scroll { overflow-x: auto; margin-bottom: 16px; }
  .week { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 8px; }
  .month { display: flex; flex-direction: column; gap: 8px; }
  .month .day { min-height: 96px; }
  .view-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 12px; flex-wrap: wrap; margin: 4px 0 10px; }
  .view-head h2 { margin: 0; font-size: 17px; letter-spacing: -0.015em; }
  .view-head .hint { margin: 3px 0 0; }
  .view-head .draft-tools { margin: 0; }
  .draft-tools { display: inline-flex; gap: 3px; align-items: center; background: var(--surface-3); border-radius: 11px; padding: 3px; }
  .draft-tools .pill { border: 0; background: transparent; height: 28px; border-radius: 8px; }
  .draft-tools .pill:hover { background: transparent; color: var(--ink); }
  .draft-tools .pill.on, .draft-tools a.pill.on { background: #fff; color: var(--ink); box-shadow: var(--sh-1); }
  .draft-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .drafts { margin-top: 20px; }
  .drafts > h2, .planner h2.section-label { margin: 0 0 10px; }
  .draft-card { display: flex; flex-direction: column; align-items: flex-start; min-width: 0; }
  .card-delete { margin-top: 6px; padding: 4px 10px; font-size: 11px; }
  .day {
    background: #fff; border: 1px solid var(--line); border-radius: var(--r-md);
    min-height: 128px; padding: 7px;
    display: flex; flex-direction: column; gap: 5px;
    transition: border-color var(--ease), box-shadow var(--ease);
  }
  .day.past { background: var(--surface-2); }
  .day.past .day-name b { color: var(--muted-2); }
  .day.today { background: #FBFAFF; border-color: #DAD5FF; box-shadow: 0 0 0 1px #E4E0FF inset; }
  .day.good .day-name::after {
    content: ""; display: inline-block; width: 6px; height: 6px; border-radius: 2px;
    background: var(--spark); margin-left: 5px; vertical-align: 1px;
    box-shadow: 0 0 0 2px rgba(223, 255, 79, .3);
  }
  .today-mark {
    display: inline-flex; align-items: center; margin-left: 4px;
    padding: 1px 6px; border-radius: var(--r-full);
    background: var(--primary-soft); color: var(--primary);
    font-size: 9px; font-weight: 650; letter-spacing: .04em; vertical-align: 2px;
  }
  .day-name { color: var(--muted-2); font-size: 9.5px; font-weight: 650; letter-spacing: .07em; text-transform: uppercase; margin-bottom: 2px; }
  .day-name a { color: inherit; text-decoration: none; }
  .day-name a:hover b { color: var(--primary); }
  .day-name b { color: var(--ink); font-size: 15px; font-weight: 600; letter-spacing: -0.02em; margin-left: 4px; font-variant-numeric: tabular-nums; }
  .day.today .day-name b { color: var(--primary); }
  .day-month { display: block; margin-top: 1px; font-size: 9px; letter-spacing: .05em; }
  .day.drop { outline: 2px dashed var(--primary); outline-offset: -2px; }
  .heat .day { min-height: 0; padding: 8px 6px; text-align: center; }
  .day.good { box-shadow: none; }

  /* calendar post chips */
  .week-card {
    display: block; background: #fff; color: var(--ink);
    border: 1px solid var(--line); border-radius: 9px;
    padding: 6px; text-decoration: none;
    transition: border-color var(--ease), box-shadow var(--ease), transform var(--ease);
  }
  .week-card a.week-link {
    display: grid; grid-template-columns: 32px minmax(0, 1fr);
    grid-template-areas: "img top" "img state" "cap cap";
    column-gap: 7px; row-gap: 3px; align-items: center;
    color: inherit; text-decoration: none;
  }
  .week-card img { grid-area: img; width: 32px; height: 36px; object-fit: cover; border-radius: 6px; display: block; background: var(--surface-3); }
  .week-card .wc-top { grid-area: top; display: flex; align-items: center; gap: 3px; min-width: 0; }
  .week-card .wc-time { font-size: 9.5px; color: var(--muted-2); font-variant-numeric: tabular-nums; font-weight: 550; }
  .week-card .wc-top .badge { width: 12px; height: 12px; margin-left: auto; }
  .week-card .wc-top .badge + .badge { margin-left: 2px; }
  .week-card .wc-top .badge svg { width: 7px; height: 7px; }
  .week-card .wc-state { grid-area: state; display: flex; align-items: center; min-height: 15px; }
  .week-card .wc-state .status { padding: 1px 6px; font-size: 8.5px; gap: 3px; }
  .week-card .wc-state .status::before { width: 4px; height: 4px; }
  .week-card strong {
    grid-area: cap; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden; font-size: 10.5px; font-weight: 550; line-height: 1.35; overflow-wrap: anywhere;
  }
  .week-card .wc-song { display: none; }
  .week-card .mini {
    grid-column: 1 / -1; justify-self: stretch; padding: 1px 6px; font-size: 8.5px; margin-top: 2px;
    display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .week-card.failed { background: #FFF9F8; border-color: #F5D3D3; }
  .week-card[draggable="true"], .draft-card[draggable="true"] { cursor: grab; }
  .draft-card.hide, .check-row.hide { display: none; }
  .draft-filter { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin: 0 0 12px; }
  .draft-filter input[type="search"] { max-width: 260px; }
  .overview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; margin-top: 12px; }
  .overview-stat { border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; background: var(--surface-2); }
  .overview-stat b { display: block; font-size: 22px; line-height: 1.1; color: var(--ink); }
  .overview-stat span { font-size: 11.5px; color: var(--muted-2); }
  .overview-columns { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 18px; margin-top: 12px; }
  .overview-columns ul { margin: 6px 0 0; padding-left: 18px; }
  @media (max-width: 700px) { .overview-columns { grid-template-columns: 1fr; } }
  .week-card.dragging { opacity: .45; }
  .week-card form { margin: 5px 0 0; }
  .week-card form button { height: 22px; padding: 0 9px; font-size: 9.5px; border-radius: var(--r-full); box-shadow: none; background: #fff; color: var(--ink); border: 1px solid var(--line-strong); }
  .week-card form button:hover { background: var(--surface-2); color: var(--ink); transform: none; box-shadow: none; border-color: var(--muted-2); }
  .month .week-card img { height: 30px; }

  /* idea strip + library */
  .idea-strip { display: flex; gap: 10px; overflow-x: auto; margin: 0 0 14px; padding-bottom: 4px; }
  .idea-card {
    min-width: 150px; max-width: 180px;
    background: #fff; color: var(--ink);
    border: 1px solid var(--line); border-radius: var(--r-md);
    padding: 8px; text-decoration: none;
    transition: border-color var(--ease), box-shadow var(--ease), transform var(--ease);
  }
  .idea-card img { width: 100%; height: 104px; object-fit: cover; border-radius: 8px; display: block; margin-bottom: 7px; }
  .library-card { display: inline-flex; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; background: #fff; }
  .library-card img, .reel-row img { width: 56px; height: 56px; object-fit: cover; display: block; }
  .reel-file { display: flex; gap: 8px; align-items: center; min-width: 0; }
  .reel-file span { min-width: 0; overflow-wrap: anywhere; }
  .reel-row { display: flex; justify-content: space-between; gap: 10px; align-items: center; padding: 6px 0; }
  .library { margin-top: 26px; }
  .library > h2 { color: var(--muted-2); font-size: 10.5px; letter-spacing: .08em; text-transform: uppercase; margin: 0 0 4px; }
  .library > .hint { margin: 0 0 12px; }

  /* ============ planner layout ============ */
  .planner { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(0, 0.75fr); gap: 14px; align-items: start; }
  .plan-board { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(300px, 0.7fr); gap: 16px 18px; align-items: start; }
  .plan-calendar { grid-column: 1 / -1; min-width: 0; }
  .plan-posts { grid-column: 1; min-width: 0; }
  .queue-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 14px; margin-top: 14px; }
  .queue-card {
    display: flex; flex-direction: column; background: var(--card);
    border: 1px solid var(--line); border-radius: 14px; overflow: hidden;
    box-shadow: var(--sh-1); padding: 0;
  }
  .queue-thumb { position: relative; aspect-ratio: 16 / 10; background: var(--surface-2); overflow: hidden; }
  .queue-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .queue-thumb .status { position: absolute; top: 10px; left: 10px; }
  .queue-body { padding: 12px 14px 14px; display: flex; flex-direction: column; gap: 8px; }
  .queue-meta { display: flex; justify-content: space-between; gap: 8px; font-size: 11px; color: var(--muted); }
  .queue-title { color: var(--ink); font-weight: 600; font-size: 13.5px; line-height: 1.4; text-decoration: none; }
  .queue-title:hover { color: var(--primary); }
  .queue-nets { display: flex; flex-wrap: wrap; gap: 6px; }
  .queue-actions { display: flex; gap: 8px; margin-top: auto; align-items: center; flex-wrap: wrap; }
  .queue-actions form { margin: 0; }

  .upload-drawer { position: relative; }
  .upload-drawer > summary { list-style: none; cursor: pointer; }
  .upload-drawer > summary::-webkit-details-marker { display: none; }
  .upload-drawer-body {
    position: absolute; right: 0; top: 46px; z-index: 35;
    width: min(460px, 92vw); background: var(--card); border: 1px solid var(--line);
    border-radius: 16px; box-shadow: var(--sh-3); padding: 18px;
  }
  .upload-drop { border: 1.5px dashed var(--line-strong); border-radius: 12px; padding: 14px; background: var(--surface-2); }
  .media-card {
    background: var(--card); border: 1px solid var(--line); border-radius: 14px;
    overflow: hidden; box-shadow: var(--sh-1); padding: 0 0 8px; gap: 0;
  }
  .media-card .meta { display: flex; flex-direction: column; gap: 2px; padding: 8px 10px 4px; }
  .media-card .name { font-size: 12px; font-weight: 600; color: var(--ink); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .media-card .media-tags { padding: 4px 10px; }
  .media-card .media-delete { padding: 4px 10px 8px; }
  @media (max-width: 600px) {
    .upload-drawer-body { position: fixed; left: 14px; right: 14px; top: 98px; width: auto; }
  }

  .btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    min-height: 36px; padding: 7px 14px; border-radius: 10px;
    border: 1px solid var(--line-strong); background: var(--card); color: var(--ink);
    font: 600 12.5px var(--font); cursor: pointer; text-decoration: none;
  }
  .btn:hover { border-color: var(--primary); color: var(--primary); text-decoration: none; }
  .btn-primary { background: var(--primary); border-color: var(--primary); color: #fff; }
  .btn-primary:hover { background: var(--primary-hover); color: #fff; }
  .queue-table td:first-child .mini { background: none; padding: 0; color: var(--muted-2); }

  .queue-table td:first-child a { display: block; color: var(--ink); }
  .queue-table td:first-child .mini { display: block; margin-top: 2px; }
  .queue-nets { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .queue-net { display: inline-flex; align-items: center; gap: 4px; }
  .queue-detail { margin-top: 6px; }
  .queue-detail summary { cursor: pointer; font-size: 10.5px; color: var(--muted); }
  .queue-detail .queue-delivery { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; padding: 4px 0; }
  .queue-detail form { margin: 0; }

  .plan-rail { grid-column: 2; min-width: 0; display: grid; gap: 14px; }
  .plan-rail .drafts { margin-top: 0; }
  .side-panel { position: sticky; top: 84px; }
  .posts-fold > summary { cursor: pointer; list-style: none; display: flex; gap: 8px; align-items: center; }
  .posts-fold > summary::-webkit-details-marker { display: none; }
  .posts-fold > summary .mini { background: var(--primary-soft); color: var(--primary); }
  .thumb { width: 100%; max-height: 300px; object-fit: cover; border-radius: var(--r-md); background: var(--surface-3); display: block; margin-bottom: 12px; box-shadow: var(--sh-2); }
  .reel-frame {
    width: min(100%, calc(64vh * 9 / 16)); aspect-ratio: 9 / 16;
    margin: 0 auto 12px; border-radius: var(--r-md); overflow: hidden;
    background: #111; box-shadow: var(--sh-2);
  }
  .reel-frame video { width: 100%; height: 100%; object-fit: contain; display: block; background: #000; }
  .mix, .tool-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .mix-more { margin-top: 8px; }
  .tool-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px; align-items: start; }
  .tool-grid .panel { margin: 0; background: var(--surface-2); box-shadow: none; }
  .tool-grid .panel.accent { background: #fff; box-shadow: inset 3px 0 0 var(--primary); }
  .tool-grid h2 { font-size: 14.5px; }
  .tool-grid textarea { min-height: 4.6rem; }
  .tool-grid textarea.caption-prompt { min-height: 8.5rem; }
  .planner > *, .tool-grid > * { min-width: 0; }

  /* ============ forms ============ */
  .field { display: block; margin: 14px 0; font-weight: 600; font-size: 12.5px; color: var(--body); }
  .qc-list .field { margin: 6px 0; }
  textarea, input[type="url"], input[type="text"], input[type="datetime-local"], input[type="file"], input[type="number"], input[type="search"], input[type="password"] {
    width: 100%; min-width: 0; margin-top: 6px;
    border: 1px solid var(--control-border); border-radius: var(--r-sm);
    padding: 10px 12px; font: 450 13.5px/1.5 var(--font);
    background: #fff; color: var(--ink);
    transition: border-color var(--ease), box-shadow var(--ease);
  }
  textarea { min-height: 118px; resize: vertical; }
  input:hover, textarea:hover, select:hover { border-color: var(--muted-2); }
  input:focus, textarea:focus, select:focus { outline: none; border-color: var(--primary); box-shadow: 0 0 0 3px var(--primary-ring); }
  input[type="file"] { padding: 12px; background: var(--surface-2); border-style: dashed; border-width: 1.5px; }
  .path-line { display: flex; gap: 8px; align-items: flex-end; }
  .path-line .field { flex: 1; min-width: 0; }
  .path-line > a.pill, .path-line > button.pill, .path-line > .file-browse { margin-bottom: 0; flex: none; }
  .file-browse { position: relative; overflow: hidden; cursor: pointer; }
  .file-browse input[type="file"] { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; padding: 0; border: 0; opacity: 0; cursor: pointer; }
  .browser { border: 1px solid var(--control-border); border-radius: 12px; padding: 12px 14px; margin: 4px 0 12px; background: #fff; }
  .browser a:not(.pill) { display: block; padding: 4px 0; overflow-wrap: anywhere; font-size: 12.5px; }
  .browser-path { margin: 2px 0 8px; font-weight: 600; overflow-wrap: anywhere; font-size: 12.5px; }
  .net-row, .segment { display: flex; flex-wrap: wrap; gap: 8px; }
  .net-toggle, .segment label {
    display: inline-flex; align-items: center; gap: 8px;
    border: 1px solid var(--line-strong); background: #fff;
    border-radius: var(--r-full); padding: 8px 13px;
    font-weight: 600; font-size: 12.5px; cursor: pointer;
    transition: border-color var(--ease), background-color var(--ease), color var(--ease), box-shadow var(--ease);
  }
  .net-toggle input, .segment input { position: absolute; opacity: 0; pointer-events: none; }
  .net-toggle.facebook:has(input:checked) { background: #EFF5FF; border-color: var(--fb); }
  .net-toggle.instagram:has(input:checked) { background: #FDF0F5; border-color: var(--ig); }
  .segment { background: var(--surface-3); border-radius: 11px; padding: 3px; gap: 2px; }
  .segment label { border: 0; border-radius: 8px; padding: 6px 12px; color: var(--muted); }
  .segment label:hover { color: var(--ink); }
  .segment label:has(input:checked) { background: #fff; color: var(--ink); box-shadow: var(--sh-1); }
  .net-toggle:has(input:disabled) { opacity: .45; }
  .check-row { display: flex; gap: 8px; align-items: flex-start; }
  .check-row input { margin-top: 8px; flex: none; }
  .thanks-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .thanks-row .field { margin: 0; }
  .thanks-row button { flex: none; }
  .field-help { margin: 4px 0 12px; padding: 0 13px; border: 1px solid var(--line); border-radius: var(--r-md); background: var(--surface-2); }
  .field-help > summary { cursor: pointer; font-weight: 600; font-size: 12px; padding: 9px 0; color: var(--muted); list-style: none; }
  .field-help > summary::-webkit-details-marker { display: none; }
  .field-help > summary::before { content: "▸ "; }
  .field-help[open] > summary::before { content: "▾ "; }
  .field-help p { margin: 0 0 10px; }

  /* ============ composer ============ */
  .composer { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(320px, 0.75fr); gap: 16px; align-items: start; }
  .composer > form.panel { margin-bottom: 0; }
  .preview-col { position: sticky; top: 84px; align-self: start; display: flex; flex-direction: column; gap: 10px; }
  .preview-tabs { display: inline-flex; gap: 3px; background: var(--surface-3); border-radius: 11px; padding: 3px; }
  .preview-tab { border: 0; background: transparent; color: var(--muted); border-radius: 8px; padding: 6px 11px; font-size: 11.5px; font-weight: 600; cursor: pointer; transition: all var(--ease); }
  .preview-tab:hover { color: var(--ink); }
  .preview-tab.on { background: #fff; color: var(--ink); box-shadow: var(--sh-1); }
  .preview-platforms { display: flex; flex-wrap: wrap; margin-bottom: 6px; }
  .preview-platform { border: 0; background: transparent; color: var(--muted); border-radius: 8px; padding: 5px 9px; font-size: 11px; font-weight: 600; cursor: pointer; }
  .preview-platform:hover { color: var(--ink); }
  .preview-platform.on { background: #fff; color: var(--ink); box-shadow: var(--sh-1); }
  .week-single { grid-template-columns: minmax(0, 1fr); }
  .day-full { min-height: 220px; }
  .day-card { border: 1px solid var(--line); border-radius: 10px; padding: 8px 10px; margin-top: 8px; background: #fff; }
  .day-card p { margin: 6px 0 0; }
  .campaign-badge { display: inline-flex; align-items: center; gap: 4px; margin-left: 6px; padding: 2px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 600; color: var(--ink); background: color-mix(in srgb, var(--campaign, #7C6CF0) 18%, white); border: 1px solid color-mix(in srgb, var(--campaign, #7C6CF0) 40%, white); }
  .campaign-list { list-style: none; padding: 0; margin: 8px 0; display: grid; gap: 6px; }
  .campaign-list li { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .phone {
    position: static; background: #fff;
    border: 1px solid var(--line); border-radius: 20px;
    box-shadow: var(--sh-2); overflow: hidden;
    max-width: 340px;
  }
  .phone-head { display: flex; align-items: center; gap: 9px; padding: 10px 12px; }
  .phone-head .avatar { width: 28px; height: 28px; font-size: 9.5px; }
  .phone-who { min-width: 0; flex: 1; line-height: 1.25; }
  .phone-who b { display: block; font-size: 11px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .phone-who span { display: block; font-size: 9.5px; color: var(--muted-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .phone-dots { color: var(--muted-2); font-size: 14px; letter-spacing: 1px; }
  .phone-media {
    height: auto; aspect-ratio: 4 / 5;
    background: linear-gradient(150deg, var(--surface-3), var(--surface-2));
    display: flex; align-items: center; justify-content: center;
    overflow: hidden; font-weight: 600; font-size: 12px; color: var(--muted);
  }
  .phone-media span { padding: 12px; text-align: center; }
  .phone-media img, .phone-media video { width: 100%; height: 100%; object-fit: cover; display: block; }
  .frame-square .phone-media { aspect-ratio: 1 / 1; }
  .frame-story .phone-media { aspect-ratio: 9 / 16; max-height: 420px; }
  .phone-meta { display: flex; justify-content: space-between; align-items: center; margin: 0; padding: 8px 12px 0; }
  .phone-meta + strong { display: block; padding: 2px 12px 0; font-size: 11px; line-height: 1.45; }
  .phone-meta + strong + p { padding: 4px 12px 12px; margin: 0; font-size: 9.5px; text-transform: uppercase; letter-spacing: .04em; }
  #caption-count { font-size: 11px; font-variant-numeric: tabular-nums; text-align: right; margin: 6px 0 0; }
  #caption-count.over { color: var(--err); font-weight: 700; }
  .hash-insert { height: 26px; padding: 0 9px; font-size: 11px; }
  .composer-actions {
    position: sticky; bottom: 0; z-index: 10;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    margin: 18px -20px -20px; padding: 12px 20px;
    background: rgba(255, 255, 255, .96); backdrop-filter: blur(10px);
    border-top: 1px solid var(--line);
    border-radius: 0 0 var(--r-lg) var(--r-lg);
  }
  .composer-actions .hint { font-size: 11.5px; }
  .composer-actions .head-actions { margin: 0; padding-top: 0; }
  .composer-actions .create { height: 36px; padding: 0 16px; }

  /* composer: section labels, network cards, upload, action bar */
  .sec-label {
    font-size: 10.5px; font-weight: 650; letter-spacing: .06em; text-transform: uppercase;
    color: var(--muted-2); margin: 20px 0 9px;
  }
  .sec-label:first-of-type { margin-top: 0; }
  .net-stack { display: grid; grid-template-columns: 1fr 1fr; gap: 9px; }
  .net-card {
    position: relative; display: flex; align-items: center; gap: 9px;
    border: 1px solid var(--line); border-radius: 11px; padding: 9px 10px;
    background: var(--surface-2); cursor: pointer;
    transition: border-color var(--ease), background-color var(--ease), box-shadow var(--ease);
  }
  .net-card:hover { border-color: var(--line-strong); background: #fff; }
  .net-card input { position: absolute; opacity: 0; pointer-events: none; }
  .net-card .badge { width: 28px; height: 28px; border-radius: 9px; }
  .net-card .badge svg { width: 13px; height: 13px; }
  .net-card:has(input:checked) { border-color: #CFC8FF; background: #FAF9FF; box-shadow: inset 0 0 0 1px #E4E0FF; }
  .net-copy { min-width: 0; flex: 1; }
  .net-copy b { display: block; font-size: 12px; font-weight: 600; line-height: 1.25; }
  .net-copy span { display: block; font-size: 10px; color: var(--muted-2); margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .net-check {
    width: 17px; height: 17px; border-radius: 50%; border: 1.5px solid var(--line-strong);
    color: transparent; display: grid; place-items: center; flex: none;
    transition: background-color var(--ease), border-color var(--ease), color var(--ease);
  }
  .net-check svg { width: 10px; height: 10px; }
  .net-card:has(input:checked) .net-check { background: var(--primary); border-color: var(--primary); color: #fff; }
  .net-card:has(input:disabled) { opacity: .5; cursor: not-allowed; }
  .field-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 6px; }
  .field-head label { font-size: 12px; font-weight: 600; color: var(--body); }
  .field-head span { font-size: 10.5px; color: var(--muted-2); font-variant-numeric: tabular-nums; }
  #caption-count { margin: 0; text-align: right; }
  .upload-row {
    display: flex; align-items: center; gap: 11px;
    border: 1.5px dashed var(--line-strong); border-radius: 12px;
    background: var(--surface-2); padding: 13px; margin-bottom: 10px;
    transition: border-color var(--ease), background-color var(--ease);
  }
  .upload-row:hover { border-color: var(--primary); background: #FBFAFF; }
  .upload-ico {
    width: 36px; height: 36px; border-radius: 10px; background: #fff; border: 1px solid var(--line);
    display: grid; place-items: center; color: var(--primary); flex: none; box-shadow: var(--sh-1);
  }
  .upload-copy { min-width: 0; flex: 1; }
  .upload-copy b { display: block; font-size: 12px; font-weight: 600; }
  .upload-copy span { display: block; font-size: 10.5px; color: var(--muted-2); margin-top: 1px; overflow-wrap: anywhere; }
  .upload-row .pill { flex: none; }
  .when-field { max-width: 260px; }
  .actions-bar {
    grid-column: 1 / -1; position: sticky; bottom: 0; z-index: 12;
    display: flex; align-items: center; gap: 12px;
    margin-top: 2px; padding: 11px 14px;
    background: rgba(255, 255, 255, .96); backdrop-filter: blur(12px);
    border: 1px solid var(--line); border-radius: 14px; box-shadow: var(--sh-2);
  }
  .actions-bar .hint { font-size: 11.5px; }
  .actions-right { margin-left: auto; display: flex; gap: 8px; align-items: center; }
  .actions-bar .create { height: 36px; padding: 0 16px; }
  .phone-actions { display: flex; align-items: center; gap: 12px; padding: 9px 12px 2px; color: var(--ink); }
  .phone-actions svg { width: 18px; height: 18px; }
  .phone-actions .save { margin-left: auto; }
  .phone-body { padding: 0 12px 12px; }
  .phone-likes { margin: 3px 0; font-size: 10.5px; font-weight: 600; }
  .phone-caption { margin: 0; font-size: 10.5px; line-height: 1.45; color: var(--body); }
  .phone-caption b { color: var(--ink); font-weight: 600; margin-right: 3px; }
  .phone-caption strong { font-weight: 450; display: inline; white-space: pre-line; }
  .phone-body .muted { font-size: 9px; text-transform: uppercase; letter-spacing: .04em; margin: 6px 0 0; }

  /* ============ connections ============ */
  .connect-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; align-items: start; }
  .connect-card {
    background: #fff; border: 1px solid var(--line); border-radius: var(--r-lg);
    box-shadow: var(--sh-1); padding: 15px 16px 14px;
  }
  .conn-head { display: flex; align-items: center; gap: 9px; margin: 0 0 12px; }
  .connect-card h2 { display: flex; align-items: center; gap: 9px; margin: 0; font-size: 15px; }
  .connect-card .badge { width: 24px; height: 24px; }
  .connect-card .badge svg { width: 13px; height: 13px; }
  .conn-state {
    margin-left: auto; display: inline-flex; align-items: center; gap: 5px;
    padding: 3px 8px; border-radius: var(--r-full);
    background: var(--surface-3); color: var(--muted-2);
    font-size: 9.5px; font-weight: 650; white-space: nowrap;
  }
  .conn-state::before { content: ""; width: 5px; height: 5px; border-radius: 50%; background: currentColor; }
  .conn-state.on { background: var(--ok-bg); color: var(--ok); }
  .conn-state.warn { background: var(--warn-bg); color: var(--warn); }
  .expiry-chip {
    display: inline-flex; align-items: center; width: fit-content; margin-top: 4px;
    padding: 2px 7px; border-radius: 6px;
    background: var(--ok-bg); color: var(--ok);
    font-size: 9px; font-weight: 600; letter-spacing: .01em;
  }
  .expiry-chip.warn { background: var(--warn-bg); color: var(--warn); }
  .login-actions .pill.on { background: var(--primary-soft); color: var(--primary); border-color: transparent; }
  .connect-card > h3 { margin: 14px 0 8px; font-size: 11px; font-weight: 650; letter-spacing: .05em; text-transform: uppercase; color: var(--muted-2); }
  a.connect-btn, button.connect-btn {
    display: flex; align-items: center; justify-content: center; gap: 7px;
    width: 100%; min-height: 42px; margin-top: 10px;
    border: 0; border-radius: var(--r-sm);
    background: var(--primary); color: #fff;
    font-weight: 600; font-size: 13px; text-decoration: none;
    box-shadow: 0 1px 2px rgba(91, 76, 245, .3);
    transition: background-color var(--ease), transform var(--ease), box-shadow var(--ease);
  }
  a.connect-btn:hover, button.connect-btn:hover { background: var(--primary-hover); transform: translateY(-1px); box-shadow: 0 5px 14px rgba(91, 76, 245, .28); }
  a.connect-btn.facebook, button.connect-btn.facebook,
  button.connect-btn.instagram, a.connect-btn.youtube, button.connect-btn.youtube,
  a.connect-btn.linkedin, button.connect-btn.linkedin, a.connect-btn.x, button.connect-btn.x { background: var(--primary); }
  a.connect-btn.facebook:hover, button.connect-btn.instagram:hover, a.connect-btn.youtube:hover, a.connect-btn.linkedin:hover, a.connect-btn.x:hover { background: var(--primary-hover); }
  button.connect-btn:disabled { opacity: .5; cursor: default; transform: none; }
  .account-chip {
    display: flex; align-items: center; gap: 10px;
    border: 1px solid var(--line); border-radius: 12px;
    padding: 9px 10px; margin: 0 0 8px; background: #fff;
    transition: background-color var(--ease), border-color var(--ease);
  }
  .account-chip:hover { background: var(--surface-2); border-color: var(--line-strong); }
  .account-chip.is-off { opacity: .6; }
  .account-chip .avatar { width: 34px; height: 34px; font-size: 11px; }
  .chip-main { min-width: 0; flex: 1; }
  .chip-main strong { display: block; font-size: 12.5px; font-weight: 600; overflow-wrap: anywhere; }
  .chip-main .hint { display: block; overflow-wrap: anywhere; font-size: 11px; }
  .chip-main .hint + strong { margin-top: 1px; }
  .chip-main strong + .hint { margin-top: 1px; }
  .login-actions { display: flex; gap: 5px; align-items: center; flex: none; }
  .login-actions form { margin: 0; }
  .login-actions button, .login-actions .pill { height: 26px; padding: 0 10px; font-size: 11px; }
  .choose-list { display: grid; gap: 8px; margin: 12px 0 14px; }
  label.choose-chip { position: relative; cursor: pointer; }
  label.choose-chip input { position: absolute; opacity: 0; width: 1px; height: 1px; }
  label.choose-chip .choose-state::before {
    content: "Off"; display: inline-block; margin-top: 6px;
    border-radius: var(--r-full); padding: 3px 11px;
    border: 1px solid var(--line-strong); background: #fff;
    font-weight: 600; font-size: 11px;
  }
  label.choose-chip:has(input:checked) .choose-state::before { content: "On"; background: var(--primary); color: #fff; border-color: var(--primary); }
  label.choose-chip:not(:has(input:checked)) { opacity: .62; }

  /* ============ misc ============ */
  .tabs { display: flex; gap: 18px; border-bottom: 1px solid var(--line); margin-bottom: 14px; }
  .tabs span { padding-bottom: 8px; color: var(--muted); font-weight: 600; font-size: 12.5px; }
  .tabs .on { color: var(--ink); border-bottom: 2px solid var(--primary); margin-bottom: -1px; }
  .frame-pick { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0 12px; }
  .frame-pick form { margin: 0; }
  .frame-pick button { padding: 3px; background: #fff; border: 1px solid var(--line-strong); border-radius: 10px; box-shadow: none; height: auto; }
  .frame-pick button:hover { transform: none; border-color: var(--primary); }
  .frame-pick img { width: 64px; height: 85px; object-fit: cover; border-radius: 7px; display: block; }
  .mini-menu { position: relative; }
  .mini-menu-body {
    position: absolute; right: 0; top: calc(100% + 6px); z-index: 20;
    background: #fff; border: 1px solid var(--line); border-radius: 12px;
    box-shadow: var(--sh-3); padding: 8px; min-width: 180px;
  }
  .mix .mini { background: var(--surface-3); }
  .qc-list { display: grid; gap: 8px; }

  /* ============ bottom nav (mobile) ============ */
  .bottomnav { display: none; }

  /* ============ hover + motion ============ */
  a, button, .pill, .create, .connect-btn, input, textarea, select, summary, .account-chip, .kpi, .week-card, .post-card, .plan-card, .idea-card {
    transition-property: background-color, border-color, color, box-shadow, transform, opacity;
    transition-duration: 160ms; transition-timing-function: cubic-bezier(.2, 0, 0, 1);
  }
  .post-card:hover, .plan-card:hover, .idea-card:hover, .week-card:hover { border-color: var(--line-strong); box-shadow: var(--sh-1); transform: translateY(-1px); }
  .week-card.failed:hover { border-color: #E8B4B4; }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { transition-duration: .01ms !important; animation-duration: .01ms !important; scroll-behavior: auto !important; }
  }

  /* ============ responsive ============ */
  @media (max-width: 1180px) {
    main { width: min(1180px, calc(100% - 2.5rem)); }
    .kpi strong { font-size: 23px; }
  }
  @media (max-width: 1000px) {
    .app { grid-template-columns: minmax(0, 1fr); }
    .rail { display: none; }
    .topbar { position: static; height: auto; flex-wrap: wrap; padding: 10px 14px; gap: 10px; }
    .topbar .brand { order: 1; }
    .topbar-right {
      order: 2; flex: 1 1 100%; margin-left: 0;
      justify-content: flex-end; flex-wrap: wrap; gap: 6px;
    }
    .account-switch select { max-width: 12rem; }
    main { width: min(100%, calc(100% - 1.6rem)); padding-top: 18px; padding-bottom: 92px; }
    .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .analytics-duo { grid-template-columns: 1fr; }
    .composer { grid-template-columns: 1fr; }
    .preview-col { position: static; max-width: 400px; margin: 0 auto; width: 100%; }
    .phone { margin: 0 auto; }
    .planner, .tool-grid, .plan-board { grid-template-columns: minmax(0, 1fr); }
    .plan-calendar, .plan-posts, .plan-rail { grid-column: 1; }
    .side-panel { position: static; }
    .connect-grid { grid-template-columns: 1fr; }
    .post-card > .stats { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .week { width: max-content; min-width: 100%; grid-template-columns: repeat(7, 148px); }
    .month { width: max-content; min-width: 100%; }
    .week.heat { width: 100%; min-width: 0; grid-template-columns: repeat(7, minmax(0, 1fr)); }
    .thanks-row { flex-direction: column; align-items: stretch; }
    .bottomnav {
      display: flex; position: fixed; left: 0; right: 0; bottom: 0; z-index: 50;
      background: rgba(255, 255, 255, .96); backdrop-filter: blur(14px);
      border-top: 1px solid var(--line);
      padding: 6px 4px calc(6px + env(safe-area-inset-bottom));
      justify-content: flex-start; gap: 0;
      overflow-x: auto; scrollbar-width: none;
    }
    .bottomnav::-webkit-scrollbar { display: none; }
    .bottomnav a {
      display: flex; flex-direction: column; align-items: center; gap: 3px;
      font-size: 9.5px; font-weight: 550; color: var(--muted-2);
      padding: 5px 6px; border-radius: 10px; text-decoration: none;
      flex: 0 0 auto; font-size: 9px;
    }
    .bottomnav a svg { width: 20px; height: 20px; }
    .bottomnav a.on { color: var(--primary); }
  }
  @media (max-width: 860px) {
    .page-head { display: flex; flex-direction: column; align-items: flex-start; gap: 10px; }
    .head-actions { padding-top: 0; }
    h1 { font-size: 24px; }
    .panel { padding: 15px 15px 16px; }
    .plan-card { flex-direction: column; align-items: flex-start; }
    .account-chip { align-items: center; }
    .composer-actions { margin: 14px -15px -16px; padding: 10px 15px; }
    .composer-actions .hint { display: none; }
  }
  @media (max-width: 760px) {
    .auth-account, .auth-out button { font-size: 10.5px; padding: 3px 5px; }
    .net-stack { grid-template-columns: 1fr; }
    .actions-bar { position: static; }
    .actions-bar, .actions-right { flex-wrap: wrap; }
    .actions-right { margin-left: 0; width: 100%; justify-content: flex-end; }
    .topbar .create span { display: none; }
    .topbar .create { width: 36px; padding: 0; border-radius: 10px; }
    .ws-avatar { display: none; }
    .account-switch select { max-width: 10.5rem; }
    .kpis { gap: 8px; }
    .kpi { min-height: 84px; padding: 11px 12px; }
    .network-strip { max-width: 100%; overflow-x: auto; flex-wrap: nowrap; scrollbar-width: none; }
    .network-strip::-webkit-scrollbar { display: none; }
    .network-strip a { flex: none; white-space: nowrap; }
    .filter-row { flex-wrap: nowrap; overflow: hidden; }
    .trend-head { flex-wrap: wrap; }
    .trend-tabs { width: 100%; }
    .trend-tabs label { flex: 1; text-align: center; padding: 6px 4px; }
    .chart-x { font-size: 9px; }
  }

  /* ============ tables ============ */
  .table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  .table th {
    text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line-strong);
    color: var(--muted-2); font-size: 10.5px; font-weight: 700;
    letter-spacing: .06em; text-transform: uppercase; white-space: nowrap;
  }
  .table td {
    padding: 9px 10px; border-bottom: 1px solid var(--line);
    vertical-align: top; color: var(--body);
  }
  .table tbody tr:last-child td { border-bottom: 0; }
  .table tbody tr:hover td { background: var(--surface-2); }
  .table code { font-size: 11px; color: var(--muted); }

  /* ============ queue and library filters ============ */
  .queue-filters {
    display: flex; flex-wrap: wrap; gap: 4px; margin: 10px 0 4px; padding: 4px;
    border-radius: 11px; background: var(--surface-3); border: 1px solid var(--line);
  }
  .queue-filters a {
    padding: 6px 10px; border-radius: 8px; color: var(--muted);
    font-size: 11.5px; font-weight: 600; text-decoration: none;
  }
  .queue-filters a:hover { color: var(--ink); background: var(--surface-2); }
  .queue-filters a.on { color: var(--ink); background: #fff; box-shadow: var(--sh-1); }

  /* ============ queue cards ============ */
  .queue-card { border-left: 3px solid var(--line-strong); }
  .queue-top { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .queue-top .hint { margin: 0; }
  .queue-delivery { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 7px; }
  .queue-delivery .mini { flex: 0 1 auto; }
  .queue-actions { display: flex; gap: 8px; margin-top: 10px; }
  .queue-actions form, .queue-delivery form { margin: 0; }

  /* ============ media library ============ */
  .media-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr));
    gap: 12px; margin-top: 12px;
  }
  .media-card { display: flex; flex-direction: column; gap: 6px; padding: 10px; }
  .media-card > img, .media-card .media-missing {
    width: 100%; height: 118px; object-fit: cover; border-radius: 8px; display: block;
  }
  .media-card .media-missing {
    display: grid; place-items: center; background: var(--surface-3);
    color: var(--muted-2); font-size: 11px;
  }
  .media-card p { margin: 0; }
  .media-card form { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin: 0; }
  .media-card input[type="text"] { flex: 1 1 100px; min-width: 0; }
  .media-card button { padding: 6px 9px; font-size: 11px; }

  /* ============ account menu ============ */
  .auth-account, .auth-out button {
    font-size: 11px; color: var(--muted); padding: 4px 6px;
    border-radius: 6px; text-decoration: none;
  }
  .auth-account:hover, .auth-out button:hover { color: var(--ink); background: var(--surface-3); }
  .auth-out { margin: 0; }
  .auth-out button { border: 0; background: transparent; cursor: pointer; }

  /* ============ waiting comments ============ */
  .hold { padding: 10px 0; border-bottom: 1px solid var(--line); }
  .hold:last-child { border-bottom: 0; padding-bottom: 0; }
  .hold p { margin: 0 0 6px; }
  .hold form { margin: 6px 0; }

  /* ============ draft card title and metadata ============ */
  .idea-card > strong { display: block; margin-top: 3px; }
  .idea-card .muted, .idea-card .hint { display: inline-block; margin: 3px 8px 0 0; }

  .expiry-chip.err { background: var(--err-bg); color: var(--err); }

  @media (max-width: 760px) {
    .table { display: block; overflow-x: auto; }
    .media-grid { grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); }
  }

  /* ============ SocReel design system: dark layer + reusable components ============ */
  html[data-theme="dark"] {
    color-scheme: dark;
    --ink: #F5F2FF;
    --ink-2: #DDD7F0;
    --body: #CFC8E2;
    --muted: #A79FBE;
    --muted-2: #8F86A8;
    --line: #2E2740;
    --line-strong: #463B5E;
    --control-border: #5A4E73;
    --bg: #0C0912;
    --card: #16111F;
    --surface-2: #1C1628;
    --surface-3: #241D33;
    --primary: #9B8CFF;
    --primary-hover: #B3A7FF;
    --primary-soft: #2A2350;
    --primary-ring: rgba(155, 140, 255, .36);
    --spark: #DFFF4F;
    --ok-bg: #0D2E25; --warn-bg: #33240B; --err-bg: #351318;
    --info-bg: #12233F; --draft-bg: #281A42;
    --good-2: #2A3B16; --pink: #3A1F31;
    --sh-1: 0 1px 2px rgba(0,0,0,.35); --sh-2: 0 8px 24px rgba(0,0,0,.3); --sh-3: 0 24px 60px rgba(0,0,0,.45);
  }
  html[data-theme="dark"] body {
    background: var(--bg);
    background-image: radial-gradient(900px 320px at 65% -180px, rgba(155, 140, 255, .12), transparent 70%);
    color: var(--body);
  }
  html[data-theme="dark"] .topbar,
  html[data-theme="dark"] .rail,
  html[data-theme="dark"] .bottomnav {
    background: rgba(15, 11, 22, .94);
    border-color: var(--line);
    color: var(--body);
  }
  html[data-theme="dark"] .panel,
  html[data-theme="dark"] .kpi,
  html[data-theme="dark"] .week-card,
  html[data-theme="dark"] .day,
  html[data-theme="dark"] .day-card,
  html[data-theme="dark"] .phone,
  html[data-theme="dark"] .draft-card,
  html[data-theme="dark"] .post-card,
  html[data-theme="dark"] .plan-card,
  html[data-theme="dark"] .idea-card,
  html[data-theme="dark"] .account-chip,
  html[data-theme="dark"] .net-card,
  html[data-theme="dark"] .queue-card,
  html[data-theme="dark"] .media-card,
  html[data-theme="dark"] .trend-card,
  html[data-theme="dark"] .side-panel,
  html[data-theme="dark"] .week-table,
  html[data-theme="dark"] .tool-fold,
  html[data-theme="dark"] .drafts {
    background: var(--card);
    border-color: var(--line);
    color: var(--body);
  }
  html[data-theme="dark"] .field input,
  html[data-theme="dark"] .field textarea,
  html[data-theme="dark"] .field select,
  html[data-theme="dark"] .account-switch select,
  html[data-theme="dark"] .ws-pick select {
    background: #100C18;
    color: var(--ink);
    border-color: var(--control-border);
  }
  html[data-theme="dark"] .preview-tabs,
  html[data-theme="dark"] .segment,
  html[data-theme="dark"] .trend-tabs,
  html[data-theme="dark"] .queue-filters {
    background: var(--surface-3);
    border-color: var(--line);
  }
  html[data-theme="dark"] .preview-tab.on,
  html[data-theme="dark"] .preview-platform.on,
  html[data-theme="dark"] .trend-tabs input:checked + label,
  html[data-theme="dark"] .segment input:checked + span {
    background: #2A2350;
    color: var(--ink);
  }
  html[data-theme="dark"] .status { border-color: var(--line-strong); }
  html[data-theme="dark"] .hint,
  html[data-theme="dark"] .muted,
  html[data-theme="dark"] .sub,
  html[data-theme="dark"] .rail-note { color: var(--muted); }
  html[data-theme="dark"] a { color: #C9C0FF; }
  html[data-theme="dark"] .warn { background: var(--warn-bg); border-color: #6B4A16; color: #F4C56A; }
  html[data-theme="dark"] .error { background: var(--err-bg); border-color: #6B2830; color: #F3A1A8; }
  html[data-theme="dark"] .campaign-badge { color: var(--ink); }
  .theme-toggle { display: inline-flex; }
  .theme-toggle .pill { padding: 6px 9px; font-size: 11px; }
  .ui-card { background: var(--card); border: 1px solid var(--line); border-radius: var(--r-lg); padding: 20px; box-shadow: var(--sh-1); }
  .ui-card-title { margin: 0 0 4px; font-size: 18px; font-weight: 650; color: var(--ink); }
  .ui-button { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 36px; padding: 7px 13px; border-radius: var(--r-sm); border: 1px solid var(--line-strong); background: var(--card); color: var(--ink); font: 600 12.5px var(--font); cursor: pointer; }
  .ui-button:hover { border-color: var(--primary); color: var(--primary); }
  .ui-button-primary { background: var(--primary); border-color: var(--primary); color: #fff; }
  .ui-badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: var(--r-full); border: 1px solid var(--line-strong); font-size: 10.5px; font-weight: 650; }
  .ui-empty { border: 1px dashed var(--line-strong); border-radius: var(--r-md); padding: 18px; color: var(--muted); text-align: center; }
  .ui-loading { display: inline-flex; align-items: center; gap: 8px; color: var(--muted); }
  .ui-loading::before { content: ""; width: 14px; height: 14px; border: 2px solid var(--line-strong); border-top-color: var(--primary); border-radius: 50%; animation: ui-spin .8s linear infinite; }
  @keyframes ui-spin { to { transform: rotate(360deg); } }
  .ui-modal { position: fixed; inset: 0; display: grid; place-items: center; padding: 20px; background: rgba(10, 8, 16, .55); z-index: 80; }
  .ui-modal-card { width: min(520px, 100%); background: var(--card); border: 1px solid var(--line); border-radius: var(--r-lg); box-shadow: var(--sh-3); padding: 22px; }
  /* ============ SocReel SaaS shell ============ */
  body {
    background: #F7F6FB;
    background-image: radial-gradient(900px 320px at 65% -180px, rgba(91,76,245,.06), transparent 70%);
  }
  .topbar {
    height: 60px; gap: 18px; padding: 0 20px;
    background: rgba(255,255,255,.92); border-bottom: 1px solid var(--line);
    backdrop-filter: blur(12px);
  }
  .brand { gap: 10px; font-size: 15px; font-weight: 700; }
  .brand-mark {
    width: 28px; height: 28px; border-radius: 9px; flex: none;
    background: linear-gradient(135deg,#5B4CF5 0%,#8B7CFF 55%,#C7F751 100%);
    color: #fff; display: grid; place-items: center;
    font-size: 13px; font-weight: 700; letter-spacing: -.02em;
    box-shadow: 0 1px 2px rgba(22,19,31,.18);
  }
  .global-search {
    flex: 1; max-width: 430px; display: flex; align-items: center; gap: 8px;
    background: var(--surface-2); border: 1px solid var(--line);
    border-radius: 10px; padding: 7px 10px; color: var(--muted);
  }
  .global-search svg { width: 16px; height: 16px; flex: none; }
  .global-search input {
    width: 100%; border: 0; outline: none; background: transparent;
    color: var(--ink); font: 450 13px var(--font); margin: 0; padding: 0;
  }
  .global-search:focus-within { border-color: var(--primary); box-shadow: 0 0 0 3px var(--primary-ring); }
  .topbar-right { margin-left: auto; display: flex; align-items: center; gap: 8px; }
  .icon-btn {
    width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center;
    border: 1px solid var(--line); background: var(--surface); color: var(--muted);
    cursor: pointer; padding: 0;
  }
  .icon-btn svg { width: 17px; height: 17px; }
  .icon-btn:hover { color: var(--ink); background: var(--surface-2); border-color: var(--line-strong); }
  .theme-toggle { display: inline-flex; margin: 0; }
  .avatar {
    width: 32px; height: 32px; border-radius: 50%;
    background: linear-gradient(135deg,#8B7CFF,#5B4CF5);
    color: #fff; display: grid; place-items: center;
    font-size: 11px; font-weight: 700; flex: none;
  }
  .avatar-menu { position: relative; }
  .avatar-summary { list-style: none; cursor: pointer; display: block; }
  .avatar-summary::-webkit-details-marker { display: none; }
  .avatar-pop {
    position: absolute; right: 0; top: calc(100% + 10px); z-index: 70;
    width: 210px; background: var(--card); border: 1px solid var(--line);
    border-radius: 14px; box-shadow: var(--sh-3); padding: 6px;
  }
  .avatar-pop a, .avatar-pop button {
    display: flex; width: 100%; align-items: center; gap: 8px;
    padding: 8px 10px; border-radius: 8px; border: 0; background: transparent;
    color: var(--body); font: 550 12.5px var(--font); text-decoration: none;
    cursor: pointer; text-align: left;
  }
  .avatar-pop a:hover, .avatar-pop button:hover { background: var(--surface-2); color: var(--ink); }
  .avatar-pop form { margin: 4px 0 0; border-top: 1px solid var(--line); padding-top: 4px; }
  .avatar-pop button { color: var(--err); }
  .ws-switch { display: flex; align-items: center; gap: 7px; }
  .ws-avatar { width: 30px; height: 30px; border-radius: 9px; font-size: 10px; }
  .account-switch select {
    max-width: 13.5rem; height: 34px; border-radius: 10px;
    font: 600 12px var(--font); background-color: var(--surface);
    border-color: var(--line);
  }
  .app { grid-template-columns: 236px minmax(0,1fr); }
  .rail {
    background: var(--surface); border-right: 1px solid var(--line);
    padding: 14px 12px 18px; min-height: calc(100vh - 60px);
  }
  .sidenav { gap: 2px; }
  .rail-label {
    font-size: 10px; letter-spacing: .09em; color: var(--muted-2);
    margin: 12px 10px 7px; font-weight: 700;
  }
  .sidenav a {
    padding: 8px 10px; border-radius: 9px; color: var(--body);
    font-size: 13.5px; font-weight: 550; gap: 10px;
  }
  .sidenav a svg { width: 17px; height: 17px; opacity: .85; }
  .sidenav a:hover { background: var(--surface-2); color: var(--ink); }
  .sidenav a.on { background: var(--primary-soft); color: var(--primary); font-weight: 650; }
  .rail-plan {
    display: flex; flex-direction: column; gap: 2px; margin: 14px 6px 10px;
    padding: 10px 12px; border-radius: 12px; background: var(--surface-2);
    border: 1px solid var(--line); color: var(--body); text-decoration: none;
  }
  .rail-plan b { font-size: 11.5px; color: var(--ink); }
  .rail-plan span { font-size: 10.5px; color: var(--muted); }
  .rail-plan:hover { border-color: var(--primary); text-decoration: none; }
  .rail-note { font-size: 10.5px; color: var(--muted-2); line-height: 1.45; }
  .main { padding: 18px 24px 40px; }
  .page-head { margin-bottom: 16px; }
  .page-head h1 { font-size: 26px; letter-spacing: -.025em; }
  .page-head .sub { font-size: 13px; color: var(--muted); }
  .panel {
    border-radius: 14px; border-color: var(--line);
    box-shadow: 0 1px 2px rgba(22,19,31,.05), 0 1px 3px rgba(22,19,31,.03);
  }
  .panel h2 { font-size: 17px; letter-spacing: -.015em; margin-bottom: 12px; }
  .hint { color: var(--muted); }
  .btn, .pill, .create, .connect-btn, button, input, textarea, select, summary {
    font-family: var(--font);
  }
  .btn { border-radius: 10px; }
  .pill { border-radius: 999px; }
  .segmented { background: var(--surface-2); border: 1px solid var(--line); border-radius: 11px; }
  .segmented a { border-radius: 8px; }
  .callout {
    border-left: 3px solid var(--primary); background: var(--primary-soft);
    border-radius: 10px; padding: 10px 12px; font-size: 12.5px; color: var(--body);
  }
  .callout.warn { border-color: var(--warn); background: var(--warn-bg); }
  .empty {
    border: 1.5px dashed var(--line-strong); border-radius: 14px;
    padding: 22px; text-align: center; color: var(--muted); background: var(--surface-2);
  }
  .empty b { display: block; color: var(--ink); margin-bottom: 4px; }
  .kpi .label { font-size: 10.5px; letter-spacing: .06em; }
  .kpi .value { font-size: 24px; letter-spacing: -.03em; }
  .table th { padding: 9px 10px; }
  .table td { padding: 10px; }
  .table tbody tr:hover td { background: var(--surface-2); }

  .two-col { display: grid; grid-template-columns: minmax(0,1.5fr) minmax(0,.8fr); gap: 16px; align-items: start; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 8px;
    border-radius: 999px; font-size: 11px; font-weight: 650; text-decoration: none;
  }
  .chip-err { background: var(--err-bg); color: var(--err); }
  .chip-warn { background: var(--warn-bg); color: var(--warn); }
  .chip-ok { background: var(--ok-bg); color: var(--ok); }
  .chip-info { background: var(--info-bg); color: var(--info); }
  .chip-accent { background: #F2FFD6; color: #3F6212; }
  .dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex: none; }
  @media (max-width: 1000px) { .two-col { grid-template-columns: 1fr; } }

  .composer-main { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
  .composer-main > form.panel { margin-bottom: 0; }

  .brand-grid { grid-template-columns: minmax(0,1.5fr) minmax(300px,.75fr); }
  .brand-fields { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 0 14px; }
  .brand-fields .field { margin: 10px 0; }
  .brand-preview { position: sticky; top: 78px; }
  .preview-card {
    background: var(--surface-2); border: 1px solid var(--line);
    border-radius: 12px; padding: 14px; margin-top: 10px;
  }
  .preview-card p { margin: 5px 0 12px; font-size: 12.5px; }
  .source-card {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; margin-bottom: 8px;
    background: var(--surface);
  }
  .source-card b { display: block; font-size: 12.5px; color: var(--ink); }
  .source-card .hint { display: block; font-size: 10.5px; }
  .source-card .row { flex: none; }
  @media (max-width: 1000px) {
    .brand-grid { grid-template-columns: 1fr; }
    .brand-preview { position: static; }
  }
  @media (max-width: 760px) {
    .brand-fields { grid-template-columns: 1fr; }
  }

  .plan-rail {
    position: sticky; top: 78px; align-self: start;
    max-height: calc(100vh - 98px); overflow-y: auto; padding-right: 4px;
  }
  @media (max-width: 1000px) {
    .plan-rail { position: static; max-height: none; overflow: visible; padding-right: 0; }
  }

  .plan-rail .tool-fold { width: calc(50% - 5px); display: inline-block; vertical-align: top; margin: 4px 0; }
  .plan-rail .tool-fold[open] { width: 100%; }
  @media (max-width: 1000px) {
    .plan-rail .tool-fold { width: 100%; }
  }

  .plan-usage-grid { display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: 14px; }
  .plan-usage { display: flex; flex-direction: column; gap: 5px; }
  .plan-usage span { font-size: 10.5px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; color: var(--muted-2); }
  .plan-usage b { font-size: 18px; color: var(--ink); font-variant-numeric: tabular-nums; }
  .usage { height: 6px; border-radius: 999px; background: var(--surface-2); overflow: hidden; }
  .usage span { display: block; height: 100%; background: var(--primary); }
  .plan-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px,1fr)); gap: 14px; margin-top: 14px; }
  .plan-card {
    background: var(--card); border: 1px solid var(--line); border-radius: 14px;
    padding: 18px; box-shadow: var(--sh-1); display: flex; flex-direction: column; gap: 9px;
  }
  .plan-card.recommended { border-color: var(--primary); box-shadow: 0 8px 24px rgba(91,76,245,.14); }
  .plan-top { display: flex; align-items: center; gap: 8px; }
  .plan-top b { font-size: 15px; color: var(--ink); }
  .plan-card .price { font-size: 22px; font-weight: 700; color: var(--ink); letter-spacing: -.03em; }
  .plan-card ul { margin: 0; padding-left: 18px; color: var(--body); font-size: 12.5px; }
  .plan-card form { margin-top: auto; }
  .plan-card .btn { width: 100%; }
  .plan-current { margin-top: auto; font-size: 12px; font-weight: 650; color: var(--ok); }

  .studio-draft-pick { display: flex; align-items: center; gap: 6px; }
  .studio-draft-pick select { height: 34px; margin: 0; max-width: 15rem; }

  .studio-tabs { display: flex; flex-wrap: wrap; gap: 6px; margin: 12px 0 14px; }
  .studio-tabs .pill { cursor: pointer; border-radius: 999px; }
  .studio-tabs .pill.on { background: var(--primary); color: #fff; border-color: var(--primary); }
  .studio-tab[hidden] { display: none; }
  .kpis { display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: 12px; margin: 12px 0 14px; }

  .attention-strip { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 12px 14px; }
  .attention-strip .section-label { margin-right: 4px; }
  .attention-strip .chip { text-decoration: none; }
  .attention-strip .chip:hover { text-decoration: none; filter: brightness(.97); }
  .overview-grid { grid-template-columns: repeat(5, minmax(0,1fr)); gap: 12px; }
  .overview-stat {
    background: var(--card); border-radius: 14px; padding: 14px 16px;
    box-shadow: var(--sh-1); border: 1px solid var(--line);
  }
  .overview-stat b { font-size: 24px; letter-spacing: -.03em; }
  .overview-stat:hover { border-color: var(--primary); text-decoration: none; }
  .section-label { font-size: 10.5px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; color: var(--muted-2); }
  .filter-row { margin: 8px 0 4px; }
  .status-line { color: var(--muted); font-size: 12px; }
  .message-layout { display: grid; grid-template-columns: minmax(180px, 260px) minmax(0, 1fr); gap: 16px; align-items: start; }
  .message-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
  .message-list a { display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border: 1px solid var(--line); border-radius: 12px; text-decoration: none; color: inherit; }
  .message-list a.on { border-color: var(--primary); background: var(--primary-soft); }
  .message-list time, .bubble time { color: var(--muted); font-size: 11px; }
  .message-thread { display: flex; flex-direction: column; gap: 8px; min-height: 220px; }
  .bubble { max-width: min(80%, 460px); padding: 8px 12px; border-radius: 14px; background: var(--surface-3); }
  .bubble.us { margin-left: auto; background: var(--primary-soft); }
  .bubble time { display: block; margin-top: 4px; }
  .message-thread textarea { min-height: 88px; }
  @media (max-width: 800px) {
    .message-layout { grid-template-columns: 1fr; }
  }

  @media (max-width: 1000px) {
    .topbar { height: auto; flex-wrap: wrap; padding: 10px 14px; gap: 10px; }
    .global-search { order: 3; flex: 1 1 100%; max-width: none; }
    .topbar-right { order: 2; }
    .rail { display: none; }
    .app { grid-template-columns: minmax(0,1fr); }
    .main { padding: 18px 14px 92px; }
  }

  .mobile-workspace { display: none; }
  @media (max-width: 1000px) {
    .mobile-workspace { display: flex; align-items: center; }
    .kpis { grid-template-columns: repeat(2, minmax(0,1fr)); }
    .overview-grid { grid-template-columns: repeat(2, minmax(0,1fr)); }
    .plan-usage-grid { grid-template-columns: repeat(2, minmax(0,1fr)); }
  }

"""




PLATFORM_GLYPHS = {
    "facebook": '<path d="M13.4 21v-8h2.7l.4-3h-3.1V8.2c0-.87.24-1.46 1.5-1.46H16.7V4.06A20 20 0 0 0 14.3 3.9c-2.4 0-4.05 1.47-4.05 4.16V10H7.5v3h2.75v8z"/>',
    "instagram": (
        '<rect x="3.7" y="3.7" width="16.6" height="16.6" rx="4.8" fill="none" '
        'stroke="currentColor" stroke-width="1.9"/>'
        '<circle cx="12" cy="12" r="3.7" fill="none" stroke="currentColor" stroke-width="1.9"/>'
        '<circle cx="17.1" cy="6.9" r="1.15"/>'
    ),
    "youtube": (
        '<rect x="2.6" y="5.4" width="18.8" height="13.2" rx="4.2" fill="none" '
        'stroke="currentColor" stroke-width="1.9"/>'
        '<path d="M10.4 9.3v5.4l4.9-2.7z"/>'
    ),
    "linkedin": (
        '<rect x="3.6" y="3.6" width="16.8" height="16.8" rx="3.4" fill="none" '
        'stroke="currentColor" stroke-width="1.8"/>'
        '<path d="M8 10.2v6.1M8 7.4v.1M12.2 16.3v-3.5c0-1.25.83-2.05 1.95-2.05 '
        '1.13 0 1.95.8 1.95 2.05v3.5" fill="none" stroke="currentColor" '
        'stroke-width="1.9" stroke-linecap="round"/>'
    ),
    "x": '<path d="M6.2 5.2l11.6 13.6M17.8 5.2L6.2 18.8" fill="none" '
         'stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/>',
    "threads": '<path d="M15.6 12c0-2.1-1.5-3.4-3.5-3.4-1.7 0-3 .8-3.4 2.1" '
               'fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>'
               '<path d="M12.2 8.6c2.7 0 4.4 1.7 4.4 4.4 0 2.9-1.9 4.6-4.6 4.6-2.6 0-4.4-1.7-4.4-4.4" '
               'fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>',
}

NAV_GLYPHS = {
    "analytics": '<path d="M4 19V11M10 19V4M16 19v-6M22 19H2" fill="none" '
                 'stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>',
    "planning": '<rect x="3" y="5" width="18" height="15" rx="2.5" fill="none" '
                'stroke="currentColor" stroke-width="1.8"/>'
                '<path d="M3 10h18M8 3v4M16 3v4" fill="none" stroke="currentColor" '
                'stroke-width="1.8" stroke-linecap="round"/>',
    "connections": '<circle cx="7" cy="17" r="3.2" fill="none" stroke="currentColor" stroke-width="1.8"/>'
                   '<circle cx="17" cy="7" r="3.2" fill="none" stroke="currentColor" stroke-width="1.8"/>'
                   '<path d="M9.4 14.6l5.2-5.2" fill="none" stroke="currentColor" '
                   'stroke-width="1.8" stroke-linecap="round"/>',
    "inbox": '<path d="M3 12h5l1.5 2.5h5L16 12h5" fill="none" stroke="currentColor" '
             'stroke-width="1.8" stroke-linejoin="round"/>'
             '<path d="M4.6 6.2h14.8a1.8 1.8 0 0 1 1.7 1.3L23 12v5.5a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V12l1.9-4.5A1.8 1.8 0 0 1 4.6 6.2z" '
             'fill="none" stroke="currentColor" stroke-width="1.7"/>',
    "settings": '<circle cx="12" cy="12" r="3.2" fill="none" stroke="currentColor" stroke-width="1.8"/>'
                '<path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1.03 1.56V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.11-1.56 1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.56-1.03H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.56-1.11 1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.7 1.7 0 0 0 1.87.34H9a1.7 1.7 0 0 0 1.03-1.56V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1.03 1.56 1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.7 1.7 0 0 0-.34 1.87V9a1.7 1.7 0 0 0 1.56 1.03H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" '
                'fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/>',
    "compose": '<path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" '
               'stroke-width="2.1" stroke-linecap="round"/>',
    "queue": '<path d="M4 7h16M4 12h16M4 17h10" fill="none" stroke="currentColor" '
             'stroke-width="1.9" stroke-linecap="round"/>',
    "approvals": '<path d="m5 13 4 4L19 7" fill="none" stroke="currentColor" '
                 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    "library": '<rect x="3" y="3" width="18" height="18" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.8"/>'
               '<circle cx="8.5" cy="8.5" r="1.8" fill="currentColor"/>'
               '<path d="m21 15-5-5L5 21" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>',
    "studio": '<rect x="3" y="5" width="18" height="14" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.8"/>'
              '<path d="m10 9 5 3-5 3z" fill="currentColor"/>',
    "plan": '<rect x="3" y="5" width="18" height="14" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.8"/>'
            '<path d="M3 10h18M7 15h4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
    "brand": '<circle cx="12" cy="12" r="8.5" fill="none" stroke="currentColor" stroke-width="1.8"/>'
             '<path d="M12 3.5a8.5 8.5 0 0 0 0 17" fill="none" stroke="currentColor" stroke-width="1.8"/>',
}


def platform_glyph(name):
    path = PLATFORM_GLYPHS.get(name)
    if not path:
        return ""
    return f'<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">{path}</svg>'


def platform_badge(name, label=""):
    spoken = label or name.title()
    return (
        f'<span class="badge {name}" title="{html.escape(spoken)}" aria-label="{html.escape(spoken)}">'
        f"{platform_glyph(name)}</span>"
    )


def nav_glyph(name):
    path = NAV_GLYPHS.get(name, "")
    return f'<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">{path}</svg>'


def theme_toggle_html():
    current = current_theme()
    target = "light" if current == "dark" else "dark"
    label = "Switch to Light theme" if current == "dark" else "Switch to Dark theme"
    path = current_path() if current_path().startswith("/") else "/"
    icon = (
        '<path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6 7 7M17 17l1.4 1.4M5.6 18.4 7 17M17 7l1.4-1.4" '
        'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="12" cy="12" r="3.5" fill="none" stroke="currentColor" stroke-width="1.8"/>'
    ) if current == "dark" else (
        '<path d="M20 15.2A8 8 0 0 1 8.8 4 8.2 8.2 0 1 0 20 15.2z" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>'
    )
    return (
        '<form class="theme-toggle" method="post" action="/settings/theme">'
        f'<input type="hidden" name="theme" value="{target}">'
        f'<input type="hidden" name="next" value="{html.escape(path, quote=True)}">'
        f'<button class="icon-btn" type="submit" aria-label="{label}" title="{label}">'
        f'<svg viewBox="0 0 24 24" aria-hidden="true">{icon}</svg></button>'
        "</form>"
    )


def page_shell(title, body, search_value=""):
    if title in {"Home", "Analytics", "Connect", "Connected"}:
        active = "analytics"
    elif title in {"Compose", "Create post"}:
        active = "compose"
    elif title in {"Schedule", "Planning"}:
        active = "planning"
    elif title == "Queue":
        active = "queue"
    elif title == "Library":
        active = "library"
    elif title == "Approvals":
        active = "approvals"
    elif title == "Reel Studio":
        active = "studio"
    elif title == "Connections":
        active = "connections"
    elif title == "Messages":
        active = "messages"
    elif title == "Plan":
        active = "plan"
    elif title == "Brand":
        active = "brand"
    else:
        active = ""

    def nav_class(name):
        return "on" if active == name else ""

    account_menu = account_switch_html(title)
    can_create = not auth.enabled() or auth.role_allows(current_role(), "content")
    create_side = (
        f'<a class="{nav_class("compose")}" href="/compose">{nav_glyph("compose")}<span>Create post</span></a>'
        if can_create else ""
    )
    create_bottom = (
        f'<a class="{nav_class("compose")}" href="/compose">{nav_glyph("compose")}<span>Create</span></a>'
        if can_create else ""
    )
    return f"""<!doctype html>
<html lang="en" data-theme="{current_theme()}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light">
<meta name="theme-color" content="#f7f6fb">
<title>{html.escape(title)} · SocReel</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop stop-color='%235B4CF5'/%3E%3Cstop offset='.55' stop-color='%238B7CFF'/%3E%3Cstop offset='1' stop-color='%23C7F751'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='32' height='32' rx='9' fill='url(%23g)'/%3E%3Cpath d='M13 10.5v11l9-5.5z' fill='white'/%3E%3C/svg%3E">
<link rel="apple-touch-icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop stop-color='%235B4CF5'/%3E%3Cstop offset='.55' stop-color='%238B7CFF'/%3E%3Cstop offset='1' stop-color='%23C7F751'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='32' height='32' rx='9' fill='url(%23g)'/%3E%3Cpath d='M13 10.5v11l9-5.5z' fill='white'/%3E%3C/svg%3E">
<style>{SHELL_CSS}</style>
</head>
<body data-theme="{current_theme()}">
<header class="topbar">
  <a class="brand" href="/"><span class="brand-mark">S</span><span>SocReel</span></a>
  <form class="global-search" method="get" action="/search">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
    <input type="search" name="q" placeholder="Search posts, media, pages" aria-label="Search SocReel" value="{html.escape(search_value, quote=True)}">
  </form>
  <div class="topbar-right">
    <div class="mobile-workspace">{workspace_switch_html()}</div>
    {account_menu}
    {theme_toggle_html()}
    {notifications_html()}
    {avatar_menu_html()}
  </div>
</header>
<div class="app">
  <aside class="rail">
    {workspace_switch_html()}
    <nav class="sidenav" aria-label="Sections">
      <span class="rail-label">Content</span>
      <a class="{nav_class("analytics")}" href="/">{nav_glyph("analytics")}<span>Analytics</span></a>
      <a class="{nav_class("planning")}" href="/schedule">{nav_glyph("planning")}<span>Planning</span></a>
      <a class="{nav_class("studio")}" href="/studio">{nav_glyph("studio")}<span>Reel Studio</span></a>
      <a class="{nav_class("library")}" href="/library">{nav_glyph("library")}<span>Library</span></a>
      {create_side}
      <span class="rail-label">Operations</span>
      <a class="{nav_class("queue")}" href="/queue">{nav_glyph("queue")}<span>Queue</span></a>
      <a class="{nav_class("approvals")}" href="/approvals">{nav_glyph("approvals")}<span>Approvals</span></a>
      <span class="rail-label">Channels</span>
      <a class="{nav_class("messages")}" href="/messages">{nav_glyph("inbox")}<span>Messages</span></a>
      <a class="{nav_class("connections")}" href="/connections">{nav_glyph("connections")}<span>Connections</span></a>
    </nav>
    <div class="rail-foot">
      {rail_plan_html()}
      <p class="rail-note">Private by default. Your media stays on this machine until it is published.</p>
    </div>
  </aside>
  <main>
{body}
  </main>
</div>
<nav class="bottomnav" aria-label="Primary">
  <a class="{nav_class("analytics")}" href="/">{nav_glyph("analytics")}<span>Analytics</span></a>
  <a class="{nav_class("planning")}" href="/schedule">{nav_glyph("planning")}<span>Planning</span></a>
  <a class="{nav_class("queue")}" href="/queue">{nav_glyph("queue")}<span>Queue</span></a>
  <a class="{nav_class("studio")}" href="/studio">{nav_glyph("studio")}<span>Studio</span></a>
  <a class="{nav_class("approvals")}" href="/approvals">{nav_glyph("approvals")}<span>Approvals</span></a>
  {create_bottom}
  <a class="{nav_class("messages")}" href="/messages">{nav_glyph("inbox")}<span>Messages</span></a>
  <a class="{nav_class("connections")}" href="/connections">{nav_glyph("connections")}<span>Connections</span></a>
</nav>
{UPDATES_SCRIPT}
</body>
</html>
"""


def error_page(messages):
    items = "".join(f"<li>{html.escape(message)}</li>" for message in messages)
    return f'<div class="error"><ul>{items}</ul></div>'


def login_note(row):
    if account_platform(row) != "facebook":
        return ""
    expiry = row_value(row, "user_token_expires_at")
    if not expiry:
        return '<p class="warn">Meta login expiry is unknown. Reconnect the login if publishing fails.</p>'
    remaining = parse_iso(expiry) - datetime.now(timezone.utc)
    if remaining < TOKEN_REFRESH_WINDOW:
        return f'<p class="warn">Meta login expires {html.escape(format_ist(expiry))}. Open the app once and it will try to renew it.</p>'
    return f'<p class="muted">Meta login valid until {html.escape(format_ist(expiry))}.</p>'


def connection_expiry_line(row):
    expiry_value = row_value(row, "user_token_expires_at")
    expiry = parse_iso(expiry_value)
    if expiry is None:
        return '<span class="expiry-chip warn">Expiry unknown</span>'
    remaining = expiry - datetime.now(timezone.utc)
    if remaining.total_seconds() <= 0:
        return f'<span class="expiry-chip err">Expired {html.escape(format_ist(expiry_value))}</span>'
    css = "expiry-chip warn" if remaining < TOKEN_REFRESH_WINDOW else "expiry-chip"
    label = "Expires" if remaining < TOKEN_REFRESH_WINDOW else "Valid until"
    return f'<span class="{css}">{label} {html.escape(format_ist(expiry_value))}</span>'


def expiry_sentence(value):
    when = format_ist(value)
    if not when:
        return ""
    moment = parse_iso(value)
    if moment is not None and moment <= datetime.now(timezone.utc):
        return f"It expired {when}."
    return f"It expires {when}."


def metric_spark(points, network, key, color):
    series = [point for point in points or [] if point.get("network") == network]
    coords, _text = sparkline(series, key)
    if not coords:
        return ""
    return (
        '<div class="kpi-spark"><svg viewBox="0 0 640 100" preserveAspectRatio="none" aria-hidden="true">'
        f'<polygon points="{coords} 640,100 0,100" fill="{color}" opacity=".08"/>'
        f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="2" '
        'vector-effect="non-scaling-stroke" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg></div>"
    )


def kpi(label, value, delta=None, spark=""):
    shown = "—" if value is None else f"{int(value):,}"
    icon = ""
    for name in ("Instagram", "Facebook", "YouTube"):
        if label.startswith(name):
            icon = platform_badge(name.lower())
            break
    change = '<em class="none">No data this period</em>' if value is None else ""
    if isinstance(delta, int) and isinstance(value, int):
        if delta > 0:
            change = f'<em class="up">+{delta:,} vs last week</em>'
        elif delta < 0:
            change = f'<em class="down">{delta:,} vs last week</em>'
        else:
            change = "<em>0 vs last week</em>"
    return f'<article class="kpi">{icon}<span>{html.escape(label)}</span><strong>{shown}</strong>{change}{spark}</article>'


def clip(text, limit):
    cleaned = (text or "").strip().replace("\n", " ")
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def post_score(post):
    total = 0
    for key in ("likes", "comments", "saves", "shares"):
        value = post.get(key)
        if isinstance(value, (int, float)):
            total += int(value)
    return total


def split_best(posts):
    posts = list(posts or [])
    if not posts:
        return None, []
    ranked = sorted(enumerate(posts), key=lambda item: (post_score(item[1]), -item[0]), reverse=True)
    best_index, best = ranked[0]
    if post_score(best) <= 0:
        return None, posts
    rest = [post for index, post in enumerate(posts) if index != best_index]
    return best, rest


def display_split(block):
    """Best post from the saved month. The newest six stay in their original order."""
    posts = list((block or {}).get("posts") or [])
    month = (block or {}).get("month")
    if not month:
        return split_best(posts)
    best, _rest = split_best(month)
    if not best:
        return None, posts
    best_id = str(best.get("id") or "")
    if not best_id:
        return split_best(posts)
    for index, post in enumerate(posts):
        if str(post.get("id") or "") == best_id:
            return post, posts[:index] + posts[index + 1:]
    return best, posts


def watch_label(ms):
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or ms < 0:
        return ""
    seconds = float(ms) / 1000
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{round(seconds):.0f}s"
    minutes = int(seconds // 60)
    rest = int(round(seconds % 60))
    if rest == 60:
        minutes += 1
        rest = 0
    return f"{minutes}m {rest:02d}s"


def skip_label(value):
    """A rate of 1 or less is a fraction. Anything larger is already a percent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return ""
    number = float(value)
    if number <= 1:
        number *= 100
    if number > 100:
        return ""
    return f"{number:.0f}%"


def stronger_hashtags(posts, limit=6):
    tagged = []
    for post in posts or []:
        seen = set()
        tags = []
        for tag in re.findall(r"#([A-Za-z0-9_]+)", post.get("caption") or ""):
            key = tag.lower()
            if key in seen:
                continue
            seen.add(key)
            tags.append("#" + tag)
        if tags:
            tagged.append((post_score(post), tags))
    if not tagged:
        return []
    best = max(score for score, _tags in tagged)
    if best <= 0:
        return []
    tally = {}
    order = []
    for score, tags in tagged:
        if score != best:
            continue
        for tag in tags:
            key = tag.lower()
            if key not in tally:
                order.append(tag)
                tally[key] = 0
            tally[key] += score
    order.sort(key=lambda tag: tally[tag.lower()], reverse=True)
    return order[:limit]


def apply_follower_history(payload, points, fetched_at):
    moment = parse_iso(fetched_at)
    if moment is None or not points:
        return
    early = (moment - timedelta(days=10)).isoformat()
    late = (moment - timedelta(days=6)).isoformat()
    for network in ("facebook", "instagram", "youtube"):
        block = payload.get(network) or {}
        if not block:
            continue
        current = block.get("followers")
        deltas = dict(block.get("deltas") or {})
        if isinstance(current, int) and not isinstance(deltas.get("followers"), int):
            earlier = [
                item for item in points
                if item.get("network") == network and early <= str(item.get("fetched_at") or "") <= late
                and isinstance(item.get("followers"), int)
            ]
            if earlier:
                earlier.sort(key=lambda item: item.get("fetched_at") or "")
                deltas["followers"] = int(current) - int(earlier[-1]["followers"])
        if network == "youtube":
            views = block.get("views")
            if (
                isinstance(views, int)
                and not isinstance(views, bool)
                and not isinstance(deltas.get("views"), int)
            ):
                earlier_views = [
                    item for item in points
                    if item.get("network") == "youtube" and early <= str(item.get("fetched_at") or "") <= late
                    and isinstance(item.get("views"), int) and not isinstance(item.get("views"), bool)
                ]
                if earlier_views:
                    earlier_views.sort(key=lambda item: item.get("fetched_at") or "")
                    deltas["views"] = int(views) - int(earlier_views[-1]["views"])
        block["deltas"] = deltas


def render_post_stats(post):
    cells = []
    for key, label in (
        ("views", "Views"),
        ("reach", "Reach"),
        ("likes", "Likes"),
        ("comments", "Comments"),
        ("saves", "Saves"),
        ("shares", "Shares"),
    ):
        number = post.get(key)
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        if key in {"reach", "saves", "shares"} and number == 0:
            continue
        cells.append(
            f'<div class="stat {key}"><span>{label}</span><strong>{number:,}</strong></div>'
        )
    extras = (
        ("Avg watch", watch_label(post.get("avg_watch_ms"))),
        ("Watch time", watch_label(post.get("watch_ms"))),
        ("Skip", skip_label(post.get("skip_rate"))),
    )
    for label, text in extras:
        if text:
            cells.append(f'<div class="stat"><span>{label}</span><strong>{html.escape(text)}</strong></div>')
    follows = post.get("follows")
    if isinstance(follows, int) and not isinstance(follows, bool):
        cells.append(f'<div class="stat"><span>Follows</span><strong>{follows:,}</strong></div>')
    if not cells:
        return ""
    return f'<div class="stats">{"".join(cells)}</div>'


def render_audience(audience):
    if not audience:
        return ""
    bits = []
    cities = [str(item) for item in (audience.get("cities") or []) if str(item).strip()]
    ages = [str(item) for item in (audience.get("ages") or []) if str(item).strip()]
    if cities:
        bits.append(", ".join(html.escape(item) for item in cities[:3]))
    if ages:
        bits.append(", ".join(html.escape(item) for item in ages[:2]))
    if not bits:
        return ""
    return f'<p class="hint">Audience · {" · ".join(bits)}</p>'


def render_hashtags(tags):
    if not tags:
        return ""
    chips = "".join(f'<span class="mini">{html.escape(tag)}</span>' for tag in tags)
    return f"<h3>Hashtags on stronger posts</h3><div class=\"mix\">{chips}</div>"


def render_own_hashtags(tags):
    if not tags:
        return ""
    chips = []
    for tag, score in tags:
        label = tag if str(tag).startswith("#") else f"#{tag}"
        chips.append(f'<span class="mini">{html.escape(label)} · {int(score)}</span>')
    return (
        "<h3>Your hashtags</h3>"
        '<p class="hint">Average of likes, comments, saves, and shares on posts this app published in the last 30 days.</p>'
        f'<div class="mix">{"".join(chips)}</div>'
    )


def reply_parts(replies, comment_id):
    value = (replies or {}).get(str(comment_id or ""))
    if isinstance(value, str):
        return value, ""
    if isinstance(value, dict):
        return str(value.get("message") or ""), str(value.get("at") or "")
    return "", ""


def render_thread(thread, replies):
    items = [item for item in (thread or []) if (item.get("text") or "").strip()]
    if not items:
        return ""
    items.sort(key=lambda item: comment_moment(item.get("at")), reverse=True)
    rows = []
    for comment in items[:8]:
        own = bool(comment.get("own"))
        name = "You" if own else (comment.get("author") or "Someone")
        initial = next((char for char in name if char.isalnum()), "?").upper()
        stamp = format_ist(comment.get("at"))
        thanked = ""
        message, _reply_at = reply_parts(replies, comment.get("id"))
        if message and not own:
            thanked = (
                f'<p class="reply"><span class="status published">Thanked</span> {html.escape(message)}</p>'
            )
        rows.append(
            '<div class="comment">'
            f'<span class="avatar" aria-hidden="true">{html.escape(initial)}</span>'
            "<div>"
            f'<div class="post-top"><strong>{html.escape(name)}</strong>'
            f'<span class="muted">{html.escape(stamp)}</span></div>'
            f"<p>{html.escape(comment.get('text') or '')}</p>"
            f"{thanked}</div></div>"
        )
    return "".join(rows)


def render_posts(posts, network, replies=None):
    if not posts:
        return "<p class='muted'>No recent posts returned.</p>"
    items = []
    for post in posts:
        caption = clip(post.get("caption"), 140) or "(no caption)"
        when = post.get("when") or ""

        thumb = thumb_img(post.get("thumb") or "")
        body = (
            f'<div class="post-main">{thumb}<div><div class="post-top">{platform_badge(network)}'
            f'<span class="muted">{html.escape(when)}</span></div>'
            f"<strong>{html.escape(caption)}</strong></div></div>"
            f"{render_post_stats(post)}"
        )
        if post.get("link"):
            card = f'<a class="post-card {network}" href="{html.escape(post["link"])}">{body}</a>'
        else:
            card = f'<article class="post-card {network}">{body}</article>'
        thread = render_thread(post.get("thread"), replies)
        if thread:
            count = len([item for item in (post.get("thread") or []) if (item.get("text") or "").strip()])
            noun = "comment" if count == 1 else "comments"
            card = (
                f'<div class="post-block {network}">{card}'
                f'<details class="thread-fold"><summary>{count} {noun}</summary>'
                f'<div class="thread">{thread}</div></details></div>'
            )
        items.append(card)
    return '<div class="post-list">' + "".join(items) + "</div>"


def network_comment_note(block):
    if not block:
        return ""
    if block.get("comment_note"):
        return str(block["comment_note"])
    posts = block.get("posts") or []
    if posts and not any("thread" in post for post in posts):
        return "Refresh to show who wrote on these posts."
    return ""


def render_network(title, block, replies=None, own_tags=None):
    network = title.lower()
    if not block:
        return f'<section class="panel"><h2>{html.escape(title)}</h2><p class="muted">Not connected.</p></section>'
    deltas = block.get("deltas") or {}
    tiles = [
        kpi("Followers", block.get("followers"), deltas.get("followers")),
        kpi(block.get("views_label") or "Views", block.get("views"), deltas.get("views")),
        kpi(block.get("interactions_label") or "Interactions", block.get("interactions"), deltas.get("interactions")),
    ]
    if block.get("reach") is not None:
        tiles.append(kpi("Reach", block.get("reach"), deltas.get("reach")))
    note = f'<p class="muted">{html.escape(block["note"])}</p>' if block.get("note") else ""
    errors = "".join(f'<p class="error">{html.escape(item)}</p>' for item in block.get("errors") or [])

    comment_note = network_comment_note(block)
    comment_line = f'<p class="hint">{html.escape(comment_note)}</p>' if comment_note else ""
    posts = block.get("posts") or []
    best, rest = display_split(block)
    best_html = ""
    if best:
        best_html = "<h3>Best recent</h3>" + render_posts([best], network, replies)
    if rest or not best:
        recent_html = "<h3>Recent posts</h3>" + render_posts(rest if best else posts, network, replies)
    else:
        recent_html = ""
    if network == "instagram" and own_tags:
        hashtags = render_own_hashtags(own_tags)
    elif network == "instagram":
        hashtags = render_hashtags(stronger_hashtags(block.get("month") or posts))
    else:
        hashtags = ""
    return f"""
    <section class="panel {network}">
      <div class="panel-head">
        {platform_badge(network)}
        <h2>{html.escape(title)}</h2>
        <span class="mini">Last 30 days</span>
      </div>
      <div class="kpis">{''.join(tiles)}</div>
      {render_audience(block.get("audience"))}
      {note}
      {best_html}
      {recent_html}
      {hashtags}
      {comment_line}
      {errors}
    </section>
    """


def comment_moment(value):
    moment = parse_iso(value)
    if moment is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment


def render_holds(holds, suggestions=None):
    suggestions = suggestions or {}
    rows = []
    for item in holds or []:
        kind = item.get("kind")
        if kind not in {"question", "complaint"}:
            continue
        label = "Question" if kind == "question" else "Complaint"
        author = item.get("author") or "Someone"
        comment_id = str(item.get("comment_id") or "")
        action = ""
        if comment_id:
            action = (
                '<form class="inline" method="post" action="/analytics/reply-suggest">'
                f'<input type="hidden" name="comment_id" value="{html.escape(comment_id, quote=True)}">'
                '<button class="pill" type="submit">Suggest reply</button></form>'
            )
        suggestion = suggestions.get(comment_id)
        suggestion_html = ""
        if suggestion:
            sensitive = bool(int(suggestion.get("sensitive") or 0))
            flag = (
                '<p class="warn">Sensitive case. Review before replying.'
                + (f' {html.escape(suggestion.get("reason") or "")}' if suggestion.get("reason") else "")
                + "</p>"
            ) if sensitive else (
                f'<p class="hint">Sentiment: {html.escape(suggestion.get("sentiment") or "neutral")}'
                + (f' · {html.escape(suggestion.get("reason"))}' if suggestion.get("reason") else "")
                + "</p>"
            )
            suggestion_html = (
                flag
                + '<form method="post" action="/analytics/reply-save">'
                + f'<input type="hidden" name="comment_id" value="{html.escape(comment_id, quote=True)}">'
                + f'<input type="hidden" name="sentiment" value="{html.escape(suggestion.get("sentiment") or "neutral", quote=True)}">'
                + f'<input type="hidden" name="sensitive" value="{1 if sensitive else 0}">'
                + f'<input type="hidden" name="reason" value="{html.escape(suggestion.get("reason") or "", quote=True)}">'
                + f'<label class="field">Suggested reply<textarea name="body" rows="3" maxlength="500">{html.escape(suggestion.get("body") or "")}</textarea></label>'
                + '<button class="pill" type="submit">Save edited reply</button></form>'
                + '<p class="hint">Not sent. Review it, then copy it into the comment yourself.</p>'
            )
        rows.append(
            f'<div class="hold"><p><span class="status queued">{html.escape(label)}</span> '
            f'<strong>{html.escape(author)}</strong> {html.escape(item.get("body") or "")}</p>'
            f'{action}{suggestion_html}</div>'
        )
        if len(rows) == 8:
            break
    if not rows:
        return ""
    return "<h3>Waiting on you</h3>" + "".join(rows)


def render_thanks(thanks, holds=None):
    if not thanks:
        return ""
    checked = "checked" if thanks.get("enabled") else ""
    like_checked = "checked" if thanks.get("likes") else ""
    notice = thanks.get("notice") or ""
    like_notice = thanks.get("like_notice") or ""
    warn = f'<p class="warn">{html.escape(notice)}</p>' if notice else ""
    like_warn = f'<p class="warn">{html.escape(like_notice)}</p>' if like_notice else ""
    return f"""
    <section class="panel">
      {warn}
      <form class="thanks-row" method="post" action="/analytics/thanks">
        <input type="hidden" name="enabled" value="0">
        <label class="field"><input type="checkbox" name="enabled" value="1" {checked}> Send thank-you replies</label>
        <button class="pill" type="submit">Save</button>
      </form>
      <p class="hint">A short casual reply goes out on its own for a compliment from the last 14 days. It uses their name, stays in the language they wrote in, and shows under that comment. A question or a complaint waits here. Emoji-only and giveaway bait are skipped. Turn this off to stop.</p>
      {like_warn}
      <form class="thanks-row" method="post" action="/analytics/likes">
        <input type="hidden" name="enabled" value="0">
        <label class="field"><input type="checkbox" name="enabled" value="1" {like_checked}> Like comments</label>
        <button class="pill" type="submit">Save</button>
      </form>
      <p class="hint">A like goes out on its own for a comment on a post this app published, including older comments. Your own comments are skipped. A complaint is not liked. Turn this off to stop.</p>
    </section>
    """


def holds_panel(holds, suggestions=None):
    inner = render_holds(holds, suggestions)
    if not inner:
        return ""
    return f'<section class="panel">{inner}</section>'


def render_result_strip(payload, network="all", channel=None, history=None):
    tiles = []
    titles = []
    if network in {"all", "instagram"}:
        titles.append("Instagram")
    if network in {"all", "facebook"}:
        titles.append("Facebook")
    spark_colors = {"Instagram": "#6228d7", "Facebook": "#1877f2", "YouTube": "#e11d48"}
    for title in titles:
        block = (payload or {}).get(title.lower()) or {}
        if not block:
            continue
        deltas = block.get("deltas") or {}
        view_name = str(block.get("views_label") or "views")
        action_name = str(block.get("interactions_label") or "interactions")
        fol_spark = metric_spark(history, title.lower(), "followers", spark_colors[title])
        view_spark = metric_spark(history, title.lower(), "views", spark_colors[title])
        action_spark = metric_spark(history, title.lower(), "interactions", spark_colors[title])
        reach_spark = metric_spark(history, title.lower(), "reach", spark_colors[title])
        tiles.append(kpi(f"{title} followers", block.get("followers"), deltas.get("followers"), fol_spark))
        tiles.append(kpi(f"{title} {view_name.lower()}", block.get("views"), deltas.get("views"), view_spark))
        tiles.append(kpi(f"{title} {action_name.lower()}", block.get("interactions"), deltas.get("interactions"), action_spark))
        if block.get("reach") is not None:
            tiles.append(kpi(f"{title} reach", block.get("reach"), deltas.get("reach"), reach_spark))
    if network == "all" and channel is not None:
        youtube = (payload or {}).get("youtube") if isinstance(payload, dict) else None
        if isinstance(youtube, dict) and (youtube_has_numbers(youtube) or youtube.get("errors")):
            count = youtube.get("followers")
            if isinstance(count, bool) or not isinstance(count, int):
                count = None
            deltas = youtube.get("deltas") or {}
            tiles.append(kpi("YouTube subscribers", count, deltas.get("followers"), metric_spark(history, "youtube", "followers", "#e11d48")))
        else:
            label = " ".join(str(row_value(channel, "page_name", "") or "").split())
            note = "YouTube numbers are not loaded yet."
            if label:
                note = f"{label}. {note}"
            tiles.append(
                '<article class="kpi"><span>YouTube subscribers</span><strong>—</strong>'
                f"<em>{html.escape(note)}</em></article>"
            )
    if not tiles:
        return ""
    return '<section class="panel result-strip"><h2>Last 30 days</h2>' f'<div class="kpis">{"".join(tiles)}</div></section>'


def render_reply_tone(tone):
    shown = html.escape(tone or "")
    return f"""
    <section class="panel">
      <h2>Reply tone</h2>
      <p class="hint">This prompt sets the tone of thank-you replies for this Page. Leave it empty to keep the usual casual tone. Each Page has its own. It is not posted by itself.</p>
      <form method="post" action="/analytics/tone">
        <label class="field">Prompt
          <textarea name="reply_tone" maxlength="800">{shown}</textarea>
        </label>
        <button class="pill" type="submit">Save tone</button>
      </form>
    </section>
    """


def sparkline(points, key):
    usable = []
    for point in points or []:
        moment = parse_iso(point.get("fetched_at"))
        value = point.get(key)
        if moment is not None and isinstance(value, int) and not isinstance(value, bool):
            usable.append((moment, value))
    if len(usable) < 2:
        return "", ""
    usable.sort(key=lambda item: item[0])
    start, end = usable[0][0], usable[-1][0]
    span = (end - start).total_seconds() or 1
    low = min(value for _moment, value in usable)
    high = max(value for _moment, value in usable)
    height = (high - low) or 1
    coords = []
    for moment, value in usable:
        x = 8 + (moment - start).total_seconds() / span * 624
        y = 10 + (1 - (value - low) / height) * 80
        coords.append(f"{x:.1f},{y:.1f}")
    summary = f"{usable[0][1]:,} to {usable[-1][1]:,}"
    return " ".join(coords), summary


METRIC_KEYS = (
    ("followers", "Followers"),
    ("views", "Views"),
    ("interactions", "Interactions"),
)


def metric_series(points, network, key):
    usable = []
    for point in points or []:
        if point.get("network") != network:
            continue
        moment = parse_iso(point.get("fetched_at"))
        value = point.get(key)
        if moment is not None and isinstance(value, int) and not isinstance(value, bool):
            usable.append((moment, value))
    usable.sort(key=lambda item: item[0])
    return usable


def compact_value(value):
    value = int(value)
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f}".rstrip("0").rstrip(".") + "m"
    if abs(value) >= 1_000:
        return f"{value / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{value:,}"


def smooth_path(coords):
    if len(coords) < 2:
        return ""
    parts = [f"M {coords[0][0]:.1f},{coords[0][1]:.1f}"]
    for (x0, y0), (x1, y1) in zip(coords, coords[1:]):
        mid = (x0 + x1) / 2
        parts.append(f"C {mid:.1f},{y0:.1f} {mid:.1f},{y1:.1f} {x1:.1f},{y1:.1f}")
    return " ".join(parts)


def trend_metric_view(points, names, key, color_map, label_map, hint, label, metric_label):
    series_data = []
    for name in names:
        series = metric_series(points, name, key)
        if len(series) >= 2:
            series_data.append((name, series))
    if not series_data:
        return ""
    all_points = [point for _name, series in series_data for point in series]
    start = min(point[0] for point in all_points)
    end = max(point[0] for point in all_points)
    span = (end - start).total_seconds() or 1
    low = min(point[1] for point in all_points)
    high = max(point[1] for point in all_points)
    if high == low:
        high = low + 1

    def xpos(moment):
        return 4 + (moment - start).total_seconds() / span * 632

    def ypos(value):
        return 8 + (1 - (value - low) / (high - low)) * 184

    grid = []
    for index in range(4):
        y = 8 + index * (184 / 3)
        grid.append(f'<line x1="0" y1="{y:.1f}" x2="640" y2="{y:.1f}" stroke="#EEECF4" stroke-width="1"/>')
    y_values = [high - (high - low) * index / 3 for index in range(4)]
    y_html = "".join(f"<span>{compact_value(round(value))}</span>" for value in y_values)
    x_labels = []
    for index in range(5):
        moment = start + (end - start) * (index / 4)
        x_labels.append(moment.astimezone(IST).strftime("%b %d"))
    x_html = "".join(f"<span>{html.escape(day)}</span>" for day in x_labels)

    defs = []
    lines = []
    legend = []
    for name, series in series_data:
        color = color_map[name]
        gradient_id = f"trend-{key}-{name}"
        defs.append(
            f'<linearGradient id="{gradient_id}" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="{color}" stop-opacity=".20"/>'
            f'<stop offset="1" stop-color="{color}" stop-opacity="0"/>'
            "</linearGradient>"
        )
        coords = [(xpos(moment), ypos(value)) for moment, value in series]
        path = smooth_path(coords)
        area = f"{path} L {coords[-1][0]:.1f},192 L {coords[0][0]:.1f},192 Z"
        lines.append(f'<path d="{area}" fill="url(#{gradient_id})"/>')
        lines.append(
            f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2.4" '
            'vector-effect="non-scaling-stroke" stroke-linecap="round" stroke-linejoin="round"/>'
        )
        last_x, last_y = coords[-1]
        last_value = series[-1][1]
        last_day = series[-1][0].astimezone(IST).strftime("%d %b")
        lines.append(
            f'<circle class="chart-dot" cx="{last_x:.1f}" cy="{last_y:.1f}" r="4" '
            f'fill="#fff" stroke="{color}" stroke-width="2.2">'
            f'<title>{html.escape(last_day)} · {label_map[name]} {last_value:,}</title></circle>'
        )
        legend_name = label_map[name] if len(names) > 1 else metric_label
        legend.append(
            f'<span><i class="swatch" style="background:{color}"></i>'
            f'{html.escape(legend_name)} {series[0][1]:,} to {last_value:,}</span>'
        )
    return (
        f'<div class="trend-view" data-metric="{key}">'
        f'<div class="trend-legend">{"".join(legend)}</div>'
        '<div class="chart-plot">'
        f'<div class="chart-y">{y_html}</div>'
        f'<div class="chart-canvas"><svg viewBox="0 0 640 200" role="img" aria-label="{html.escape(label)}">'
        f'<defs>{"".join(defs)}</defs>{"".join(grid)}{"".join(lines)}</svg></div>'
        "</div>"
        f'<div class="chart-x">{x_html}</div>'
        f'<p class="hint trend-note">{hint}</p>'
        "</div>"
    )


def render_trend(points, network, days=90):
    colors = {"instagram": "#6228d7", "facebook": "#1877f2", "youtube": "#ff0033"}
    display = {"instagram": "Instagram", "facebook": "Facebook", "youtube": "YouTube"}
    if network == "all":
        present = [
            name for name in ("instagram", "facebook")
            if len(metric_series(points, name, "followers")) >= 2
        ]
        if len(present) <= 1:
            return render_trend(points, present[0]) if present else ""
        names = present
    else:
        names = [network]
    hints = {
        "followers": "Followers at each save. One line for each network with a history.",
        "views": "Views saved at the same time. The 30-day total.",
        "interactions": "Likes, comments, saves and shares at each save.",
    }
    if network == "youtube":
        hints["followers"] = "Subscribers at each save."
    views = []
    for key, label in METRIC_KEYS:
        if network == "youtube" and key == "interactions":
            continue
        view_label = "Subscribers" if network == "youtube" and key == "followers" else label
        view = trend_metric_view(
            points, names, key, colors, display, hints[key],
            f"{view_label} over {days} days", view_label,
        )
        if view:
            views.append((key, view_label, view))
    if not views:
        return ""
    first_key = views[0][0]
    tabs = []
    for key, label, _view in views:
        checked = " checked" if key == first_key else ""
        tabs.append(
            f'<input type="radio" name="trend-metric-{network}" id="trend-{network}-{key}" '
            f'value="{key}"{checked}><label for="trend-{network}-{key}">{label}</label>'
        )
    scope = "Instagram + Facebook" if network == "all" else display.get(network, "Channel")
    return (
        '<section class="panel trend-card">'
        '<div class="trend-head"><div><h2>Audience growth</h2>'
        f'<p class="hint">{scope} · Last {days} days</p></div>'
        f'<div class="trend-tabs" role="tablist">{"".join(tabs)}</div></div>'
        + "".join(view for _key, _label, view in views)
        + "</section>"
    )


def render_week_lines(lines, open_id):
    if not lines:
        return ""
    rows = []
    for line in lines:
        mark = " on" if open_id is not None and int(line.get("id") or 0) == int(open_id) else ""
        label = str(line.get("label") or "Page")
        name, _, handle = label.partition(" · ")
        handle = "· " + handle.strip() if handle else ""
        text = str(line.get("text") or "No week yet")
        bits = []
        for bit in text.split(" · "):
            cleaned = bit.strip()
            if cleaned.startswith(("+0 ", "−0 ", "-0 ")):
                css = "flat"
            elif cleaned.startswith(("-", "−")):
                css = "down"
            elif cleaned.startswith("+"):
                css = "up"
            else:
                css = "flat"
            bits.append(f'<span class="week-delta {css}">{html.escape(cleaned)}</span>')
        rows.append(
            f'<li class="week-row{mark}">'
            f'<span class="avatar">{html.escape(connection_initial(name))}</span>'
            f'<span class="week-who"><b>{html.escape(name)}</b><span>{html.escape(handle)}</span></span>'
            f'<span class="week-nums">{"".join(bits)}</span>'
            "</li>"
        )
    return (
        '<section class="panel week-table"><h2>This week</h2>'
        '<p class="hint">Change since about a week ago. Views are the change in the 30-day total.</p>'
        f'<ul class="week-lines">{"".join(rows)}</ul></section>'
    )


def connection_groups(rows):
    groups = []
    index = {}
    for row in rows or []:
        group = login_group(row)
        if group not in index:
            index[group] = len(groups)
            groups.append({"group": group, "person": "", "rows": []})
        bucket = groups[index[group]]
        person = " ".join(str(row_value(row, "fb_user_name", "") or "").split())
        if person and not bucket["person"]:
            bucket["person"] = person
        bucket["rows"].append(row)
    return groups


def connection_toggle(account_id, action, label):
    return (
        f'<form method="post" action="/connections">'
        f'<input type="hidden" name="account_id" value="{int(account_id)}">'
        f'<input type="hidden" name="action" value="{html.escape(action)}">'
        f'<button class="pill" type="submit">{html.escape(label)}</button></form>'
    )


def connection_open(account_id, selected_id, active):
    if not active:
        return ""
    if selected_id is not None and int(selected_id) == int(account_id):
        return '<span class="pill on" title="This account is in the menu">In use</span>'
    return (
        '<form method="post" action="/account">'
        f'<input type="hidden" name="account_id" value="{int(account_id)}">'
        '<input type="hidden" name="next" value="/connections">'
        '<button class="pill" type="submit">Use</button></form>'
    )


def connection_initial(name):
    text = " ".join(str(name or "").split())
    return html.escape(text[:1].upper() or "P")


def external_notice_key(row):
    return "token_notice:" + str(row_value(row, "page_id", "") or "")


def render_external_screen(row, title):
    """Analytics, Planning, and Create post stay on Facebook until publishing exists."""
    platform = account_platform(row)
    label = platform_label(platform)
    name = " ".join(str(row_value(row, "page_name", "") or "").split()) or label
    handle = " ".join(str(row_value(row, "ig_username", "") or "").split()).lstrip("@")
    who = f"@{handle}" if handle else name
    body = (
        '<div class="page-head"><div><h1>' + html.escape(title) + "</h1>"
        f'<p class="muted">{html.escape(who)} · {html.escape(label)}</p></div></div>'
        '<section class="panel">'
        f"<p>{html.escape(label)} is connected. Analytics, planning, and publishing for it are not built yet.</p>"
        "<p>Open a Facebook Page for the planner.</p>"
        '<p><a class="create" href="/connections">Connections</a></p></section>'
    )
    return page_shell(title, body)


def external_connection_card(platform, rows, selected_id, notices):
    spec = LOGIN_APPS[platform]
    mine = [row for row in rows or [] if account_platform(row) == platform]
    chips = []
    for row in mine:
        account_id = int(row_value(row, "id"))
        active = int(row_value(row, "active", 1) or 0) == 1
        name = " ".join(str(row_value(row, "page_name", "") or "").split()) or spec["label"]
        handle = " ".join(str(row_value(row, "ig_username", "") or "").split()).lstrip("@")
        if platform == "x" and handle:
            title = f"@{handle}"
        else:
            title = name
        if platform == "youtube" and handle:
            detail = f"@{handle}"
        elif platform == "youtube":
            detail = "Channel"
        else:
            detail = "Account"
        kind = "Channel" if platform == "youtube" else "Account"
        notice = (notices or {}).get(f"ext:{account_id}") or ""
        note = f'<p class="warn">{html.escape(notice)}</p>' if notice else ""
        toggle = connection_toggle(account_id, "off" if active else "on", "Off" if active else "On")
        chips.append(
            f'<article class="account-chip{" is-off" if not active else ""}">'
            f'<span class="avatar">{connection_initial(title)}</span>'
            '<div class="chip-main">'
            f'<span class="hint">{html.escape(kind)}</span>'
            f"<strong>{html.escape(title)}</strong>"
            f'<span class="hint">{html.escape(detail)}</span>{note}'
            f'{connection_expiry_line(row)}</div>'
            f'<div class="login-actions">{toggle}{connection_open(account_id, selected_id, active)}</div></article>'
        )
    button = spec["add"] if mine else spec["connect"]
    hint = "" if mine else '<p class="hint">Not connected yet.</p>'
    active_rows = [row for row in mine if int(row_value(row, "active", 1) or 0) == 1]
    active_notice = any((notices or {}).get(f"ext:{int(row_value(row, 'id'))}") for row in active_rows)
    if not mine:
        state = '<span class="conn-state">Not connected</span>'
    elif not active_rows:
        state = '<span class="conn-state warn">Off</span>'
    elif active_notice:
        state = '<span class="conn-state warn">Needs reconnect</span>'
    else:
        state = '<span class="conn-state on">Connected</span>'
    return (
        '<section class="connect-card">'
        f'<div class="conn-head"><h2>{platform_badge(platform)}{html.escape(spec["label"])}</h2>{state}</div>'
        + "".join(chips)
        + f'<a class="connect-btn {platform}" href="/auth/{platform}/start">{html.escape(button)}</a>'
        + hint
        + "</section>"
    )


def render_connections(rows, selected_id, notices):
    facebook_rows = [row for row in rows or [] if account_platform(row) == "facebook"]
    groups = connection_groups(facebook_rows)
    facebook_blocks = []
    instagram_chips = []
    for group in groups:
        heading = group["person"] or "Facebook login"
        notice = (notices or {}).get(group["group"]) or ""
        note = f'<p class="warn">{html.escape(notice)}</p>' if notice else ""
        chips = []
        for row in group["rows"]:
            account_id = int(row_value(row, "id"))
            username = str(row_value(row, "ig_username", "") or "").strip()
            name = str(row_value(row, "page_name", "") or "").strip() or "Page"
            active = int(row_value(row, "active", 1) or 0) == 1
            instagram = f"Instagram @{username}" if username else "No linked Instagram"
            toggle = connection_toggle(account_id, "off" if active else "on", "Off" if active else "On")
            label = f"Page · {heading}" if group["person"] else "Page"
            chips.append(
                f'<article class="account-chip{" is-off" if not active else ""}">'
                f'<span class="avatar">{connection_initial(name)}</span>'
                '<div class="chip-main">'
                f'<span class="hint">{html.escape(label)}</span>'
                f'<strong>{html.escape(name)}</strong>'
                f'<span class="hint">{html.escape(instagram)}</span>'
                f'{connection_expiry_line(row)}</div>'
                f'<div class="login-actions">{toggle}{connection_open(account_id, selected_id, active)}</div></article>'
            )
            if username:
                instagram_chips.append(
                    f'<article class="account-chip{" is-off" if not active else ""}">'
                    f'<span class="avatar ig">{connection_initial(username)}</span>'
                    '<div class="chip-main"><span class="hint">Professional</span>'
                    f'<strong>@{html.escape(username)}</strong>'
                    f'<span class="hint">{html.escape(name)}</span></div>'
                    f'<div class="login-actions">{connection_open(account_id, selected_id, active)}</div></article>'
                )
        facebook_blocks.append(f"<h3>{html.escape(heading)}</h3>{note}" + "".join(chips))
    if instagram_chips:
        instagram = "".join(instagram_chips) + '<p class="hint">Comes with the Facebook Page.</p>'
    else:
        instagram = (
            '<button class="connect-btn instagram" type="button" disabled>Comes with a Facebook Page</button>'
            '<p class="hint">Not connected yet.</p>'
        )
    facebook_state = (
        f'<span class="conn-state on">{len(facebook_rows)} Page{"s" if len(facebook_rows) != 1 else ""}</span>'
        if facebook_rows else '<span class="conn-state">Not connected</span>'
    )
    instagram_state = (
        '<span class="conn-state on">Linked</span>' if instagram_chips
        else '<span class="conn-state">Not connected</span>'
    )
    return (
        '<div class="page-head"><div><h1>Connections</h1>'
        '<p class="sub">One account stays open. On keeps an account in the menu. '
        'Off leaves its posts and login on this computer.</p></div></div>'
        '<div class="connect-grid">'
        f'<section class="connect-card"><div class="conn-head"><h2>{platform_badge("facebook")}Facebook</h2>{facebook_state}</div>'
        + "".join(facebook_blocks)
        + '<a class="connect-btn facebook" href="/auth/meta/start">Add a Facebook login</a></section>'
        f'<section class="connect-card"><div class="conn-head"><h2>{platform_badge("instagram")}Instagram</h2>{instagram_state}</div>'
        f"{instagram}</section>"
        + "".join(external_connection_card(platform, rows, selected_id, notices) for platform in ("youtube", "linkedin", "x"))
        + "</div>"
    )


def network_strip(current, page, post_id=None, month=False):
    shown = current if current in NETWORK_CHOICES else "all"
    links = []
    for name in NETWORK_CHOICES:
        if page == "home":
            href = "/?network=" + name
        else:
            href = schedule_href(
                post_id if str(post_id or "").isdigit() else None,
                month=month,
                network=name,
            )
        mark = " on" if name == shown else ""
        links.append(f'<a class="{mark.strip()}" href="{html.escape(href)}">{NETWORK_LABELS[name]}</a>')
    return '<nav class="network-strip" aria-label="Network">' + "".join(links) + "</nav>"


def youtube_has_numbers(block):
    if not isinstance(block, dict):
        return False
    for key in ("followers", "views", "video_count"):
        value = block.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return True
    return bool(block.get("posts"))


def render_youtube_panel(channel, block=None):
    if channel is None:
        return '<section class="panel"><h2>YouTube</h2><p>YouTube is not connected yet.</p></section>'
    name = " ".join(str(row_value(channel, "page_name", "") or "").split()) or "YouTube"
    handle = display_handle(channel)
    who = f"{name} · @{handle}" if handle else name
    loaded = isinstance(block, dict) and (youtube_has_numbers(block) or block.get("errors"))
    if not loaded:
        return (
            '<section class="panel youtube">'
            '<div class="panel-head">{platform_badge("youtube")}<h2>YouTube</h2></div>'
            f"<p>{html.escape(who)}</p>"
            "<p>YouTube numbers are not loaded yet.</p>"
            '<div class="kpis">'
            '<article class="kpi"><span>Subscribers</span><strong>—</strong></article>'
            '<article class="kpi"><span>Views</span><strong>—</strong></article>'
            "</div></section>"
        )
    deltas = block.get("deltas") or {}
    followers = block.get("followers")
    views = block.get("views")
    videos = block.get("video_count")
    if isinstance(followers, bool) or not isinstance(followers, int):
        followers = None
    if isinstance(views, bool) or not isinstance(views, int):
        views = None
    if isinstance(videos, bool) or not isinstance(videos, int):
        videos = None
    tiles = [
        kpi("Subscribers", followers, deltas.get("followers")),
        kpi("Channel views", views, deltas.get("views")),
        kpi("Videos", videos),
    ]
    hints = ['<p class="hint">Channel views are the lifetime total, not the last 30 days.</p>']
    if block.get("hidden"):
        hints.append('<p class="hint">YouTube hides this subscriber count on the public channel.</p>')
    if block.get("note"):
        hints.append(f'<p class="muted">{html.escape(str(block["note"]))}</p>')
    errors = "".join(
        f'<p class="error">{html.escape(str(item))}</p>' for item in (block.get("errors") or [])
    )
    views_30 = block.get("views_30")
    if isinstance(views_30, int) and not isinstance(views_30, bool):
        tiles.append(kpi("Views, 30 days", views_30))
    if block.get("analytics_note"):
        hints.append(f'<p class="hint">{html.escape(str(block["analytics_note"]))}</p>')
    posts = block.get("posts") or []
    best, rest = split_best(posts)
    recent = ""
    if best:
        recent += "<h3>Best recent</h3>" + render_posts([best], "youtube")
    if rest:
        recent += "<h3>Recent videos</h3>" + render_posts(rest, "youtube")
    elif posts and not best:
        recent = "<h3>Recent videos</h3>" + render_posts(posts, "youtube")
    return (
        '<section class="panel youtube">'
        '<div class="panel-head">{platform_badge("youtube")}<h2>YouTube</h2></div>'
        f"<p>{html.escape(who)}</p>"
        f'<div class="kpis">{"".join(tiles)}</div>'
        + "".join(hints)
        + recent
        + errors
        + "</section>"
    )


def render_threads_panel():
    return '<section class="panel"><h2>Threads</h2><p>Threads is not connected yet.</p></section>'


def render_schedule_limit(network):
    if network == "youtube":
        text = "Scheduling a YouTube video is not available yet."
    elif network == "threads":
        text = "Scheduling a Threads post is not available yet."
    else:
        return ""
    return f'<section class="panel"><p>{html.escape(text)}</p></section>'


def render_attention(attention):
    items = []
    if attention.get("failed"):
        count = int(attention["failed"])
        noun = "failed post" if count == 1 else "failed posts"
        items.append(f'<a class="chip chip-err" href="/queue?status=failed"><span class="dot"></span>{count} {noun}</a>')
    if attention.get("retrying"):
        count = int(attention["retrying"])
        noun = "post" if count == 1 else "posts"
        items.append(f'<a class="chip chip-warn" href="/queue?status=retrying"><span class="dot"></span>{count} {noun} retrying</a>')
    if attention.get("drafts"):
        count = int(attention["drafts"])
        noun = "draft" if count == 1 else "drafts"
        items.append(f'<a class="chip chip-info" href="/schedule"><span class="dot"></span>{count} {noun} not queued</a>')
    if attention.get("connections"):
        count = int(attention["connections"])
        noun = "connection warning" if count == 1 else "connection warnings"
        items.append(f'<a class="chip chip-warn" href="/connections"><span class="dot"></span>{count} {noun}</a>')
    if not items:
        return ""
    return (
        '<section class="panel attention-strip">'
        '<span class="section-label">Needs attention</span>'
        + "".join(items)
        + '<a class="pill" href="/queue?status=failed" style="margin-left:auto">Open queue</a>'
        + "</section>"
    )


def render_overview(overview):
    stats = (
        ("Published", overview.get("published", 0), "/queue?status=published"),
        ("Scheduled", overview.get("scheduled", 0), "/queue?status=queued"),
        ("Drafts", overview.get("drafts", 0), "/schedule"),
        ("Failed", overview.get("failed", 0), "/queue?status=failed"),
        ("Accounts", overview.get("accounts", 0), "/connections"),
    )
    cards = "".join(
        f'<a class="overview-stat" href="{href}"><b>{int(value)}</b><span>{html.escape(label)}</span></a>'
        for label, value, href in stats
    )
    upcoming = "".join(
        f'<li><a href="/schedule?post={int(item["id"])}">{html.escape(item["title"])}</a>'
        f' <span class="hint">{html.escape(item["when"])} · {html.escape(item["status"])}</span></li>'
        for item in overview.get("upcoming") or []
    ) or '<li class="hint">Nothing scheduled yet.</li>'
    activity = "".join(
        f'<li><a href="/settings/activity?action={quote(str(item["action"] or ""))}">'
        f'{html.escape(audit_action_label(item["action"]))}</a>'
        f' <span class="hint">{html.escape(item["when"])} · {html.escape(item["actor"])}</span></li>'
        for item in overview.get("activity") or []
    ) or '<li class="hint">No activity yet.</li>'
    return f"""
    <section class="panel">
      <h2>Workspace overview</h2>
      <div class="overview-grid">{cards}</div>
      <div class="overview-columns">
        <div><h3>Upcoming</h3><ul>{upcoming}</ul></div>
        <div><h3>Recent activity</h3><ul>{activity}</ul></div>
      </div>
    </section>
    """


def render_home(row, snapshot, notice, thanks=None, replies=None, history=None, holds=None, tone="", weeks=None, reel_hours=None, own_tags=None, network="", channel=None, attention=None, overview=None, range_days=90, suggestions=None):
    shown = network if network in NETWORK_CHOICES else "all"
    instagram = f"@{row['ig_username']}" if row["ig_username"] else "No linked Instagram"
    refresh = ""
    if shown in {"all", "instagram", "facebook"} or (shown == "youtube" and channel is not None):
        refresh = (
            '<form method="post" action="/analytics/refresh">'
            f"{hidden_network(network)}"
            '<button class="pill" type="submit">Refresh</button></form>'
        )
    body = f"""
    <div class="page-head">
      <div>
        <h1>Analytics</h1>
        <p class="sub"><span>{html.escape(row["page_name"])}</span><span class="sep">·</span><span>{html.escape(instagram)}</span><span class="sep">·</span><span>saved {html.escape(format_ist(row["updated_at"]))}</span></p>
      </div>
      <div class="head-actions">
        {refresh}
      </div>
    </div>
    <div class="filter-row">{network_strip(shown, "home")}</div>
    <div class="queue-filters">
      <a class="{'on' if range_days == 7 else ''}" href="/?range=7{('&network=' + network) if network in NETWORK_CHOICES and network != 'all' else ''}">7 days</a>
      <a class="{'on' if range_days == 30 else ''}" href="/?range=30{('&network=' + network) if network in NETWORK_CHOICES and network != 'all' else ''}">30 days</a>
      <a class="{'on' if range_days == 90 else ''}" href="/?range=90{('&network=' + network) if network in NETWORK_CHOICES and network != 'all' else ''}">90 days</a>
    </div>
    {render_attention(attention) if attention else ""}
    {render_overview(overview) if overview else ""}
    """
    if shown == "threads":
        return page_shell("Analytics", body + render_threads_panel())
    if shown == "youtube":
        youtube_block = None
        if snapshot is not None:
            try:
                loaded = json.loads(snapshot["payload_json"])
            except (TypeError, json.JSONDecodeError):
                loaded = None
            if isinstance(loaded, dict):
                apply_follower_history(loaded, history or [], snapshot["fetched_at"])
                youtube_block = loaded.get("youtube")
                if isinstance(youtube_block, dict):
                    body += f'<p class="muted">Updated {html.escape(format_ist(snapshot["fetched_at"]))}.</p>'
        body += render_youtube_panel(channel, youtube_block)
        if youtube_has_numbers(youtube_block):
            body += render_trend(history, "youtube")
        return page_shell("Analytics", body)
    login = login_note(row)
    if notice:
        body += f'<p class="warn">{html.escape(notice)}</p>'
    settings_fold = (
        '<details class="settings-fold"><summary>Replies and automation</summary>'
        f'<div class="settings-body">{render_thanks(thanks)}{render_reply_tone(tone)}</div>'
        "</details>"
    )
    waiting = holds_panel(holds, suggestions)
    if snapshot is None:
        body += f'<div class="status-line">{login}</div>'
        if shown == "all" and channel is not None:
            body += render_result_strip({}, "all", channel, history)
        body += waiting
        body += '<section class="panel"><p>Analytics have not been loaded yet. Refresh to pull the last 30 days.</p></section>'
        body += settings_fold
        return page_shell("Analytics", body)
    payload = json.loads(snapshot["payload_json"])
    apply_follower_history(payload, history or [], snapshot["fetched_at"])
    body += (
        '<div class="status-line">'
        + login
        + f'<p>Updated {html.escape(format_ist(snapshot["fetched_at"]))}. Facebook view counts often lag by a day or two.</p>'
        + "</div>"
    )
    body += render_result_strip(payload, shown, channel, history)
    trend_html = ""
    if shown == "all":
        trend_html = render_trend(history, "all", range_days)
    elif shown in {"instagram", "facebook"}:
        trend_html = render_trend(history, shown, range_days)
    body += trend_html
    body += waiting
    if shown == "all":
        body += render_week_lines(weeks, row.get("id") if isinstance(row, dict) else row["id"] if "id" in row.keys() else None)
    body += settings_fold
    if shown in {"all", "instagram"}:
        body += render_network("Instagram", payload.get("instagram"), replies, own_tags)
    if shown in {"all", "facebook"}:
        body += render_network("Facebook", payload.get("facebook"), replies)
    shared = payload.get("errors") or []
    if shared:
        body += error_page(shared)
    return page_shell("Analytics", body)


def variant_editor(network, values, library):
    values = values or {}
    enabled = bool(values.get("enabled", bool(values)))
    label = platform_label(network)
    media = values.get("media_path") or ""
    options = ['<option value="">Use the master media</option>']
    names = list(library or [])
    if network == "youtube":
        names = [name for name in names if media_kind_for(name) == "video"]
    if media and media not in names:
        names.insert(0, media)
    for name in names:
        kind = media_kind_for(name) or "file"
        options.append(
            f'<option value="{html.escape(name, quote=True)}"'
            f'{" selected" if name == media else ""}>{html.escape(name)} · {html.escape(kind)}</option>'
        )
    return f"""
    <details class="field-help variant-box"{" open" if enabled else ""}>
      <summary>{label} only</summary>
      <p class="hint">A variant affects only {label}. Leave the caption empty to remove it for this network. Other platforms keep the master content.</p>
      <label class="hint"><input type="checkbox" name="variant_on_{network}"{" checked" if enabled else ""}> Use different content for {label}</label>
      <label class="field">Caption for {label}
        <textarea name="variant_caption_{network}" maxlength="{CAPTION_LIMIT}">{html.escape(values.get("caption") or "")}</textarea>
      </label>
      <label class="field">Hook for {label}
        <input type="text" name="variant_hook_{network}" maxlength="180" value="{html.escape(values.get("hook") or "")}">
      </label>
      <label class="field">Media for {label}
        <select name="variant_media_{network}">{"".join(options)}</select>
      </label>
      {('<p class="hint">YouTube needs a video file.</p>' if network == "youtube" else "")}
      <label class="field">Public image URL for {label}
        <input type="url" name="variant_public_image_url_{network}" value="{html.escape(values.get("public_image_url") or "")}" placeholder="https://example.com/photo.jpg">
      </label>
    </details>
    """


def approval_form_html(post_id, approval):
    if not post_id:
        return ""
    current = ""
    if approval is not None:
        current = (
            f'<p class="hint">Latest decision: {html.escape(approval["status"])}'
            f' · version {int(approval["version"] or 1)}'
            + (f' · {html.escape(approval["comment"])}' if approval["comment"] else "")
            + "</p>"
        )
    return f"""
    <section class="panel">
      <h2>Approval</h2>
      {current}
      <p class="hint">Submitting is optional. A submitted draft stays a draft until an owner or admin approves it. Queue is blocked while a decision is pending, rejected, or cleared by an edit.</p>
      <form method="post" action="/approvals/submit">
        <input type="hidden" name="post_id" value="{int(post_id)}">
        <label class="field">Note for the approver
          <input type="text" name="comment" maxlength="500" placeholder="Optional">
        </label>
        <p><button type="submit">Submit for approval</button> <a class="pill" href="/approvals">Approvals</a></p>
      </form>
    </section>
    """


def render_compose(row, messages=None, form=None, post_id=None, sets=None, library=None, variants=None, approval=None):
    if row is None:
        return page_shell(
            "Create post",
            '<section class="panel"><p>Add a Facebook login on Connections before composing.</p><p><a class="create" href="/connections">Connections</a></p></section>',
        )
    if form is None:
        form = {}
        selected = {"facebook", "instagram"} if row["ig_user_id"] else {"facebook"}
    else:
        selected = set(form.get("networks") or [])
    caption = form.get("caption") or ""
    hook = form.get("hook") or ""
    public_image_url = form.get("public_image_url") or ""
    tags = form.get("tags") or ""
    when = form.get("when") or "now"
    publish_local = form.get("publish_local") or ""
    reuse_media = form.get("reuse_media") or ""
    facebook_checked = "checked" if "facebook" in selected else ""
    instagram_checked = "checked" if "instagram" in selected else ""
    instagram_disabled = "" if row["ig_user_id"] else "disabled"
    now_checked = "checked" if when != "schedule" else ""
    later_checked = "checked" if when == "schedule" else ""
    hidden = f'<input type="hidden" name="post_id" value="{int(post_id)}">' if post_id else ""
    hidden_reuse = f'<input type="hidden" name="reuse_media" value="{html.escape(reuse_media)}">' if reuse_media else ""
    saved_note = f'<p class="hint">Using saved file {html.escape(reuse_media)} until you choose a new one.</p>' if reuse_media else ""
    hash_buttons = []
    for item in sets or []:
        text = html.escape(item["body"]).replace("\n", "&#10;")
        hash_buttons.append(
            f'<button type="button" class="pill hash-insert" data-text="{text}">{html.escape(item["name"])}</button>'
        )
    hash_row = f'<div class="tool-row"><span class="hint">Hashtag sets</span>{"".join(hash_buttons)}</div>' if hash_buttons else ""
    library_links = []
    for name in library or []:
        thumb = file_thumb(name) or f'<span>{html.escape(name)}</span>'
        library_links.append(f'<a class="library-card" href="/compose?media={html.escape(name)}">{thumb}</a>')
    library_row = f'<div class="tool-row"><span class="hint">Saved files</span>{"".join(library_links)}</div>' if library_links else ""
    capability_help = " ".join(f"{name}: {note}" for name, note in capabilities.summary())
    approval_form = approval_form_html(post_id, approval)
    variant_html = ""
    if "facebook" in selected or "instagram" in selected or "youtube" in selected:
        blocks = []
        if "facebook" in selected:
            blocks.append(variant_editor("facebook", (variants or {}).get("facebook"), library))
        if "instagram" in selected:
            blocks.append(variant_editor("instagram", (variants or {}).get("instagram"), library))
        if "youtube" in selected:
            blocks.append(variant_editor("youtube", (variants or {}).get("youtube"), library))
        if blocks:
            variant_html = (
                '<p class="sec-label">Per-network variants</p>'
                + "".join(blocks)
            )
    youtube_note = (
        '<p class="hint">This post also targets YouTube. Change that on Planning.</p>'
        if "youtube" in selected else ""
    )
    errors = error_page(messages) if messages else ""
    brand = html.escape(row["page_name"])
    if row["ig_username"]:
        brand += " and @" + html.escape(row["ig_username"])
    preview = html.escape(clip(combined_text(hook, caption), 180) or "Your caption will show here")
    media_label = preview_box(reuse_media, public_image_url)
    return page_shell(
        "Create post",
        f"""
        {errors}
        <div class="page-head">
          <div>
            <h1>Create post</h1>
            <p class="sub">{html.escape(row["page_name"])} <span class="sep">·</span> {html.escape("@" + row["ig_username"]) if row["ig_username"] else "No linked Instagram"} <span class="sep">·</span> India time</p>
          </div>
          <div class="head-actions">
            <a class="pill" href="/schedule">Planning</a>
          </div>
        </div>
        <div class="composer">
          <div class="composer-main">
          <form id="compose-form" class="panel editor" method="post" action="/compose" enctype="multipart/form-data">
            {hidden}
            {hidden_reuse}
            <p class="sec-label">Publish to</p>
            {youtube_note}
            <div class="net-stack">
              <label class="net-card facebook">
                <input type="checkbox" name="networks" value="facebook" {facebook_checked}>
                {platform_badge("facebook")}
                <span class="net-copy"><b>Facebook</b><span>{html.escape(row["page_name"])} · Page</span></span>
                <span class="net-check" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12 4 4L19 6"/></svg></span>
              </label>
              <label class="net-card instagram">
                <input type="checkbox" name="networks" value="instagram" {instagram_checked} {instagram_disabled}>
                {platform_badge("instagram")}
                <span class="net-copy"><b>Instagram</b><span>{(html.escape("@" + row["ig_username"]) + " · Professional") if row["ig_username"] else "Not linked to this Page"}</span></span>
                <span class="net-check" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12 4 4L19 6"/></svg></span>
              </label>
            </div>

            <div class="field">
              <div class="field-head"><label for="hook">Hook</label><span>One line that stops the scroll</span></div>
              <input id="hook" type="text" name="hook" maxlength="180" value="{html.escape(hook)}">
            </div>

            <div class="field">
              <div class="field-head"><label for="caption">Caption</label><span id="caption-count"></span></div>
              <textarea id="caption" name="caption" maxlength="{CAPTION_LIMIT}">{html.escape(caption)}</textarea>
            </div>

            {hash_row}

            <div class="field">
              <div class="field-head"><label for="tags">Tags</label><span>Comma separated</span></div>
              <input id="tags" type="text" name="tags" placeholder="trend, outfit" value="{html.escape(tags)}">
            </div>

            <p class="sec-label">Media</p>
            <div class="upload-row">
              <span class="upload-ico">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4"/><path d="m7 9 5-5 5 5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/></svg>
              </span>
              <span class="upload-copy"><b>Photo or video</b><span id="file-name">{html.escape((form.get("local_name") or "") or "No file chosen")}</span></span>
              <button class="pill" type="submit" form="file-browse">Browse</button>
            </div>
            <input type="hidden" name="local_file" value="{html.escape(form.get("local_file") or "")}">
            {saved_note}
            {library_row}

            <div class="field">
              <div class="field-head"><label for="public_image_url">Public image URL</label><span>Instagram feed photos</span></div>
              <input id="public_image_url" type="url" name="public_image_url" placeholder="https://example.com/photo.jpg" value="{html.escape(public_image_url)}">
            </div>

            <details class="field-help">
              <summary>What can each network take?</summary>
              <p class="hint">{capability_help}</p>
            </details>

            {variant_html}

            <div class="field">
              <div class="field-head"><label for="ai_brief">AI brief</label><span>Optional</span></div>
              <input id="ai_brief" type="text" name="ai_brief" maxlength="300" value="{html.escape(form.get("ai_brief") or "")}" placeholder="What should this post say?">
            </div>

            <p class="sec-label">Schedule</p>
            <div class="segment">
              <label><input type="radio" name="when" value="now" {now_checked}> Publish now</label>
              <label><input type="radio" name="when" value="schedule" {later_checked}> Schedule</label>
            </div>
            <label class="field when-field">When, India time
              <input type="datetime-local" name="publish_local" value="{html.escape(publish_local)}">
            </label>
          </form>
          </div>

          <aside class="preview-col" aria-label="Post preview">
            <div class="preview-tabs preview-platforms" role="tablist" aria-label="Preview platform">
              <button type="button" class="preview-platform on" data-platform="instagram" role="tab" aria-selected="true">Instagram</button>
              <button type="button" class="preview-platform" data-platform="facebook" role="tab" aria-selected="false">Facebook</button>
              <button type="button" class="preview-platform" data-platform="youtube" role="tab" aria-selected="false">YouTube Shorts</button>
              <button type="button" class="preview-platform" data-platform="linkedin" role="tab" aria-selected="false">LinkedIn</button>
              <button type="button" class="preview-platform" data-platform="x" role="tab" aria-selected="false">X</button>
            </div>
            <div class="preview-tabs" role="tablist" aria-label="Preview shape">
              <button type="button" class="preview-tab on" data-frame="feed" role="tab" aria-selected="true">Feed 4:5</button>
              <button type="button" class="preview-tab" data-frame="square" role="tab" aria-selected="false">Square 1:1</button>
              <button type="button" class="preview-tab" data-frame="story" role="tab" aria-selected="false">Story 9:16</button>
            </div>
            <div class="phone frame-feed platform-instagram" id="preview-card">
              <div class="phone-head">
                <span class="avatar">{html.escape(connection_initial(row["page_name"]))}</span>
                <span class="phone-who"><b>{html.escape(row["ig_username"] or row["page_name"])}</b><span>{html.escape(row["page_name"])}</span></span>
                <span class="phone-dots">···</span>
              </div>
              <div class="phone-media" id="preview-media">{media_label}</div>
              <div class="phone-actions" aria-hidden="true">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M19 14c1.5-1.4 3-3.2 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.8 0-3 .5-4.5 2-1.5-1.5-2.7-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4.1 3 5.5l7 7Z"/></svg>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.9 8.9 0 0 1-3.8-.9L3 21l1.9-5.2A8.4 8.4 0 0 1 3.9 11.5a8.4 8.4 0 0 1 9-8.4 8.4 8.4 0 0 1 8.1 8.4Z"/></svg>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></svg>
                <svg class="save" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21 12 16 5 21V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2Z"/></svg>
              </div>
              <div class="phone-body">
                <p class="phone-likes">Preview · Draft</p>
                <p class="phone-caption"><b>{html.escape("@" + row["ig_username"]) if row["ig_username"] else html.escape(row["page_name"])}</b> <strong id="preview-caption">{preview}</strong></p>
                <p class="muted" id="preview-when">Publish now · IST</p>
              </div>
            </div>
            <p class="hint" id="preview-limit">Instagram · 2,200 characters · feed 4:5 or Reel 9:16</p>
            {approval_form}
          </aside>

          <div class="actions-bar">
            <span class="hint" id="composer-state">Not scheduled yet</span>
            <div class="actions-right">
              <button class="pill" type="submit" form="compose-form" name="intent" value="generate">Write with AI</button>
              <button class="pill" type="submit" form="compose-form" name="intent" value="draft">Save draft</button>
              <button class="pill" type="submit" form="compose-form" name="intent" value="publish_now">Publish now</button>
              <button class="create" type="submit" form="compose-form" name="intent" value="schedule">Schedule post</button>
            </div>
          </div>
        </div>
        <form id="file-browse" method="post" action="/compose/browse">{hidden}</form>
        <script>
        (function () {{
          var caption = document.querySelector("[name=caption]");
          var hook = document.querySelector("[name=hook]");
          var preview = document.getElementById("preview-caption");
          var when = document.getElementById("preview-when");
          var file = document.querySelector("[name=media]");
          var media = document.getElementById("preview-media");
          var url = document.querySelector("[name=public_image_url]");
          var local = document.querySelector("[name=publish_local]");
          var count = document.getElementById("caption-count");
          var savedMedia = media.innerHTML;
          var blobUrl = "";
          function paint() {{
            var lead = hook ? (hook.value || "").trim() : "";
            var text = (caption.value || "").trim();
            var shown = lead && text ? lead + "\\n" + text : (lead || text);
            preview.textContent = shown || "Your caption will show here";
            count.textContent = shown.length.toLocaleString() + " / {CAPTION_LIMIT}";
            count.classList.toggle("over", shown.length > {CAPTION_LIMIT});
            var scheduled = document.querySelector("[name=when][value=schedule]").checked;
            when.textContent = scheduled && local.value ? local.value.replace("T", " ") + " IST" : "Publish now · IST";
          }}
          function paintMedia() {{
            if (!file) return;
            var picked = file.files && file.files[0];
            var fileName = document.getElementById("file-name");
            if (fileName) fileName.textContent = picked ? picked.name : "No file chosen";
            if (picked) {{
              if (blobUrl) URL.revokeObjectURL(blobUrl);
              blobUrl = URL.createObjectURL(picked);
              media.replaceChildren();
              var node;
              if ((picked.type || "").indexOf("video/") === 0) {{
                node = document.createElement("video");
                node.muted = true;
                node.playsInline = true;
                node.preload = "metadata";
                node.src = blobUrl;
              }} else if ((picked.type || "").indexOf("image/") === 0) {{
                node = document.createElement("img");
                node.alt = "";
                node.src = blobUrl;
              }} else {{
                node = document.createElement("span");
                node.textContent = picked.name;
              }}
              media.appendChild(node);
              return;
            }}
            var link = (url.value || "").trim();
            if (link.indexOf("https://") === 0) {{
              media.replaceChildren();
              var img = document.createElement("img");
              img.alt = "";
              img.src = link;
              media.appendChild(img);
              return;
            }}
            media.innerHTML = savedMedia;
          }}
          caption.addEventListener("input", paint);
          if (hook) hook.addEventListener("input", paint);
          local.addEventListener("input", paint);
          url.addEventListener("input", paintMedia);
          if (file) file.addEventListener("change", paintMedia);
          document.querySelectorAll("[name=when]").forEach(function (node) {{
            node.addEventListener("change", function () {{
              var scheduled = document.querySelector("[name=when][value=schedule]").checked;
              composerState.textContent = scheduled ? "Will schedule at the time you pick" : "Goes out on the next queue check";
              paint();
            }});
          }});
          var composerState = document.getElementById("composer-state");
          var previewNotes = {{
            instagram: "Instagram · 2,200 characters · feed 4:5 or Reel 9:16",
            facebook: "Facebook · 63,206 characters · text, photo, or Reel",
            youtube: "YouTube Shorts · video only · 9:16 · publishing when a channel matches",
            linkedin: "LinkedIn · 3,000 characters · preview only, publishing not built",
            x: "X · 280 characters · preview only, publishing not built"
          }};
          document.querySelectorAll(".preview-tab").forEach(function (tab) {{
            tab.addEventListener("click", function () {{
              document.querySelectorAll(".preview-tab").forEach(function (other) {{
                var on = other === tab;
                other.classList.toggle("on", on);
                other.setAttribute("aria-selected", on ? "true" : "false");
              }});
              var card = document.getElementById("preview-card");
              card.classList.remove("frame-feed", "frame-square", "frame-story");
              card.classList.add("frame-" + tab.getAttribute("data-frame"));
            }});
          }});
          document.querySelectorAll(".preview-platform").forEach(function (tab) {{
            tab.addEventListener("click", function () {{
              document.querySelectorAll(".preview-platform").forEach(function (other) {{
                var on = other === tab;
                other.classList.toggle("on", on);
                other.setAttribute("aria-selected", on ? "true" : "false");
              }});
              var card = document.getElementById("preview-card");
              card.classList.remove("platform-instagram", "platform-facebook", "platform-youtube", "platform-linkedin", "platform-x");
              var platform = tab.getAttribute("data-platform");
              card.classList.add("platform-" + platform);
              var note = document.getElementById("preview-limit");
              if (note) note.textContent = previewNotes[platform] || "";
            }});
          }});
          document.querySelectorAll(".hash-insert").forEach(function (node) {{
            node.addEventListener("click", function () {{
              var extra = node.getAttribute("data-text") || "";
              if (!extra) return;
              caption.value = (caption.value.replace(/\\s+$/, "") + (caption.value.trim() ? "\\n" : "") + extra).slice(0, {CAPTION_LIMIT});
              paint();
            }});
          }});
          paint();
        }})();
        </script>
        """,
    )


def unique_posts(rows):
    posts = []
    seen = set()
    for row in rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        siblings = [item for item in rows if item["id"] == row["id"]]
        networks = [item for item in (row["networks"] or "").split(",") if item]
        if not networks:
            networks = [item["network"] for item in siblings if item["network"]]
        if networks == ["facebook"]:
            accent = "facebook"
        elif networks == ["instagram"]:
            accent = "instagram"
        elif "facebook" in networks and "instagram" in networks:
            accent = "both"
        else:
            accent = networks[0] if networks else "both"
        posts.append({"row": row, "siblings": siblings, "accent": accent})
    return posts


def safe_media_name(name):
    return bool(name) and bool(re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", name))


def video_tag(name, poster):
    extra = ""
    if poster and re.fullmatch(r"[0-9a-f]{20}\.(jpg|png|webp)", poster):
        extra = f' poster="/thumbs/{poster}"'
    return f'<div class="reel-frame"><video src="/media/{html.escape(name)}"{extra} muted playsinline controls></video></div>'


def file_thumb(name, large=False):
    if not safe_media_name(name):
        return ""
    kind = media_kind_for(name)
    if kind == "image":
        css = ' class="thumb"' if large else ""
        return f'<img{css} src="/media/{html.escape(name)}" alt="">'
    if kind == "video":
        still = video_still(MEDIA_DIR / name, "media:" + name, MEDIA_DIR)
        return thumb_img(still or "", large=large)
    return ""


def preview_box(reuse_media, public_image_url):
    thumb = file_thumb(reuse_media, large=True)
    if thumb:
        return thumb
    if reachable_https(public_image_url):
        return f'<img src="{html.escape(public_image_url)}" alt="">'
    label = reuse_media or "Photo or Reel"
    return f"<span>{html.escape(label)}</span>"


def link_still(row):
    url = row["public_image_url"] if "public_image_url" in row.keys() else None
    if not reachable_https(url):
        return None
    return cache_picture(url, "link:" + url)


def media_thumb(row, large=False):
    name = row["media_path"] if "media_path" in row.keys() else None
    if not safe_media_name(name):
        return ""
    if row["media_kind"] == "image":
        return file_thumb(name, large=large)
    if row["media_kind"] == "video" and not large:
        return file_thumb(name) or '<span class="mini">Reel</span>'
    return ""


def cover_name(post):
    siblings = post.get("siblings") or []
    ordered = sorted(siblings, key=lambda item: 0 if item["network"] == "instagram" else 1)
    for item in ordered:
        remote_id = item["remote_id"] if "remote_id" in item.keys() else None
        network = item["network"] if "network" in item.keys() else None
        if not remote_id or not network:
            continue
        name = thumb_file(f"{network}:{remote_id}")
        if name:
            return name
    return None


def plan_thumb(post, large=False):
    row = post["row"]
    name = row["media_path"] if "media_path" in row.keys() else None
    cover = None
    if "cover_ms" in row.keys() and row["cover_ms"] is not None:
        cover = thumb_file(f"cover:{row['id']}")
    remote = cover_name(post)
    local_still = None
    if not cover and safe_media_name(name) and row["media_kind"] == "video":
        local_still = video_still(MEDIA_DIR / name, "media:" + name, MEDIA_DIR)
    link = None
    if row["media_kind"] != "image" and not cover and not remote and not local_still:
        link = link_still(row)
    still_name = cover or remote or local_still or link
    if row["media_kind"] == "image":
        return media_thumb(row, large=large) or thumb_img(still_name or "", large=large)
    if large and row["media_kind"] == "video" and safe_media_name(name):
        return video_tag(name, still_name)
    if still_name:
        return thumb_img(still_name, large=large)
    if large and row["media_kind"] == "video":
        return thumb_img(still_name or "", large=True)
    return media_thumb(row, large=large)


def draft_is_scheduled(row, now=None):
    if row["status"] != "draft":
        return False
    moment = parse_iso(row["publish_at"])
    if moment is None:
        return False
    now = now or datetime.now(timezone.utc)
    return moment > now + timedelta(minutes=1)


def display_when(row):
    if row["status"] == "draft" and not draft_is_scheduled(row):
        return "No time yet"
    return format_ist(row["publish_at"])


PROGRESS_POLL_SECONDS = 1
PROGRESS_SCRIPT = """<script data-poll="progress">
(function () {
  function tick() {
    fetch("/planner/progress", {cache: "no-store"}).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (data) {
      if (!data) return;
      if (!data.running) { location.reload(); return; }
      var box = document.getElementById("prepare-progress");
      if (box && typeof data.html === "string") box.innerHTML = data.html;
    }).catch(function () {});
  }
  setInterval(tick, %d);
})();
</script>""" % (PROGRESS_POLL_SECONDS * 1000)


def banner_line(status):
    if not status:
        return ""
    stage = str(status.get("stage") or "")
    try:
        total = int(status.get("total") or 0)
        done = int(status.get("done") or 0)
    except (TypeError, ValueError):
        total = 0
        done = 0
    name = status.get("file") or ""
    when = status.get("when") or ""
    if stage == "fill":
        if name:
            line = f"Mixing {done + 1} of {total}: {name}"
            if when:
                line += f" for {when}"
        else:
            line = f"Starting {total} drafts."
    elif stage == "prepare":
        line = f"Checking the reel, then the cover and caption {done + 1} of {max(total, 1)}"
        if name:
            line += f": {name}"
    elif stage == "recheck":
        line = f"Checking scheduled reels {done + 1} of {max(total, 1)}"
        if name:
            line += f": {name}"
    elif stage == "done" and status.get("kind") == "recheck":
        noun = "reel" if done == 1 else "reels"
        parts = [f"Checked {done} scheduled {noun}."]
        for item in status.get("skipped") or []:
            if not isinstance(item, dict):
                continue
            label = item.get("file") or "Scheduled reel"
            parts.append(f"{label}: {item.get('error') or 'could not use it'}")
        line = " ".join(parts)
    elif stage == "done":
        created = status.get("created") or []
        skipped = status.get("skipped") or []
        noun = "draft" if len(created) == 1 else "drafts"
        parts = [f"Created {len(created)} {noun}."]
        for item in skipped:
            if not isinstance(item, dict):
                continue
            label = item.get("file") or "Reel folder"
            parts.append(f"{label}: {item.get('error') or 'could not use it'}")
        line = " ".join(parts)
    else:
        line = ""
    return line


def progress_inner(status, line):
    ratio = progress_ratio(status)
    percent = int(round(max(0.0, min(1.0, ratio)) * 100))
    step = " ".join(str(status.get("step") or "").split())
    trail = []
    for item in status.get("log") or []:
        if isinstance(item, str) and item.strip():
            trail.append(" ".join(item.split()))
    if trail and step and trail[-1] == step:
        trail = trail[:-1]
    items = "".join(f"<li>{html.escape(item)}</li>" for item in trail[-PROGRESS_LOG_LIMIT:])
    log_html = f'<ol class="progress-log">{items}</ol>' if items else ""
    step_html = f'<p class="progress-step">{html.escape(step)}</p>' if step else ""
    text = html.escape(line)
    return (
        '<div class="warn">'
        f'<p class="progress-line">{text}</p>'
        f"{step_html}"
        f'<div class="progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" '
        f'aria-valuenow="{percent}" aria-valuetext="{text}">'
        f'<span style="width:{percent}%"></span></div>'
        f"{log_html}</div>"
    )


def prepare_banner(status):
    line = banner_line(status)
    if not line:
        return ""
    stage = str((status or {}).get("stage") or "")
    if stage in RUNNING_STAGES:
        return f'<div id="prepare-progress">{progress_inner(status, line)}</div>{PROGRESS_SCRIPT}'
    return f'<p class="warn">{html.escape(line)}</p>'


def planner_progress_payload(db):
    if auth.enabled() and selected_account_id(db) is None:
        return {"running": False}
    status = load_prepare_status(db)
    stage = str((status or {}).get("stage") or "")
    if stage not in RUNNING_STAGES:
        return {"running": False}
    line = banner_line(status)
    if not line:
        return {"running": True, "html": ""}
    return {"running": True, "html": progress_inner(status, line)}


def frame_forms(row):
    if row["status"] != "draft":
        return ""
    raw = row["frame_ms"] if "frame_ms" in row.keys() else ""
    parts = [part for part in (raw or "").split(",") if part.strip()]
    if len(parts) < 2:
        return ""
    buttons = []
    for index, _part in enumerate(parts):
        image = thumb_img(thumb_file(f"frame:{row['id']}:{index}") or "")
        label = image or str(index + 1)
        buttons.append(
            '<form method="post" action="/planner/settings">'
            '<input type="hidden" name="action" value="cover">'
            f'<input type="hidden" name="post_id" value="{int(row["id"])}">'
            f'<input type="hidden" name="frame" value="{index}">'
            f'<button type="submit" aria-label="Use frame {index + 1}">{label}</button>'
            "</form>"
        )
    return '<div class="frame-pick">' + "".join(buttons) + "</div>"


def prepare_intro(mode, music_mix=False):
    if not music_mix:
        return (
            "Takes the next videos in the reel folder that are not already drafted. "
            "Each reel keeps the audio it already has. "
            "Times use the saved posting slots. Drafts stay drafts."
        )
    if mode == "random":
        return (
            "Takes videos at random from the reel folder, skipping ones that already have a draft. "
            "Each one gets a random song from the music folder. "
            "Times use the saved posting slots. Drafts stay drafts."
        )
    if mode == "match":
        return (
            "Takes the next videos in the reel folder that are not already drafted. "
            "Gemma picks the song that fits each reel. If that model is not answering, a random song is used. "
            "Times use the saved posting slots. Drafts stay drafts."
        )
    return (
        "Takes the next videos in the reel folder that are not already drafted. "
        "A music folder mixes the next song. "
        "Times use the saved posting slots. Drafts stay drafts."
    )


def music_choice_html(mode):
    if mode not in {"order", "random", "match"}:
        mode = "order"
    options = (
        ("order", "Next song in order"),
        ("random", "Random from the folder"),
        ("match", "Best song for this reel"),
    )
    parts = []
    for value, label in options:
        checked = " checked" if value == mode else ""
        parts.append(
            f'<label><input type="radio" name="music_mode" value="{value}"{checked}> {html.escape(label)}</label>'
        )
    return '<div class="segment" role="radiogroup" aria-label="Song choice">' + "".join(parts) + "</div>"


def music_choice_hint(mode):
    if mode == "random":
        return "Prepare picks videos at random from the reel folder. Each one gets a random song from this folder."
    if mode == "match":
        return "Prepare takes the next videos in the reel folder. Gemma looks at the reel and picks the song that fits. If the model is not answering, a random song is used."
    return "Prepare takes the next song in this folder, in name order. Random picks a reel and a song from the folders. Best song asks gemma4, already on this computer, which song fits the reel."


def music_folder_hint(mode, music_dir, music_next, music_count, music_mix=False):
    if not music_mix:
        return '<p class="hint">Off. Reels keep the audio they already have. The song choice, folder, and volumes stay saved and are used when mixing is on.</p>'
    if not music_dir or int(music_count or 0) <= 0:
        return '<p class="hint">Add mp3, m4a, aac, or wav files, then save the folder.</p>'
    count = int(music_count)
    if mode == "random":
        return f'<p class="hint">{count} songs. Each reel gets a random one.</p>'
    if mode == "match":
        return f'<p class="hint">{count} songs. Gemma picks the one that fits the reel.</p>'
    return f'<p class="hint">Next song: {html.escape(music_next)}. {count} songs in the folder.</p>'


def qc_boxes(checks, disabled=False):
    chosen = checks or {}
    off = " disabled" if disabled else ""
    parts = []
    for key, label in QC_CHECKS:
        checked = " checked" if chosen.get(key, True) else ""
        parts.append(
            f'<label class="field"><input type="checkbox" name="{key}" value="1"{checked}{off}> {html.escape(label)}</label>'
        )
    return '<div class="qc-list">' + "".join(parts) + "</div>"


def prepare_network_picks(prepare_networks, has_instagram, has_youtube=False):
    """Checked networks for the next drafts. An explicit empty list stays empty."""
    if prepare_networks is None:
        picked = ["facebook", "instagram"] if has_instagram else ["facebook"]
    else:
        picked = [item for item in prepare_networks if item in {"facebook", "instagram", "youtube"}]
        if not has_instagram:
            picked = [item for item in picked if item != "instagram"]
        if not has_youtube:
            picked = [item for item in picked if item != "youtube"]
    facebook = " checked" if "facebook" in picked else ""
    instagram = " checked" if has_instagram and "instagram" in picked else ""
    instagram_off = "" if has_instagram else " disabled"
    youtube = ""
    hint = "New reels go to the networks checked here. Prepare saves this for this Page."
    if has_youtube:
        checked = " checked" if "youtube" in picked else ""
        youtube = f'<label><input type="checkbox" name="prepare_youtube" value="1"{checked}> YouTube</label>'
        hint += " YouTube uploads the video when its time arrives."
    return (
        f'<p class="hint">{html.escape(hint)}</p>'
        '<div class="net-picks">'
        f'<label><input type="checkbox" name="prepare_facebook" value="1"{facebook}> Facebook</label>'
        f'<label><input type="checkbox" name="prepare_instagram" value="1"{instagram}{instagram_off}> Instagram</label>'
        f"{youtube}"
        "</div>"
    )


def render_prepare_tools(caption_prompt, status, mode="order", caption_notice="", music_mix=False, checks=None, network="", prepare_networks=None, has_instagram=True, has_youtube=False):
    stage = str((status or {}).get("stage") or "")
    running = stage in {"fill", "prepare", "recheck"}
    boxes = qc_boxes(checks, disabled=running)
    if stage == "recheck":
        action = '<p class="hint">Checking the scheduled reels. The progress stays on this page until it finishes.</p>' + boxes
    elif running:
        action = '<p class="hint">Preparing the next drafts. The progress stays on this page until it finishes.</p>' + boxes
    else:
        action = f"""
        <form method="post" action="/planner/settings">
          <input type="hidden" name="next" value="/studio">
          {hidden_network(network)}
          {prepare_network_picks(prepare_networks, has_instagram, has_youtube)}
          <p class="hint">Checked checks run for this Page. Unchecked checks are skipped.</p>
          {boxes}
          <div class="segment">
            <label><input type="radio" name="count" value="7" checked> 7 reels</label>
            <label><input type="radio" name="count" value="14"> 14 reels</label>
          </div>
          <button type="submit" name="action" value="prepare">Prepare drafts</button>
          <button class="pill" type="submit" name="action" value="recheck">Check scheduled reels</button>
        </form>
        """
    prompt = html.escape(caption_prompt or "")
    notice = f'<p class="hint">{html.escape(caption_notice)}</p>' if caption_notice else ""
    return f"""
    <section class="panel accent">
      <h2>Prepare drafts</h2>
      <p class="hint">{html.escape(prepare_intro(mode, music_mix))}</p>
      {action}
    </section>
    <!-- tool-split -->
    <section class="panel">
      <h2>Caption prompt</h2>
      <p class="hint">This prompt tells Prepare what kind of caption to write. Leave it empty for a short Reel caption. The cover, spoken words, and liked hashtags are still included. It is saved for this Page and is not posted.</p>
      {notice}
      <form method="post" action="/planner/settings">
        <input type="hidden" name="action" value="caption_prompt">
        {hidden_network(network)}
        <label class="field">Prompt
          <textarea class="caption-prompt" name="caption_prompt" maxlength="800" placeholder="One short line, then a sentence about what is on screen. Sound like a text to a friend.">{prompt}</textarea>
        </label>
        <button class="pill" type="submit">Save prompt</button>
      </form>
      <form method="post" action="/planner/settings">
        <input type="hidden" name="action" value="caption_prompt">
        <input type="hidden" name="clear" value="1">
        {hidden_network(network)}
        <button class="quiet" type="submit">Clear prompt</button>
      </form>
    </section>
    """


def schedule_href(post_id=None, select_all=False, month=False, pick="", at="", use="", path="", notice="", network=""):
    parts = []
    if str(post_id or "").isdigit():
        parts.append(f"post={int(post_id)}")
    if select_all:
        parts.append("select=all")
    if month:
        parts.append("view=month")
    if notice in BROWSE_NOTICES:
        parts.append("notice=" + notice)
    if pick in {"reel", "music"}:
        parts.append("pick=" + pick)
    if at:
        parts.append("at=" + quote(str(at), safe="/"))
    if use in {"reel", "music"}:
        parts.append("use=" + use)
    if path:
        parts.append("path=" + quote(str(path), safe="/"))
    if network in NETWORK_CHOICES:
        parts.append("network=" + network)
    if not parts:
        return "/schedule"
    return "/schedule?" + "&".join(parts)


def render_browser(kind, listing, selected_id, select_all, month, saved_folder, network=""):
    if not listing:
        return ""
    current = listing["current"]
    saved = ""
    if saved_folder:
        root, _error = folder_inside_home(saved_folder)
        if root is not None:
            saved = str(root)
    rows = []
    if listing["parent"]:
        href = schedule_href(selected_id, select_all, month, pick=kind, at=listing["parent"], network=network)
        rows.append(f'<a href="{html.escape(href)}">Up</a>')
    for name, path in listing["folders"]:
        href = schedule_href(selected_id, select_all, month, pick=kind, at=path, network=network)
        rows.append(f'<a href="{html.escape(href)}">{html.escape(name)}</a>')
    file_rows = []
    same_folder = kind == "reel" and saved and current == saved
    for name in listing["files"]:
        if same_folder:
            file_rows.append(
                '<div class="reel-row"><span>'
                + html.escape(name)
                + '</span><form method="post" action="/planner/settings">'
                + '<input type="hidden" name="action" value="draft_reel">'
                + hidden_network(network)
                + f'<input type="hidden" name="filename" value="{html.escape(name)}">'
                + '<button class="pill" type="submit">Make draft</button></form></div>'
            )
        else:
            file_rows.append(f'<p class="hint">{html.escape(name)}</p>')
    use_href = schedule_href(selected_id, select_all, month, use=kind, path=current, network=network)
    close_href = schedule_href(selected_id, select_all, month, network=network)
    error = f'<p class="error">{html.escape(listing["error"])}</p>' if listing["error"] else ""
    empty = ""
    if not listing["folders"] and not listing["files"]:
        empty = '<p class="hint">This folder has no further folders or matching files.</p>'
    file_note = ""
    if kind == "reel" and listing["files"] and not same_folder:
        file_note = '<p class="hint">Save this folder to draft a video from it.</p>'
    elif kind == "music" and listing["files"]:
        file_note = '<p class="hint">These songs stay here. Save the folder when it is the one you want.</p>'
    return f"""
    <div class="browser">
      <p class="hint">Choose a folder inside your home directory. Use this folder fills the box. Save folder or Save music stores it.</p>
      {error}
      <p class="browser-path">{html.escape(current)}</p>
      {''.join(rows)}
      {empty}
      {file_note}
      {''.join(file_rows)}
      <div class="draft-tools">
        <a class="pill" href="{html.escape(use_href)}">Use this folder</a>
        <a class="pill" href="{html.escape(close_href)}">Close</a>
      </div>
    </div>
    """


def planner_monday(now=None):
    now = now or datetime.now(IST)
    return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


NOT_READY_MARKS = (
    "could not",
    "left as it is",
    "may not match",
    "no video",
    "missing",
    "not checked",
)


def draft_is_ready(row):
    try:
        keys = row.keys()
    except AttributeError:
        return False
    if "status" not in keys or row["status"] != "draft":
        return False
    hook = row["hook"] if "hook" in keys else ""
    caption = row["caption"] if "caption" in keys else ""
    if not (hook or "").strip() and not (caption or "").strip():
        return False
    note = ((row["prepare_note"] if "prepare_note" in keys else "") or "").lower()
    return not any(mark in note for mark in NOT_READY_MARKS)


def draft_network_controls(row, has_instagram, month=False, network="", form_id=None, has_youtube=False):
    """Network checks for one draft. The form stays outside the queue form."""
    if row["status"] != "draft":
        return "", ""
    post_id = int(row["id"])
    form_id = form_id or f"networks-{post_id}"
    names = [item for item in (row["networks"] or "").split(",") if item]
    view = '<input type="hidden" name="view" value="month">' if month else ""
    view += hidden_network(network)
    facebook = " checked" if "facebook" in names else ""
    instagram = " checked" if has_instagram and "instagram" in names else ""
    instagram_off = "" if has_instagram else " disabled"
    youtube = ""
    if has_youtube:
        checked = " checked" if "youtube" in names else ""
        youtube = f'<label><input type="checkbox" name="youtube" value="1" form="{form_id}"{checked}> YouTube</label>'
    picks = (
        '<div class="net-picks">'
        f'<label><input type="checkbox" name="facebook" value="1" form="{form_id}"{facebook}> Facebook</label>'
        f'<label><input type="checkbox" name="instagram" value="1" form="{form_id}"{instagram}{instagram_off}> Instagram</label>'
        f"{youtube}"
        f'<button class="quiet" type="submit" form="{form_id}">Save</button>'
        "</div>"
    )
    form = (
        f'<form id="{form_id}" method="post" action="/planner/settings">'
        f'<input type="hidden" name="action" value="networks">{view}'
        f'<input type="hidden" name="post_id" value="{post_id}"></form>'
    )
    return picks, form


DRAFT_FILTER_SCRIPT = """<script data-poll="draft-filter">
(function () {
  var box = document.getElementById("draft-filter");
  var only = document.getElementById("draft-unscheduled");
  function paint() {
    var needle = (box.value || "").toLowerCase();
    var cards = document.querySelectorAll(".draft-card[data-post]");
    for (var i = 0; i < cards.length; i++) {
      var text = cards[i].getAttribute("data-search") || "";
      var scheduled = cards[i].getAttribute("data-scheduled") === "1";
      var hide = (needle && text.indexOf(needle) === -1) || (only.checked && scheduled);
      cards[i].classList.toggle("hide", hide);
      var row = cards[i].closest(".check-row");
      if (row) row.classList.toggle("hide", hide);
    }
  }
  box.addEventListener("input", paint);
  only.addEventListener("change", paint);
})();
</script>"""


def render_draft_strip(drafts, running, select_all=False, selected_id=None, month=False, network="", has_instagram=True, has_youtube=False):
    cards = []
    delete_forms = []
    network_forms = []
    unscheduled = 0
    for post in drafts:
        row = post["row"]
        scheduled = draft_is_scheduled(row)
        if not scheduled:
            unscheduled += 1
        music = row["audio_label"] if "audio_label" in row.keys() else ""
        hook = row["hook"] if "hook" in row.keys() else ""
        caption = clip(hook, 60) or clip(row["caption"], 60) or clip(music, 60) or row["media_kind"] or "Draft"
        when = format_ist(row["publish_at"]) if draft_is_scheduled(row) else ""
        song = clip(music.split("·")[0], 40) if music else ""
        bits = ""
        if when:
            bits += f'<span class="muted">{html.escape(when)}</span>'
        if song:
            bits += f'<span class="hint">{html.escape(song)}</span>'
        checked = " checked" if select_all else ""
        post_id = int(row["id"])
        delete = ""
        view_field = '<input type="hidden" name="view" value="month">' if month else ""
        net_field = hidden_network(network)
        if not running:
            delete = f'<button class="danger card-delete" type="submit" form="delete-draft-{post_id}">Delete</button>'
            delete_forms.append(
                f'<form id="delete-draft-{post_id}" method="post" action="/planner/settings">'
                f'<input type="hidden" name="action" value="delete">{view_field}{net_field}'
                f'<input type="hidden" name="post_id" value="{post_id}"></form>'
            )
        ready = '<span class="status published">Ready</span>' if draft_is_ready(row) else ""
        names = [item for item in (row["networks"] or "").split(",") if item]
        ask = comment_ask_text(row)
        if ask and "instagram" in names:
            bits += f'<span class="hint">{html.escape(clip(ask, 80))}</span>'
        picks, network_form = draft_network_controls(row, has_instagram, month, network, has_youtube=has_youtube)
        if network_form:
            network_forms.append(network_form)
        search_text = " ".join(
            str(part or "")
            for part in (
                row["hook"] if "hook" in row.keys() else "",
                row["caption"], row["tags"] if "tags" in row.keys() else "",
                row["media_kind"] if "media_kind" in row.keys() else "",
            )
        )
        cards.append(
            '<div class="check-row">'
            f'<input type="checkbox" name="post_id" value="{post_id}"{checked} aria-label="Select draft {html.escape(caption, quote=True)}">'
            f'<div class="draft-card" draggable="true" data-post="{post_id}" '
            f'data-scheduled="{"1" if scheduled else "0"}" '
            f'data-search="{html.escape(search_text.casefold(), quote=True)}">'
            f'<a class="idea-card" href="{schedule_href(post_id, select_all, month, network=network)}">{plan_thumb(post)}'
            f'<span class="status draft">Draft</span>{ready}{audience_marks(row)}<strong>{html.escape(caption)}</strong>{bits}</a>{picks}{delete}</div>'
            "</div>"
        )
    inner = "".join(cards) if cards else '<p class="hint">No drafts yet. Save a draft from Create post, or prepare the next reels.</p>'
    tools = ""
    if cards:
        chosen = "pill on" if select_all else "pill"
        tools = (
            '<div class="draft-tools">'
            f'<a class="{chosen}" href="{schedule_href(selected_id, True, month, network=network)}">Select all</a>'
            f'<a class="pill" href="{schedule_href(selected_id, False, month, network=network)}">Clear selection</a>'
            "</div>"
        )
    if running:
        button = '<p class="hint">A prepare is running. Queue stays off until it finishes.</p>'
    else:
        button = (
            '<div class="draft-actions">'
            '<button type="submit" name="action" value="queue">Queue checked drafts</button>'
            '<details class="mini-menu"><summary class="pill">Trial</summary>'
            '<div class="mini-menu-body">'
            '<button class="pill" type="submit" name="action" value="trial_keep">Trial, keep it</button>'
            '<button class="pill" type="submit" name="action" value="trial_share">Trial, share if it does well</button>'
            '<button class="pill" type="submit" name="action" value="trial_clear">Not a trial</button>'
            "</div></details>"
            '<details class="mini-menu"><summary class="pill">Comment ask</summary>'
            '<div class="mini-menu-body">'
            '<button class="pill" type="submit" name="action" value="ask_on">Ask for a comment</button>'
            '<button class="pill" type="submit" name="action" value="ask_off">Don\'t ask</button>'
            "</div></details>"
            '<button class="danger" type="submit" name="action" value="delete">Delete checked drafts</button>'
            "</div>"
        )
    filter_bar = ""
    filter_script = ""
    if cards:
        filter_bar = (
            '<div class="draft-filter">'
            '<input type="search" id="draft-filter" placeholder="Filter drafts" aria-label="Filter drafts">'
            '<label class="hint"><input type="checkbox" id="draft-unscheduled"> Unscheduled only</label>'
            f'<span class="hint">{unscheduled} unscheduled · drag a card onto a day</span>'
            "</div>"
        )
    filter_script = DRAFT_FILTER_SCRIPT if cards else ""

    return f"""
    {tools}
    {filter_bar}
    <form method="post" action="/planner/settings">
      {'<input type="hidden" name="view" value="month">' if month else ''}
      {hidden_network(network)}
      <div class="idea-strip">{inner}</div>
      <details class="field-help"><summary>How drafts and trials work</summary>
        <p class="hint">Checked drafts are queued, deleted, or marked. A trial is shown to people who do not follow you. Keep it until you share it in the app, or let Instagram share it if it does well. A trial has to be a new video. Facebook still publishes a normal Reel. An Instagram Reel also goes out as a Story when the video is 3 to 60 seconds and 100 MB or smaller. A trial Reel does not. Ask for a comment turns the Instagram caption into a prompt. Prepare writes one short question onto that caption. A past time still has to be moved forward before it can be queued.</p>
      </details>
      {button}
    </form>
    {"".join(delete_forms)}
    {"".join(network_forms)}
    {filter_script}
    """


DRAG_SCRIPT = """<script data-poll="drag">
(function () {
  var card = null;
  function clearDays() {
    var marked = document.querySelectorAll(".day.drop");
    for (var i = 0; i < marked.length; i++) marked[i].classList.remove("drop");
  }
  document.addEventListener("dragstart", function (event) {
    var node = event.target.closest ? event.target.closest("[data-post]") : null;
    if (!node) return;
    card = node;
    event.dataTransfer.setData("text/plain", node.getAttribute("data-post") || "");
    event.dataTransfer.effectAllowed = "move";
    node.classList.add("dragging");
  });
  document.addEventListener("dragend", function () {
    if (card) card.classList.remove("dragging");
    card = null;
    clearDays();
  });
  document.addEventListener("dragover", function (event) {
    var day = event.target.closest ? event.target.closest("[data-day]") : null;
    if (!day || !card) return;
    event.preventDefault();
    clearDays();
    day.classList.add("drop");
  });
  document.addEventListener("drop", function (event) {
    var day = event.target.closest ? event.target.closest("[data-day]") : null;
    if (!day || !card) return;
    event.preventDefault();
    var form = document.createElement("form");
    form.method = "post";
    form.action = "/planner/settings";
    function field(name, value) {
      var input = document.createElement("input");
      input.type = "hidden";
      input.name = name;
      input.value = value;
      form.appendChild(input);
    }
    field("action", "move");
    field("post_id", card.getAttribute("data-post") || "");
    field("day", day.getAttribute("data-day") || "");
    if (location.search.indexOf("view=month") !== -1) field("view", "month");
    var bits = location.search.split("&");
    for (var n = 0; n < bits.length; n++) {
      var bit = bits[n].charAt(0) === "?" ? bits[n].slice(1) : bits[n];
      if (bit.indexOf("network=") === 0) {
        var chosen = bit.slice(8);
        if (chosen === "all" || chosen === "instagram" || chosen === "facebook" || chosen === "youtube" || chosen === "threads") field("network", chosen);
      }
    }
    document.body.appendChild(form);
    form.submit();
  });
})();
</script>"""


def network_badges(row):
    names = [item for item in (row["networks"] or "").split(",") if item]
    bits = []
    for name in ("instagram", "facebook", "youtube"):
        if name in names:
            bits.append(platform_badge(name))
    return "".join(bits)


def campaign_badge(row):
    if "campaign_name" not in row.keys() or not row["campaign_name"]:
        return ""
    color = row["campaign_color"] if "campaign_color" in row.keys() else "#7C6CF0"
    return (
        f'<span class="campaign-badge" style="--campaign:{html.escape(color or "#7C6CF0", quote=True)}">'
        f'{html.escape(row["campaign_name"])}</span>'
    )


def render_campaign_panel(campaigns, selected="", view="", day="", network=""):
    options = ['<option value="">All campaigns</option>']
    for item in campaigns or []:
        options.append(
            f'<option value="{int(item["id"])}"{" selected" if str(item["id"]) == str(selected) else ""}>'
            f'{html.escape(item["name"])}</option>'
        )
    hidden = f'<input type="hidden" name="view" value="{html.escape(view, quote=True)}">' if view else ""
    if day:
        hidden += f'<input type="hidden" name="day" value="{html.escape(day, quote=True)}">'
    if network:
        hidden += f'<input type="hidden" name="network" value="{html.escape(network, quote=True)}">'
    rows = "".join(
        f'<li><span class="campaign-badge" style="--campaign:{html.escape(item["color"] or "#7C6CF0", quote=True)}">'
        f'{html.escape(item["name"])}</span> '
        f'<span class="hint">{html.escape(item["start_date"] or "")}'
        f'{" – " + html.escape(item["end_date"]) if item["end_date"] else ""}</span> '
        f'<form class="inline" method="post" action="/campaigns">'
        f'<input type="hidden" name="action" value="delete">'
        f'<input type="hidden" name="campaign_id" value="{int(item["id"])}">'
        f'<button class="danger" type="submit">Delete</button></form></li>'
        for item in campaigns or []
    )
    return f"""
      <h2>Campaigns</h2>
      <form method="get" action="/schedule">
        {hidden}
        <label class="field">Filter
          <select name="campaign">{''.join(options)}</select>
        </label>
        <button class="pill" type="submit">Filter</button>
        <a class="pill" href="/schedule">Clear</a>
      </form>
      <ul class="campaign-list">{rows or '<li class="hint">No campaigns yet.</li>'}</ul>
      <form method="post" action="/campaigns">
        <input type="hidden" name="action" value="create">
        <label class="field">Name<input type="text" name="name" maxlength="80" required></label>
        <label class="field">Colour<input type="color" name="color" value="#7C6CF0"></label>
        <div class="tool-row">
          <label class="field">Start<input type="date" name="start_date"></label>
          <label class="field">End<input type="date" name="end_date"></label>
        </div>
        <button class="pill" type="submit">Create campaign</button>
      </form>
    """


def post_on_network(post, network):
    if network not in {"instagram", "facebook", "youtube", "threads"}:
        return True
    names = [item for item in (post["row"]["networks"] or "").split(",") if item]
    return network in names


def render_week(posts, good_weekdays=None, select_all=False, weeks=1, network=""):
    now = datetime.now(IST)
    start = planner_monday(now)
    weeks = 4 if weeks == 4 else 1
    month = weeks == 4
    good_weekdays = good_weekdays or set()
    rows = []
    for week_index in range(weeks):
        columns = []
        week_start = start + timedelta(days=7 * week_index)
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            classes = "day"
            if day.date() == now.date():
                classes += " today"
            elif day.date() < now.date():
                classes += " past"
            if day.weekday() in good_weekdays:
                classes += " good"
            cards = []
            for post in posts:
                status = post["row"]["status"]
                if status == "cancelled":
                    continue
                if status == "draft" and not draft_is_scheduled(post["row"]):
                    continue
                parsed = parse_iso(post["row"]["publish_at"])
                if parsed is None:
                    continue
                moment = parsed.astimezone(IST)
                if moment.date() != day.date():
                    continue
                music = post["row"]["audio_label"] if "audio_label" in post["row"].keys() else ""
                song = clip(music.split("·")[0], 28) if music else ""
                hook = post["row"]["hook"] if "hook" in post["row"].keys() else ""
                title = clip(hook, 42) or clip(post["row"]["caption"], 42) or song or post["row"]["media_kind"] or "Post"
                thumb = plan_thumb(post)
                song_html = f'<span class="wc-song">{html.escape(song)}</span>' if song else ""
                safe_status = status if status in {"draft", "queued", "retrying", "publishing", "published", "failed"} else "queued"
                state = f'<span class="status {safe_status}">{html.escape(safe_status)}</span>'
                label = (
                    f'{thumb}'
                    f'<span class="wc-top"><span class="wc-time">{html.escape(moment.strftime("%H:%M"))}</span>{network_badges(post["row"])}</span>'
                    f'<span class="wc-state">{state}{campaign_badge(post["row"])}</span>'
                    f'<strong>{html.escape(title)}</strong>{song_html}{audience_marks(post["row"])}'
                )
                drag = ""
                if status in {"draft", "queued"}:
                    drag = f' draggable="true" data-post="{int(post["row"]["id"])}"'
                retry = ""
                if status == "failed":
                    view = '<input type="hidden" name="view" value="month">' if month else ""
                    retry = (
                        '<form method="post" action="/posts/action">'
                        f'<input type="hidden" name="post_id" value="{int(post["row"]["id"])}">'
                        f'{view}{hidden_network(network)}<input type="hidden" name="action" value="retry">'
                        '<button type="submit">Retry</button></form>'
                    )
                cards.append(
                    f'<div class="week-card {safe_status} {post["accent"]}"{drag}>'
                    f'<a class="week-link" href="{schedule_href(post["row"]["id"], select_all, month, network=network)}">{label}</a>'
                    f'{retry}</div>'
                )
            day_name = f'{day.strftime("%a").upper()} <b>{day.strftime("%d")}</b>'
            if network in {"youtube", "threads"}:
                day_head = f'<span>{day_name}</span>'
            else:
                day_head = f'<a href="/compose?day={day.date().isoformat()}">{day_name}</a>'
            month_label = f'<span class="day-month">{html.escape(day.strftime("%b"))}</span>' if month and offset == 0 else ""
            today_mark = '<span class="today-mark">Today</span>' if day.date() == now.date() else ""
            columns.append(
                f'<div class="{classes}" data-day="{day.date().isoformat()}"><div class="day-name">{day_head}{month_label}{today_mark}</div>{"".join(cards)}</div>'
            )
        rows.append('<div class="week">' + "".join(columns) + "</div>")
    if month:
        return '<div class="week-scroll"><div class="month">' + "".join(rows) + "</div></div>"
    return '<div class="week-scroll">' + rows[0] + "</div>"


def calendar_visible(post):
    status = post["row"]["status"]
    if status == "cancelled":
        return False
    if status == "draft" and not draft_is_scheduled(post["row"]):
        return False
    return True


def calendar_moment(post):
    return parse_iso(post["row"]["publish_at"])


def render_day(posts, day, network=""):
    now = datetime.now(IST)
    try:
        chosen = datetime.strptime(str(day or ""), "%Y-%m-%d").date()
    except ValueError:
        chosen = now.date()
    cards = []
    for post in posts:
        if not calendar_visible(post):
            continue
        moment = calendar_moment(post)
        if moment is None or moment.astimezone(IST).date() != chosen:
            continue
        row = post["row"]
        title = clip(row["hook"] or row["caption"] or row["media_kind"] or "Post", 80)
        cards.append(
            '<article class="day-card">'
            f'<span class="status {html.escape(row["status"])}">{html.escape(row["status"])}</span>'
            f'<span class="mini">{html.escape(moment.astimezone(IST).strftime("%H:%M"))} IST</span>'
            f'{network_badges(row)} {campaign_badge(row)}'
            f'<p><a href="{schedule_href(row["id"], network=network)}">{html.escape(title)}</a></p>'
            "</article>"
        )
    label = chosen.strftime("%A, %d %b %Y")
    return f"""
    <div class="week-scroll"><div class="week week-single">
      <div class="day day-full" data-day="{chosen.isoformat()}">
        <div class="day-name">{html.escape(label)}{' <span class="today-mark">Today</span>' if chosen == now.date() else ''}</div>
        {''.join(cards) if cards else '<p class="hint">Nothing on this day.</p>'}
      </div>
    </div></div>
    """


def render_list(posts, days=30, network=""):
    now = datetime.now(IST)
    end = now + timedelta(days=max(1, int(days or 30)))
    rows = []
    for post in posts:
        if not calendar_visible(post):
            continue
        moment = calendar_moment(post)
        if moment is None:
            continue
        local = moment.astimezone(IST)
        if local < now - timedelta(minutes=1) or local > end:
            continue
        row = post["row"]
        title = clip(row["hook"] or row["caption"] or row["media_kind"] or "Post", 80)
        rows.append((local, row, title))
    rows.sort(key=lambda item: (item[0], int(item[1]["id"])))
    lines = "".join(
        f'<tr><td>{html.escape(local.strftime("%d %b, %H:%M"))}</td>'
        f'<td><span class="status {html.escape(row["status"])}">{html.escape(row["status"])}</span></td>'
        f'<td>{network_badges(row)} {campaign_badge(row)}</td>'
        f'<td><a href="{schedule_href(row["id"], network=network)}">{html.escape(title)}</a></td></tr>'
        for local, row, title in rows
    )
    return f"""
    <section class="panel">
      <h2>Upcoming</h2>
      <p class="hint">Next {int(days)} days. India time.</p>
      <table class="table"><thead><tr><th>When</th><th>Status</th><th>Networks</th><th>Post</th></tr></thead>
      <tbody>{lines if lines else '<tr><td colspan="4">Nothing in this range.</td></tr>'}</tbody></table>
    </section>
    """


def result_bits(post):
    bits = []
    for item in post["siblings"]:
        network = item["network"]
        label_network = network
        if network == "instagram_story":
            label_network = "Instagram story"
        status = item["delivery_status"] or ""
        shown_status = "retrying" if status == "retry" else status
        label = " ".join(part for part in (label_network, shown_status) if part)
        if item["delivery_error"]:
            label += f": {item['delivery_error']}"
        next_at = item["next_attempt_at"] if "next_attempt_at" in item.keys() else None
        if status == "retry" and next_at:
            label += f" · next {format_ist(next_at)}"
        counts = []
        likes = item["likes"] if "likes" in item.keys() else None
        comments = item["comments"] if "comments" in item.keys() else None
        if likes is not None:
            counts.append(f"{int(likes)} like" + ("" if int(likes) == 1 else "s"))
        if comments is not None:
            counts.append(f"{int(comments)} comment" + ("" if int(comments) == 1 else "s"))
        if counts:
            label += " · " + ", ".join(counts)
        if label:
            bits.append(f'<span class="mini">{html.escape(label)}</span>')
    return "".join(bits)


def publish_overall_note(post):
    """Explain a mixed result: one network went out, another did not."""
    active = [item for item in post["siblings"] if item["network"] in {"facebook", "instagram", "youtube"}]
    statuses = {item["network"]: item["delivery_status"] for item in active}
    published = [name for name, status in statuses.items() if status == "published"]
    failed = [name for name, status in statuses.items() if status == "failed"]
    retrying = [name for name, status in statuses.items() if status == "retry"]
    if published and (failed or retrying):
        left = failed + retrying
        return (
            '<p class="warn">Partially published: '
            + html.escape(", ".join(published))
            + " went out; "
            + html.escape(", ".join(left))
            + " did not.</p>"
        )
    if retrying:
        return '<p class="warn">Retrying ' + html.escape(", ".join(retrying)) + " automatically.</p>"
    return ""


def network_retry_forms(post, month=False, network=""):
    row = post["row"]
    forms = []
    view = '<input type="hidden" name="view" value="month">' if month else ""
    view += hidden_network(network)
    for item in post["siblings"]:
        name = item["network"]
        if name not in {"facebook", "instagram", "youtube", "instagram_story"}:
            continue
        if item["delivery_status"] not in {"failed", "retry"}:
            continue
        label = "Retry Instagram story" if name == "instagram_story" else f"Retry {NETWORK_LABELS.get(name, name)}"
        forms.append(
            '<form class="inline" method="post" action="/posts/action">'
            f'<input type="hidden" name="post_id" value="{int(row["id"])}">'
            f'{view}<input type="hidden" name="action" value="retry">'
            f'<input type="hidden" name="delivery_network" value="{html.escape(name)}">'
            f'<button type="submit">{html.escape(label)}</button></form>'
        )
    return "".join(forms)


def post_actions(row, month=False, network=""):
    actions = []
    view = '<input type="hidden" name="view" value="month">' if month else ""
    view += hidden_network(network)
    if row["status"] == "draft":
        actions.append(f'<a class="pill" href="/compose?id={row["id"]}">Edit</a>')
        actions.append(
            f'<form class="inline" method="post" action="/planner/settings"><input type="hidden" name="action" value="delete">{view}<input type="hidden" name="post_id" value="{int(row["id"])}"><button class="danger" type="submit">Delete</button></form>'
        )
    elif row["status"] == "queued":
        actions.append(f'<a class="pill" href="/compose?id={row["id"]}">Edit</a>')
        actions.append(
            f'<form class="inline" method="post" action="/posts/action"><input type="hidden" name="post_id" value="{row["id"]}">{view}<input type="hidden" name="action" value="cancel"><button class="danger" type="submit">Discard</button></form>'
        )
    if row["status"] == "failed":
        actions.append(
            f'<form class="inline" method="post" action="/posts/action"><input type="hidden" name="post_id" value="{row["id"]}">{view}<input type="hidden" name="action" value="retry"><button type="submit">Retry</button></form>'
        )
    actions.append(
        f'<form class="inline" method="post" action="/posts/action"><input type="hidden" name="post_id" value="{row["id"]}">{view}<input type="hidden" name="action" value="duplicate"><button class="quiet" type="submit">Duplicate</button></form>'
    )
    return "".join(actions)


def week_mix(posts, weeks=1):
    start = planner_monday().date()
    end = start + timedelta(days=28 if weeks == 4 else 7)
    counts = {}
    for post in posts:
        if post["row"]["status"] == "cancelled":
            continue
        moment = parse_iso(post["row"]["publish_at"]).astimezone(IST).date()
        if not start <= moment < end:
            continue
        for tag in (post["row"]["tags"] or "").split(","):
            if tag:
                counts[tag] = counts.get(tag, 0) + 1
    return counts


def render_side_panel(posts, selected_id, month=False, network="", has_instagram=True, has_youtube=False, campaigns=None):
    chosen = next((post for post in posts if str(post["row"]["id"]) == str(selected_id)), None)
    if chosen is None:
        return ""
    row = chosen["row"]
    when = display_when(row)
    tags = " ".join(f"#{html.escape(tag)}" for tag in (row["tags"] or "").split(",") if tag)
    music = row["audio_label"] if "audio_label" in row.keys() else ""
    music_line = f'<p class="hint">Music: {html.escape(music)}</p>' if music else ""
    hook = row["hook"] if "hook" in row.keys() else ""
    hook_line = f"<strong>{html.escape(hook)}</strong>" if hook else ""
    note = row["prepare_note"] if "prepare_note" in row.keys() else ""
    note_line = f'<p class="hint">{html.escape(note)}</p>' if note else ""
    audience = trial_note(row)
    audience_line = f'<p class="hint">{html.escape(audience)}</p>' if audience else ""
    names = [item for item in (row["networks"] or "").split(",") if item]
    ask = comment_ask_text(row)
    ask_line = f'<p class="hint">{html.escape(ask)}</p>' if ask and "instagram" in names else ""
    caption = html.escape(row["caption"] or row["media_kind"] or "Attachment")
    picks, network_form = draft_network_controls(
        row, has_instagram, month, network, form_id=f"networks-side-{int(row['id'])}", has_youtube=has_youtube,
    )
    return f"""
    <aside class="panel side-panel">
      <div class="plan-main">
        <span class="status {html.escape(row["status"])}">{html.escape(row["status"])}</span>
        {('<span class="status published">Ready</span>' if draft_is_ready(row) else '')}
        {network_badges(row)}
        {audience_marks(row)}
        <span class="muted">{html.escape(when)}</span>
      </div>
      {plan_thumb(chosen, large=True)}
      {frame_forms(row)}
      {hook_line}
      <strong>{caption}</strong>
      {audience_line}
      {ask_line}
      <p class="mix">{result_bits(chosen)}</p>
      {publish_overall_note(chosen)}
      {music_line}
      {note_line}
      <p class="hint">{tags}</p>
      {picks}
      <form method="post" action="/campaigns">
        <input type="hidden" name="action" value="assign">
        <input type="hidden" name="post_id" value="{int(row["id"])}">
        <label class="field">Campaign
          <select name="campaign_id">
            <option value="">No campaign</option>
            {''.join(f'<option value="{int(item["id"])}"{" selected" if str(item["id"]) == str(row_value(row, "campaign_id", "")) else ""}>{html.escape(item["name"])}</option>' for item in campaigns or [])}
          </select>
        </label>
        <button class="pill" type="submit">Save campaign</button>
      </form>
      <div class="plan-actions">{network_retry_forms(chosen, month, network)}{post_actions(row, month, network)}</div>
      {network_form}
    </aside>
    """


def tool_fold(title, inner, opened=False):
    flag = " open" if opened else ""
    return f'<details class="tool-fold"{flag}><summary>{html.escape(title)}</summary>{inner}</details>'


def planner_is_limited(network, has_youtube=False):
    """Threads stays closed. YouTube opens only when a matching channel is on."""
    return network == "threads" or (network == "youtube" and not has_youtube)


def file_sha256(data):
    return hashlib.sha256(data or b"").hexdigest()


def library_assets(db, workspace_id, query="", kind="all", account_id=None):
    assets = []
    sql = """
        SELECT media_file.*,
               (SELECT COUNT(*) FROM post WHERE post.media_path = media_file.name) AS post_count
        FROM media_file
        WHERE media_file.workspace_id = ?
    """
    values = [int(workspace_id)]
    if account_id is not None:
        sql += " AND media_file.account_id = ?"
        values.append(int(account_id))
    sql += " ORDER BY media_file.created_at DESC, media_file.name"
    rows = db.execute(sql, tuple(values)).fetchall()
    needle = " ".join(str(query or "").split()).casefold()
    for row in rows:
        name = row["name"]
        path = MEDIA_DIR / name
        if not path.is_file():
            continue
        media_kind = row["kind"] or media_kind_for(name) or "file"
        if kind != "all" and media_kind != kind:
            continue
        tags = row["tags"] or ""
        if needle and needle not in name.casefold() and needle not in tags.casefold():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        created = row["created_at"] or datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        assets.append({
            "name": name,
            "kind": media_kind,
            "size": int(row["size"] or stat.st_size),
            "tags": tags,
            "sha256": row["sha256"] or "",
            "created_at": created,
            "post_count": int(row["post_count"] or 0),
            "width": int(row["width"]) if row["width"] else None,
            "height": int(row["height"]) if row["height"] else None,
            "duration_ms": int(row["duration_ms"]) if row["duration_ms"] else None,
            "thumb": file_thumb(name, large=True),
        })
    return assets[:200]


def size_label(value):
    try:
        value = int(value or 0)
    except (TypeError, ValueError):
        value = 0
    if value >= 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024 * 1024):.1f} GB"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value} B"


def render_library(assets, query="", kind="all", notice=""):
    cards = []
    for item in assets:
        tags = " ".join("#" + tag for tag in clean_tags(item["tags"]))
        cards.append(
            '<article class="media-card">'
            + (item["thumb"] or '<div class="media-missing">No preview</div>')
            + f'<div class="meta"><strong class="name">{html.escape(item["name"])}</strong>'
            + f'<span class="mini">{html.escape(item["kind"])} · {html.escape(size_label(item["size"]))} · {item["post_count"]} post'
            + ("" if item["post_count"] == 1 else "s")
            + (f' · {item["width"]}×{item["height"]}' if item["width"] and item["height"] else "")
            + (f' · {item["duration_ms"] / 1000:.1f}s' if item["duration_ms"] else "")
            + "</span>"
            + (f'<span class="mini">{html.escape(tags)}</span>' if tags else "")
            + '</div>'
            + f'<form class="media-tags" method="post" action="/library/tag"><input type="hidden" name="name" value="{html.escape(item["name"], quote=True)}">'
            + f'<input type="text" name="tags" aria-label="Tags for {html.escape(item["name"], quote=True)}" value="{html.escape(item["tags"], quote=True)}" placeholder="tags">'
            + f'<button type="submit" aria-label="Save tags for {html.escape(item["name"], quote=True)}">Save</button></form>'
            + f'<form class="media-delete" method="post" action="/library/delete"><input type="hidden" name="name" value="{html.escape(item["name"], quote=True)}">'
            + f'<button type="submit" class="danger" aria-label="Delete {html.escape(item["name"], quote=True)}">Delete</button></form></article>'
        )
    filters = "".join(
        f'<a class="{"on" if value == kind else ""}" href="/library?q={quote(query or "")}&amp;kind={value}">{label}</a>'
        for value, label in (("all", "All"), ("image", "Images"), ("video", "Videos"))
    )
    body = f"""
    <div class="page-head"><div><h1>Media library</h1>
      <p class="sub">Files stay on this computer. Originals are never overwritten. Every file belongs to this workspace.</p></div>
      <div class="head-actions">
        <details class="upload-drawer">
          <summary class="btn btn-primary">Upload media</summary>
          <div class="upload-drawer-body">
            <h2>Upload media</h2>
            <form method="post" action="/library/upload" enctype="multipart/form-data">
              <div class="upload-drop">
                <label class="field">Files
                  <input type="file" name="media" accept=".jpg,.jpeg,.png,.webp,.mp4,.mov,.m4v" multiple required>
                </label>
                <p class="hint">JPG, PNG, WebP, MP4, or MOV up to 100 MB. Duplicates are skipped by content hash.</p>
              </div>
              <label class="field">Tags
                <input type="text" name="tags" placeholder="product, launch">
              </label>
              <p><button type="submit">Upload</button></p>
            </form>
          </div>
        </details>
      </div>
    </div>
    {f'<section class="panel"><p class="hint">{html.escape(notice)}</p></section>' if notice else ''}
    <section class="panel">
      <div class="row" style="justify-content:space-between; margin-bottom:10px">
        <form method="get" action="/library" class="row" style="flex:1; max-width:420px">
          <input type="search" name="q" aria-label="Search media by name or tag" value="{html.escape(query, quote=True)}" placeholder="Search names or tags">
          <button type="submit">Search</button>
        </form>
        <span class="mini">{len(assets)} files</span>
      </div>
      <div class="queue-filters">{filters}</div>
      <div class="media-grid">{''.join(cards) if cards else '<p class="hint">No media in this view.</p>'}</div>
    </section>
    """
    return page_shell("Library", body)


def audit_entries(db, workspace_id, action="", query="", limit=200):
    sql = (
        "SELECT audit_log.*, user.email AS actor_email "
        "FROM audit_log LEFT JOIN user ON user.id = audit_log.user_id "
        "WHERE audit_log.workspace_id = ?"
    )
    params = [int(workspace_id)]
    if action:
        sql += " AND audit_log.action = ?"
        params.append(action)
    needle = " ".join(str(query or "").split())
    if needle:
        sql += (
            " AND (audit_log.action LIKE ? OR audit_log.target LIKE ? "
            "OR audit_log.detail LIKE ? OR user.email LIKE ?)"
        )
        like = "%" + needle + "%"
        params.extend([like, like, like, like])
    sql += " ORDER BY audit_log.id DESC LIMIT ?"
    params.append(max(1, min(int(limit or 200), 500)))
    return db.execute(sql, params).fetchall()


AUDIT_ACTION_LABELS = {
    "publish_success": "Post published",
    "publish_retry": "Publish retrying",
    "publish_failed": "Publish failed",
    "publish_blocked": "Publish blocked",
    "publish_recovered": "Publish recovered",
    "publish_uncertain": "Publish uncertain",
    "post_save": "Draft saved",
    "post_queue": "Post queued",
    "post_cancel": "Post cancelled",
    "post_cancel_network": "Destination cancelled",
    "post_retry": "Post retried",
    "post_duplicate": "Post duplicated",
    "plan_change": "Plan changed",
    "brand_source_add": "Brand source added",
    "brand_source_delete": "Brand source deleted",
    "brand_update": "Brand profile updated",
    "comment_reply_suggest": "Reply suggested",
    "comment_reply_edit": "Reply edited",
    "workspace_update": "Workspace updated",
    "workspace_create": "Workspace created",
    "workspace_switch": "Workspace switched",
    "member_add": "Member added",
    "member_role": "Member role changed",
    "member_remove": "Member removed",
    "campaign_create": "Campaign created",
    "campaign_delete": "Campaign deleted",
    "campaign_assign": "Campaign changed",
    "approval_submit": "Approval requested",
    "approval_approve": "Approval approved",
    "approval_changes": "Changes requested",
    "approval_reject": "Approval rejected",
    "connection_on": "Connection turned on",
    "connection_off": "Connection turned off",
    "connection_use": "Connection opened",
    "register": "Account registered",
    "verify_email": "Email verified",
    "login": "Signed in",
    "logout": "Signed out",
    "password_reset": "Password reset",
    "password_change": "Password changed",
    "email_change": "Email changed",
    "deletion_request": "Account deletion requested",
}


def audit_action_label(action):
    text = str(action or "")
    if text in AUDIT_ACTION_LABELS:
        return AUDIT_ACTION_LABELS[text]
    return text.replace("_", " ").strip().capitalize() or "Activity"


def audit_actions(db, workspace_id):
    return [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT action FROM audit_log WHERE workspace_id = ? ORDER BY action",
            (int(workspace_id),),
        )
    ]


def report_data(db, account_id, days=30, network=""):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).replace(microsecond=0).isoformat()
    sql = "SELECT * FROM post_stat WHERE account_id = ? AND fetched_at >= ?"
    values = [int(account_id), cutoff]
    if network:
        sql += " AND network = ?"
        values.append(network)
    rows = db.execute(sql + " ORDER BY fetched_at DESC", tuple(values)).fetchall()
    totals = {"views": 0, "reach": 0, "likes": 0, "comments": 0, "saves": 0, "shares": 0, "posts": len(rows)}
    for row in rows:
        for key in ("views", "reach", "likes", "comments", "saves", "shares"):
            value = row[key]
            if isinstance(value, int):
                totals[key] += value
    top = sorted(rows, key=lambda row: (
        (row["views"] or 0), (row["likes"] or 0) + (row["comments"] or 0)
    ), reverse=True)[:8]
    points = db.execute(
        "SELECT * FROM metric_point WHERE account_id = ? AND fetched_at >= ? ORDER BY fetched_at",
        (int(account_id), cutoff),
    ).fetchall()
    growth = {}
    for name in ("instagram", "facebook", "youtube"):
        series = [row for row in points if row["network"] == name]
        if len(series) >= 2:
            first, last = series[0], series[-1]
            growth[name] = {
                "followers": (last["followers"] or 0) - (first["followers"] or 0),
                "views": (last["views"] or 0) - (first["views"] or 0),
            }
    campaigns = db.execute(
        """
        SELECT campaign.name, COUNT(post.id) AS posts,
               SUM(CASE WHEN post.status = 'published' THEN 1 ELSE 0 END) AS published
        FROM campaign LEFT JOIN post ON post.campaign_id = campaign.id
        WHERE campaign.account_id = ?
        GROUP BY campaign.id, campaign.name
        ORDER BY posts DESC, campaign.name
        """,
        (int(account_id),),
    ).fetchall()
    return {"rows": rows, "totals": totals, "top": top, "growth": growth, "campaigns": campaigns, "days": int(days), "network": network}


def report_csv(report):
    lines = ["network,remote_id,posted_at,caption,views,reach,likes,comments,saves,shares"]
    for row in report["rows"]:
        values = [
            row["network"], row["remote_id"], row["posted_at"] or "",
            (row["caption"] or "").replace('"', '""'),
            row["views"], row["reach"], row["likes"], row["comments"], row["saves"], row["shares"],
        ]
        lines.append(",".join(
            f'"{value}"' if isinstance(value, str) else ("" if value is None else str(value))
            for value in values
        ))
    return "\n".join(lines) + "\n"


def render_reports(report, account, notice=""):
    totals = report["totals"]
    cards = "".join(
        f'<article class="kpi"><span>{html.escape(label)}</span><strong>{int(totals[key]):,}</strong></article>'
        for key, label in (("views", "Views"), ("reach", "Reach"), ("likes", "Likes"),
                           ("comments", "Comments"), ("saves", "Saves"), ("shares", "Shares"),
                           ("posts", "Posts"))
    )
    growth = "".join(
        f'<li><b>{html.escape(name.title())}</b> · followers {value["followers"]:+,} · views {value["views"]:+,}</li>'
        for name, value in report["growth"].items()
    ) or '<li class="hint">Not enough history in this range.</li>'
    top = "".join(
        f'<tr><td>{html.escape(row["network"])}</td><td>{html.escape(clip(row["caption"] or "", 70))}</td>'
        f'<td>{int(row["views"] or 0):,}</td><td>{int(row["likes"] or 0):,}</td>'
        f'<td>{int(row["comments"] or 0):,}</td></tr>'
        for row in report["top"]
    ) or '<tr><td colspan="5">No posts in this range.</td></tr>'
    campaigns = "".join(
        f'<tr><td>{html.escape(row["name"])}</td><td>{int(row["posts"] or 0)}</td><td>{int(row["published"] or 0)}</td></tr>'
        for row in report["campaigns"]
    ) or '<tr><td colspan="3">No campaigns.</td></tr>'
    network_options = "".join(
        f'<option value="{value}"{" selected" if report["network"] == value else ""}>{label}</option>'
        for value, label in (("", "All networks"), ("instagram", "Instagram"), ("facebook", "Facebook"))
    )
    return page_shell("Reports", f"""
    <div class="page-head"><div><h1>Reports</h1>
      <p class="sub">{html.escape(account["page_name"] if account else "Page")} · saved analytics only, last {report["days"]} days.</p></div>
      <div class="head-actions"><a class="pill" href="/reports?days={report["days"]}&network={html.escape(report["network"])}&format=csv">Download CSV</a></div>
    </div>
    {f'<p class="hint">{html.escape(notice)}</p>' if notice else ''}
    <section class="panel"><form method="get" action="/reports">
      <div class="tool-row">
        <label class="field">Range<select name="days">
          <option value="7"{" selected" if report["days"] == 7 else ""}>7 days</option>
          <option value="30"{" selected" if report["days"] == 30 else ""}>30 days</option>
          <option value="90"{" selected" if report["days"] == 90 else ""}>90 days</option>
        </select></label>
        <label class="field">Network<select name="network">{network_options}</select></label>
      </div><button type="submit">Run report</button></form>
      <div class="kpis">{cards}</div>
    </section>
    <section class="panel"><h2>Growth</h2><ul>{growth}</ul></section>
    <section class="panel"><h2>Top posts</h2><table class="table"><thead><tr><th>Network</th><th>Post</th><th>Views</th><th>Likes</th><th>Comments</th></tr></thead><tbody>{top}</tbody></table></section>
    <section class="panel"><h2>Campaigns</h2><table class="table"><thead><tr><th>Campaign</th><th>Posts</th><th>Published</th></tr></thead><tbody>{campaigns}</tbody></table></section>
    """)


def render_activity(entries, actions, action="", query="", show_ip=False):
    rows = []
    for entry in entries:
        actor = entry["actor_email"] or ("System" if entry["user_id"] is None else f"User {entry['user_id']}")
        cells = (
            f'<td>{html.escape(format_ist(entry["created_at"]))}</td>'
            f'<td>{html.escape(str(actor))}</td>'
            f'<td><code>{html.escape(entry["action"] or "")}</code></td>'
            f'<td>{html.escape(entry["target"] or "")}</td>'
            f'<td>{html.escape(entry["detail"] or "")}</td>'
        )
        if show_ip:
            cells += f'<td>{html.escape(entry["ip"] or "")}</td>'
        rows.append("<tr>" + cells + "</tr>")
    headers = "<tr><th>When</th><th>Who</th><th>Action</th><th>Target</th><th>Detail</th>"
    if show_ip:
        headers += "<th>IP</th>"
    headers += "</tr>"
    options = '<option value="">All actions</option>' + "".join(
        f'<option value="{html.escape(name, quote=True)}"'
        f'{" selected" if name == action else ""}>{html.escape(audit_action_label(name))}</option>'
        for name in actions
    )
    body = f"""
    <section class="panel">
      <h1>Activity</h1>
      <p class="hint">Workspace only. Secrets are scrubbed.{" IP addresses are shown to owners and admins." if show_ip else ""}</p>
      <form method="get" action="/settings/activity">
        <label class="field">Search
          <input type="search" name="q" value="{html.escape(query, quote=True)}" placeholder="Action, target, person, detail">
        </label>
        <label class="field">Action
          <select name="action">{options}</select>
        </label>
        <p><button type="submit">Filter</button> <a class="pill" href="/settings/activity">Clear</a></p>
      </form>
    </section>
    <section class="panel">
      <table class="table"><thead>{headers}</thead>
      <tbody>{''.join(rows) if rows else '<tr><td colspan="6">No activity in this view.</td></tr>'}</tbody></table>
      <p class="hint">Showing the latest {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}.</p>
    </section>
    """
    return page_shell("Activity", body)


def render_queue(posts, accounts, attempts_map, status_filter="active", notice=""):
    """Publishing queue with visual post cards and per-destination diagnostics."""
    pages = {int(row["id"]): row for row in accounts}
    filters = (
        ("all", "All"),
        ("active", "Active"),
        ("queued", "Queued"),
        ("retrying", "Retrying"),
        ("publishing", "Publishing"),
        ("failed", "Failed"),
        ("published", "Published"),
        ("cancelled", "Cancelled"),
    )
    filter_html = "".join(
        f'<a class="{"on" if value == status_filter else ""}" href="/queue?status={value}">{html.escape(label)}</a>'
        for value, label in filters
    )
    cards = []
    for item in posts:
        row = item["row"]
        post_id = int(row["id"])
        page = pages.get(int(row["account_id"] or 1))
        page_name = page["page_name"] if page else "Page"
        status = row["status"] or "queued"
        caption = clip(row["hook"] or row["caption"] or "No caption", 180)
        delivery_chips = []
        detail_rows = []
        attempts_total = 0
        for delivery in item["siblings"]:
            network = delivery["network"] or ""
            delivery_status = delivery["delivery_status"] or ""
            shown = "retrying" if delivery_status == "retry" else (delivery_status or "queued")
            attempt = attempts_map.get((post_id, network))
            attempts_total += int(delivery["delivery_attempts"] or 0)
            bits = [f"{network or 'network'} · {shown}"]
            if delivery["delivery_error"]:
                bits.append(delivery["delivery_error"])
            if delivery["delivery_attempts"]:
                bits.append(f"attempts {delivery['delivery_attempts']}")
            if delivery["next_attempt_at"]:
                bits.append("next " + format_ist(delivery["next_attempt_at"]))
            if delivery["remote_id"]:
                bits.append("remote " + str(delivery["remote_id"]))
            if attempt is not None:
                bits.append("last " + str(attempt["phase"]) + " " + format_ist(attempt["created_at"]))
                if attempt["remote_id"] and not delivery["remote_id"]:
                    bits.append("attempt remote " + str(attempt["remote_id"]))
            actions = ""
            if delivery_status in {"failed", "retry"}:
                actions += (
                    f'<form class="inline" method="post" action="/posts/action">'
                    f'<input type="hidden" name="action" value="retry">'
                    f'<input type="hidden" name="post_id" value="{post_id}">'
                    f'<input type="hidden" name="delivery_network" value="{html.escape(network, quote=True)}">'
                    f'<button type="submit">Retry {html.escape(network)}</button></form>'
                )
            if delivery_status in {"queued", "retry", "failed"}:
                actions += (
                    f'<form class="inline" method="post" action="/posts/action">'
                    f'<input type="hidden" name="action" value="cancel_network">'
                    f'<input type="hidden" name="post_id" value="{post_id}">'
                    f'<input type="hidden" name="delivery_network" value="{html.escape(network, quote=True)}">'
                    f'<button type="submit" class="danger">Cancel {html.escape(network)}</button></form>'
                )
            chip_class = "chip-ok" if shown == "published" else ("chip-err" if shown == "failed" else ("chip-warn" if shown == "retrying" else "chip-info"))
            delivery_chips.append(
                f'<span class="queue-net">{platform_badge(network, network) if network in {"facebook", "instagram", "youtube"} else ""}'
                f'<span class="chip {chip_class}"><span class="dot"></span>{html.escape(shown)}</span></span>'
            )
            detail_rows.append(
                '<div class="queue-delivery"><span class="mini">'
                + html.escape(" · ".join(str(bit) for bit in bits))
                + "</span>" + actions + "</div>"
            )
        cancel = ""
        if status in {"queued", "draft"}:
            cancel = (
                f'<form method="post" action="/posts/action">'
                f'<input type="hidden" name="action" value="cancel">'
                f'<input type="hidden" name="post_id" value="{post_id}">'
                f'<button type="submit" class="danger">Cancel post</button></form>'
            )
        cards.append(
            f'<article class="queue-card">'
            f'<div class="queue-thumb">{plan_thumb(item)}'
            f'<span class="status {html.escape(status)}">{html.escape(status)}</span></div>'
            f'<div class="queue-body">'
            f'<div class="queue-meta"><span>{html.escape(str(page_name))}</span>'
            f'<span>{html.escape(format_ist(row["publish_at"]))}</span></div>'
            f'<a class="queue-title" href="/schedule?post={post_id}">{html.escape(caption)}</a>'
            f'<div class="queue-nets">{"".join(delivery_chips)}</div>'
            f'<details class="queue-detail"><summary>Delivery details · {attempts_total} attempt{"s" if attempts_total != 1 else ""}</summary>{"".join(detail_rows)}</details>'
            f'<div class="queue-actions"><a class="pill" href="/schedule?post={post_id}">Edit</a>{cancel}</div>'
            f'</div></article>'
        )
    body = f"""
    <div class="page-head"><div><h1>Publishing queue</h1>
      <p class="sub">Every destination has its own state and attempt history. A successful destination is never repeated.</p></div>
      <div class="head-actions"><span class="chip chip-info"><span class="dot"></span>{len(posts)} in view</span></div>
    </div>
    {f'<p class="hint">{html.escape(notice)}</p>' if notice else ''}
    <section class="panel"><div class="queue-filters">{filter_html}</div></section>
    <div class="queue-grid">{''.join(cards) if cards else '<section class="panel"><p class="hint">No posts in this queue view.</p></section>'}</div>
    """
    return page_shell("Queue", body)

SRT_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})")


def parse_srt(text):
    rows = []
    for block in re.split(r"\n\s*\n", str(text or "").replace("\r\n", "\n").strip()):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if lines[0].isdigit():
            lines = lines[1:]
        if not lines or "-->" not in lines[0]:
            continue
        left, _, right = lines[0].partition("-->")
        start = SRT_TIME.fullmatch(left.strip())
        end = SRT_TIME.fullmatch(right.strip().split()[0] if right.strip() else "")
        if not start or not end:
            continue
        start_ms = ((int(start.group(1)) * 60 + int(start.group(2))) * 60 + int(start.group(3))) * 1000 + int(start.group(4))
        end_ms = ((int(end.group(1)) * 60 + int(end.group(2))) * 60 + int(end.group(3))) * 1000 + int(end.group(4))
        body = " ".join(" ".join(lines[1:]).split())[:300]
        if body and end_ms > start_ms:
            rows.append({"start_ms": start_ms, "end_ms": end_ms, "text": body})
        if len(rows) >= 500:
            break
    return rows


def srt_time(ms):
    ms = max(0, int(ms))
    hours, rest = divmod(ms, 3600000)
    minutes, rest = divmod(rest, 60000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_srt(rows):
    blocks = []
    for index, row in enumerate(rows or [], 1):
        blocks.append(
            f"{index}\n{srt_time(row['start_ms'])} --> {srt_time(row['end_ms'])}\n{row['text']}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def list_subtitles(db, post_id):
    return db.execute(
        "SELECT * FROM post_subtitle WHERE post_id = ? ORDER BY position, id", (int(post_id),)
    ).fetchall()


def save_subtitles(db, post_id, account_id, rows):
    db.execute(
        "DELETE FROM post_subtitle WHERE post_id = ? AND account_id = ?",
        (int(post_id), int(account_id)),
    )
    post = db.execute("SELECT workspace_id FROM post WHERE id = ?", (int(post_id),)).fetchone()
    moment = now_iso()
    for index, row in enumerate(rows or []):
        db.execute(
            """
            INSERT INTO post_subtitle
                (workspace_id, account_id, post_id, start_ms, end_ms, text, position, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(post["workspace_id"] or 1) if post else 1, int(account_id), int(post_id),
                int(row["start_ms"]), int(row["end_ms"]), str(row["text"])[:300], index, moment,
            ),
        )
    db.commit()
    return len(rows or [])


def transcribe_subtitles(db, post_id, account_id):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft" or int(post["account_id"] or 1) != int(account_id):
        return 0, "Only this Page's draft can be transcribed."
    name = str(post["media_path"] or "")
    source = MEDIA_DIR / name
    if not name or not source.is_file() or post["media_kind"] != "video":
        return 0, "That draft has no video file."
    try:
        ready = WHISPER_BIN.is_file() and WHISPER_MODEL.is_file() and WHISPER_MODEL.stat().st_size == WHISPER_BYTES
    except OSError:
        ready = False
    if not ready:
        return 0, "Whisper is not installed."
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return 0, "ffmpeg is not available."
    work = Path(tempfile.mkdtemp(prefix="pp-subs-"))
    try:
        wav = work / "audio.wav"
        extract = subprocess.run(
            [ffmpeg, "-nostdin", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
            check=False, capture_output=True, timeout=120,
        )
        if extract.returncode != 0 or not wav.is_file():
            return 0, "The audio could not be read."
        base = work / "subs"
        result = subprocess.run(
            [str(WHISPER_BIN), "-m", str(WHISPER_MODEL), "-f", str(wav), "-osrt", "-of", str(base), "-np", "-nt", "-l", "auto", "-t", "4"],
            check=False, capture_output=True, timeout=300,
            env={**os.environ, "LD_LIBRARY_PATH": str(WHISPER_BIN.parent)},
        )
        srt = Path(str(base) + ".srt")
        if not srt.is_file():
            return 0, "Whisper did not write subtitles."
        rows = parse_srt(srt.read_text(errors="replace"))
        if not rows:
            return 0, "No speech was found in this video."
        return save_subtitles(db, post_id, account_id, rows), None
    except (subprocess.SubprocessError, OSError) as error:
        return 0, str(error)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def burn_subtitles(db, post_id, account_id):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft" or int(post["account_id"] or 1) != int(account_id):
        return None, "Only this Page's draft can be rendered."
    rows = list_subtitles(db, post_id)
    if not rows:
        return None, "Add subtitles first."
    name = str(post["media_path"] or "")
    source = MEDIA_DIR / name
    if not name or not source.is_file():
        return None, "That draft has no video file."
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None, "ffmpeg is not available."
    work = Path(tempfile.mkdtemp(prefix="pp-burn-"))
    try:
        srt_path = work / "subs.srt"
        srt_path.write_text(format_srt(rows))
        stored = secrets.token_hex(8) + ".mp4"
        dest = MEDIA_DIR / stored
        style = "FontName=DejaVu Sans,FontSize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,MarginV=48"
        command = [
            ffmpeg, "-nostdin", "-y", "-i", str(source),
            "-vf", f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,subtitles={srt_path}:force_style='{style}'",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        ]
        if file_has_audio(source):
            command += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
        else:
            command += ["-an"]
        command += ["-movflags", "+faststart", str(dest)]
        result = subprocess.run(command, check=False, capture_output=True, timeout=600)
        if result.returncode != 0 or not dest.is_file() or dest.stat().st_size < 32:
            if dest.is_file():
                dest.unlink()
            detail = (result.stderr or b"").decode(errors="replace")[-400:]
            return None, detail or "ffmpeg failed."
        if dest.stat().st_size > MAX_UPLOAD:
            dest.unlink()
            return None, "The rendered file is larger than 100 MB."
        details = media_probe(dest)
        os.chmod(dest, 0o600)
        try:
            digest = object_store.STORE.put_path(dest)
        except Exception:
            digest = ""
        remember_media(
            db, stored, int(account_id), kind="video", size=dest.stat().st_size,
            sha256=digest, tags="subtitles", width=details["width"], height=details["height"],
            duration_ms=details["duration_ms"],
        )
        db.execute(
            "UPDATE post SET media_path = ?, media_kind = 'video', updated_at = ? WHERE id = ?",
            (stored, now_iso(), int(post_id)),
        )
        db.commit()
        approvals.note_material_change(db, int(post_id))
        return stored, None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def list_clips(db, post_id):
    return db.execute(
        "SELECT * FROM post_clip WHERE post_id = ? ORDER BY position, id", (int(post_id),)
    ).fetchall()


def clip_source_info(db, name, account_id):
    path = MEDIA_DIR / Path(name).name
    if not path.is_file() or media_kind_for(path.name) != "video":
        return None
    row = db.execute(
        "SELECT account_id FROM media_file WHERE name = ?", (path.name,)
    ).fetchone()
    if row is not None and int(row["account_id"] or 1) != int(account_id):
        return None
    seconds = media_seconds(path)
    if seconds is None:
        return None
    return path, int(round(seconds * 1000))


def add_clip(db, post_id, source_name, start_ms, end_ms, account_id):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft" or int(post["account_id"] or 1) != int(account_id):
        return "Only this Page's draft can be edited."
    info = clip_source_info(db, source_name, account_id)
    if info is None:
        return "Choose a video from this Page's library."
    _path, duration_ms = info
    try:
        start_ms = int(float(start_ms) * 1000)
        end_ms = int(float(end_ms) * 1000)
    except (TypeError, ValueError):
        return "Enter start and end seconds."
    if start_ms < 0 or end_ms <= start_ms or end_ms > duration_ms + 100:
        return "The clip has to start before it ends and stay inside the video."
    if len(list_clips(db, post_id)) >= 20:
        return "A draft can hold up to 20 clips."
    position = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM post_clip WHERE post_id = ?",
        (int(post_id),),
    ).fetchone()[0]
    db.execute(
        """
        INSERT INTO post_clip
            (workspace_id, account_id, post_id, source_name, start_ms, end_ms, position, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(post["workspace_id"] or 1), int(account_id), int(post_id),
            Path(source_name).name, start_ms, end_ms, int(position), now_iso(),
        ),
    )
    db.commit()
    return None


def remove_clip(db, clip_id, post_id, account_id):
    db.execute(
        "DELETE FROM post_clip WHERE id = ? AND post_id = ? AND account_id = ?",
        (int(clip_id), int(post_id), int(account_id)),
    )
    rows = list_clips(db, post_id)
    for index, row in enumerate(rows):
        db.execute("UPDATE post_clip SET position = ? WHERE id = ?", (index, int(row["id"])))
    db.commit()
    return None


def move_clip(db, clip_id, post_id, account_id, direction):
    rows = list(list_clips(db, post_id))
    index = next((i for i, row in enumerate(rows) if int(row["id"]) == int(clip_id)), None)
    if index is None:
        return "That clip is not on this draft."
    target = index - 1 if direction == "up" else index + 1
    if target < 0 or target >= len(rows):
        return None
    rows[index], rows[target] = rows[target], rows[index]
    for position, row in enumerate(rows):
        db.execute("UPDATE post_clip SET position = ? WHERE id = ?", (position, int(row["id"])))
    db.commit()
    return None


def render_clips(db, post_id, account_id):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft" or int(post["account_id"] or 1) != int(account_id):
        return None, "Only this Page's draft can be rendered."
    clips = list_clips(db, post_id)
    if not clips:
        return None, "Add at least one clip."
    sources = []
    for clip in clips:
        path = MEDIA_DIR / clip["source_name"]
        if not path.is_file():
            return None, "A clip source file is missing."
        sources.append(path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None, "ffmpeg is not available."
    has_audio = all(file_has_audio(path) for path in sources)
    chains = []
    labels = []
    for index, clip in enumerate(clips):
        start = int(clip["start_ms"]) / 1000
        end = int(clip["end_ms"]) / 1000
        chains.append(
            f"[{index}:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,"
            f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30[v{index}]"
        )
        if has_audio:
            chains.append(
                f"[{index}:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{index}]"
            )
            labels.append(f"[v{index}][a{index}]")
        else:
            labels.append(f"[v{index}]")
    if has_audio:
        chains.append(f"{''.join(labels)}concat=n={len(clips)}:v=1:a=1[v][a]")
        maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    else:
        chains.append(f"{''.join(labels)}concat=n={len(clips)}:v=1:a=0[v]")
        maps = ["-map", "[v]"]
    stored = secrets.token_hex(8) + ".mp4"
    dest = MEDIA_DIR / stored
    command = [ffmpeg, "-nostdin", "-y"]
    for path in sources:
        command += ["-i", str(path)]
    command += [
        "-filter_complex", ";".join(chains), *maps,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(dest),
    ]
    try:
        result = subprocess.run(command, check=False, capture_output=True, timeout=600)
    except (subprocess.SubprocessError, OSError) as error:
        if dest.is_file():
            dest.unlink()
        return None, str(error)
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size < 32:
        if dest.is_file():
            dest.unlink()
        detail = (result.stderr or b"").decode(errors="replace")[-400:]
        return None, detail or "ffmpeg failed."
    if dest.stat().st_size > MAX_UPLOAD:
        dest.unlink()
        return None, "The rendered file is larger than 100 MB."
    details = media_probe(dest)
    os.chmod(dest, 0o600)
    try:
        digest = object_store.STORE.put_path(dest)
    except Exception:
        digest = ""
    remember_media(
        db, stored, int(account_id), kind="video", size=dest.stat().st_size,
        sha256=digest, tags="clips", width=details["width"], height=details["height"],
        duration_ms=details["duration_ms"],
    )
    db.execute(
        "UPDATE post SET media_path = ?, media_kind = 'video', updated_at = ? WHERE id = ?",
        (stored, now_iso(), int(post_id)),
    )
    db.commit()
    approvals.note_material_change(db, int(post_id))
    return stored, None


def ideas_key(post_id):
    return f"ideas:{int(post_id)}"


def load_ideas(db, post_id):
    raw = state_get(db, ideas_key(post_id))
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def save_ideas(db, post_id, payload):
    state_set(db, ideas_key(post_id), json.dumps(payload, ensure_ascii=False))


def idea_sources(db, post_id, account_id):
    sources = {}
    post = db.execute("SELECT media_path FROM post WHERE id = ?", (int(post_id),)).fetchone()
    names = []
    if post is not None and post["media_path"]:
        names.append(post["media_path"])
    for clip in list_clips(db, post_id):
        names.append(clip["source_name"])
    for name in names:
        path = MEDIA_DIR / Path(name).name
        if path.is_file() and name not in sources:
            seconds = media_seconds(path)
            if seconds:
                sources[name] = seconds
    for row in db.execute(
        "SELECT name FROM media_file WHERE account_id = ? AND kind = 'video' ORDER BY created_at DESC LIMIT 12",
        (int(account_id),),
    ):
        name = row["name"]
        path = MEDIA_DIR / name
        if name not in sources and path.is_file():
            seconds = media_seconds(path)
            if seconds:
                sources[name] = seconds
    return sources


def generate_ideas(db, post_id, account_id, instruction=""):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft" or int(post["account_id"] or 1) != int(account_id):
        return None, "Only this Page's draft can use ideas."
    sources = idea_sources(db, post_id, account_id)
    if not sources:
        return None, "Add a video to the library or this draft first."
    transcript = " ".join(row["text"] for row in list_subtitles(db, post_id))[:1200]
    source_lines = "\n".join(f"- {name} ({seconds:.1f}s)" for name, seconds in sources.items())
    brand = brand_profile_text(db, account_id)
    knowledge = brand_knowledge_text(db, account_id, " ".join([instruction, transcript]))
    prompt = (
        "You are a careful Reel ideas assistant. Use only the available sources below. "
        "Never invent footage, locations, people, or events that are not in the source names or transcript. "
        "Return JSON only with keys: topics (max 3 short strings), hooks (max 3), angles (max 3), "
        "captions (max 3), clip_order (max 5 objects with source, start, end, why). "
        "source must be an exact available file name. start/end are seconds and must stay inside its duration. "
        "Keep every caption under 2200 characters.\n\n"
        f"Available sources:\n{source_lines}\n"
        f"Transcript: {transcript or '(no transcript)'}\n"
        f"Current hook: {post['hook'] or ''}\nCurrent caption: {post['caption'] or ''}\n"
        f"Brief: {instruction or 'Suggest a compact story from this footage.'}"
        + ((" Brand rules: " + brand) if brand else "")
        + ((" Approved brand sources: " + knowledge) if knowledge else "")
    )
    try:
        parsed = ollama_chat(prompt, None)
    except Exception as error:
        return None, scrub(error)
    if not isinstance(parsed, dict):
        return None, "The model did not return ideas."
    def strings(key, limit=3, size=220):
        values = parsed.get(key) or []
        if not isinstance(values, list):
            return []
        return [str(item).strip()[:size] for item in values if str(item).strip()][:limit]
    clean = {
        "topics": strings("topics"),
        "hooks": strings("hooks", size=180),
        "angles": strings("angles"),
        "captions": strings("captions", size=CAPTION_LIMIT),
        "clip_order": [],
    }
    for item in parsed.get("clip_order") or []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "")
        if source not in sources:
            continue
        try:
            start = max(0.0, float(item.get("start") or 0))
            end = float(item.get("end") or 0)
        except (TypeError, ValueError):
            continue
        if end <= start or end > sources[source] + 0.1:
            continue
        clean["clip_order"].append({
            "source": source, "start": round(start, 1), "end": round(end, 1),
            "why": str(item.get("why") or "")[:200],
        })
        if len(clean["clip_order"]) >= 5:
            break
    save_ideas(db, post_id, clean)
    return clean, None


def supported_repurpose_networks(db, account_id):
    networks = ["facebook"]
    if account_has_instagram(db, account_id):
        networks.append("instagram")
    if account_has_youtube(db, account_id):
        networks.append("youtube")
    return networks


def repurpose_source_text(db, post):
    parts = []
    for key in ("hook", "caption"):
        value = " ".join(str(post[key] or "").split()) if key in post.keys() else ""
        if value:
            parts.append(value)
    try:
        transcript = " ".join(row["text"] for row in list_subtitles(db, post["id"]))
    except Exception:
        transcript = ""
    if transcript.strip():
        parts.append("Spoken words: " + " ".join(transcript.split())[:1200])
    return "\n".join(parts).strip()


def repurpose_draft(db, post_id, account_id, source_kind="current", source_post_id=None,
                    brief="", networks=None, asker=None):
    """Write independent platform captions from one source and keep the source link."""
    asker = asker or ollama_chat
    draft = db.execute(
        "SELECT * FROM post WHERE id = ? AND status = 'draft' AND account_id = ?",
        (int(post_id), int(account_id)),
    ).fetchone()
    if draft is None:
        return None, "Only this Page's draft can be repurposed."
    supported = supported_repurpose_networks(db, account_id)
    chosen = []
    for network in networks or supported:
        if network in supported and network not in chosen:
            chosen.append(network)
    if not chosen:
        return None, "Choose Facebook, Instagram, or YouTube."
    source_kind = source_kind if source_kind in {"current", "post", "brief"} else "current"
    source_text = ""
    source_label = ""
    linked_id = None
    if source_kind == "post" and str(source_post_id or "").isdigit():
        source = db.execute(
            "SELECT * FROM post WHERE id = ? AND account_id = ?",
            (int(source_post_id), int(account_id)),
        ).fetchone()
        if source is None:
            return None, "That source post is not on this Page."
        source_text = repurpose_source_text(db, source)
        source_label = ("Draft #" if source["status"] == "draft" else "Post #") + str(source["id"])
        linked_id = int(source["id"])
    elif source_kind == "brief":
        source_text = " ".join(str(brief or "").split())[:6000]
        source_label = "Pasted brief"
    else:
        source_text = repurpose_source_text(db, draft)
        source_label = "Draft #" + str(draft["id"])
        linked_id = int(draft["id"])
    if len(source_text) < 10:
        return None, "Add a caption, transcript, or brief to repurpose."
    brand = brand_profile_text(db, account_id)
    knowledge = brand_knowledge_text(db, account_id, source_text[:1200])
    labels = ", ".join(platform_label(network) for network in chosen)
    prompt = (
        "You repurpose one approved source into independent platform captions. "
        "Use only the source and approved brand facts. Do not invent products, prices, people, or events. "
        f"Return JSON only with one object per platform: {labels}. "
        'Each object has "hook" (one short line) and "caption" (the post text). '
        "Keep every caption under 2200 characters. Do not add hashtags that are not in the source.\n\n"
        f"Source ({source_label}):\n{source_text[:6000]}\n"
        + ((" Brand rules: " + brand) if brand else "")
        + ((" Approved brand sources: " + knowledge) if knowledge else "")
    )
    try:
        parsed = asker(prompt, None)
    except Exception as error:
        return None, scrub(error)
    if not isinstance(parsed, dict):
        return None, "The model did not return platform variants."
    existing = {}
    for network, row in list_variants(db, draft["id"]).items():
        if network not in VARIANT_NETWORKS:
            continue
        existing[network] = {
            "enabled": True,
            "caption": row["caption"] or "",
            "hook": row["hook"] or "",
            "media_path": row["media_path"] or "",
            "media_kind": row["media_kind"] or "",
            "public_image_url": row["public_image_url"] or "",
        }
    merged = dict(existing)
    updated = []
    for network in chosen:
        item = parsed.get(network)
        if isinstance(item, str):
            hook, caption = "", item
        elif isinstance(item, dict):
            hook = " ".join(str(item.get("hook") or "").split())[:180]
            caption = str(item.get("caption") or "").strip()
        else:
            continue
        if not caption and not hook:
            continue
        merged[network] = {
            "enabled": True,
            "caption": caption[:CAPTION_LIMIT],
            "hook": hook,
            "media_path": "",
            "media_kind": "",
            "public_image_url": "",
        }
        updated.append(network)
    if not updated:
        return None, "The model did not return a usable variant."
    current_networks = [
        item for item in (draft["networks"] or "").split(",")
        if item in {"facebook", "instagram", "youtube"}
    ]
    added_networks = [item for item in updated if item not in current_networks]
    if added_networks:
        current_networks.extend(added_networks)
        db.execute(
            "UPDATE post SET networks = ?, updated_at = ? WHERE id = ?",
            (",".join(current_networks), now_iso(), int(draft["id"])),
        )
    save_variants(db, draft["id"], int(draft["workspace_id"] or 1), merged)
    db.execute(
        """
        UPDATE post SET repurpose_kind = ?, repurpose_post_id = ?, repurpose_label = ?, updated_at = ?
        WHERE id = ?
        """,
        (source_kind, linked_id, source_label, now_iso(), int(draft["id"])),
    )
    db.commit()
    return updated, None


def apply_idea(db, post_id, account_id, kind, text):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft" or int(post["account_id"] or 1) != int(account_id):
        return "Only this Page's draft can be edited."
    text = " ".join(str(text or "").split())[:CAPTION_LIMIT]
    if not text:
        return "That idea is empty."
    if kind == "hook":
        text = text[:180]
        db.execute("UPDATE post SET hook = ?, updated_at = ? WHERE id = ?", (text, now_iso(), int(post_id)))
    elif kind == "caption":
        db.execute("UPDATE post SET caption = ?, updated_at = ? WHERE id = ?", (text, now_iso(), int(post_id)))
    else:
        return "Choose a hook or caption."
    db.commit()
    approvals.note_material_change(db, int(post_id))
    return None


def export_reel(db, post_id, preset_key, account_id=None):
    """Write a new preset-rendered video; the original media stays untouched."""
    row = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if row is None or row["status"] != "draft":
        return None, "Only a draft can be exported."
    if account_id is not None and int(row["account_id"] or 1) != int(account_id):
        return None, "That draft belongs to another Page."
    spec = presets.get(preset_key)
    if spec is None:
        return None, "Choose an export preset."
    name = str(row["media_path"] or "")
    source = MEDIA_DIR / name
    if not name or not source.is_file():
        return None, "That draft has no video file."
    if row["media_kind"] != "video":
        return None, "Only video drafts can be exported."
    seconds = media_seconds(source)
    if seconds is None:
        return None, "The video length could not be read."
    if seconds > spec["max_seconds"]:
        return None, f"{spec['label']} allows {spec['max_seconds']} seconds or less; this clip is {seconds:.0f}s."
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None, "ffmpeg is not available."
    stored = secrets.token_hex(8) + ".mp4"
    dest = MEDIA_DIR / stored
    video_filter = (
        f"scale={spec['width']}:{spec['height']}:force_original_aspect_ratio=increase,"
        f"crop={spec['width']}:{spec['height']},fps={spec['fps']}"
    )
    command = [
        ffmpeg, "-nostdin", "-y", "-i", str(source),
        "-vf", video_filter,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-maxrate", spec["video_bitrate"], "-bufsize", "16M",
        "-pix_fmt", "yuv420p",
    ]
    if file_has_audio(source):
        command += ["-c:a", "aac", "-b:a", spec["audio_bitrate"], "-ar", "48000", "-ac", "2"]
    else:
        command += ["-an"]
    command += ["-movflags", "+faststart", str(dest)]
    try:
        result = subprocess.run(command, check=False, capture_output=True, timeout=300)
    except (subprocess.SubprocessError, OSError) as error:
        if dest.is_file():
            dest.unlink()
        return None, str(error)
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size < 32:
        if dest.is_file():
            dest.unlink()
        detail = (result.stderr or b"").decode(errors="replace")[-400:]
        return None, detail or "ffmpeg failed."
    if dest.stat().st_size > MAX_UPLOAD:
        dest.unlink()
        return None, "The exported file is larger than 100 MB."
    details = media_probe(dest)
    if details["width"] != spec["width"] or details["height"] != spec["height"]:
        dest.unlink()
        return None, "The exported video did not match the preset size."
    try:
        digest = object_store.STORE.put_path(dest)
    except Exception:
        digest = ""
    os.chmod(dest, 0o600)
    remember_media(
        db, stored, int(row["account_id"] or 1), kind="video",
        size=dest.stat().st_size, sha256=digest, tags="export:" + preset_key,
        width=details["width"], height=details["height"], duration_ms=details["duration_ms"],
    )
    db.execute(
        "UPDATE post SET media_path = ?, media_kind = 'video', updated_at = ? WHERE id = ?",
        (stored, now_iso(), int(post_id)),
    )
    db.commit()
    approvals.note_material_change(db, int(post_id))
    return stored, None


def ideas_editor_html(draft, ideas):
    if draft is None:
        return '<p class="hint">Choose a video draft to get ideas from its footage and subtitles.</p>'
    payload = ideas or {}
    def chips(key):
        return "".join(f'<li>{html.escape(item)}</li>' for item in payload.get(key) or []) or '<li class="hint">None yet.</li>'
    order = "".join(
        f'<li>{html.escape(item["source"])} · {float(item["start"]):.1f}s – {float(item["end"]):.1f}s'
        f'{" · " + html.escape(item["why"]) if item.get("why") else ""}</li>'
        for item in payload.get("clip_order") or []
    ) or '<li class="hint">No clip order suggestion.</li>'
    apply_rows = "".join(
        f'<form class="inline" method="post" action="/studio/ideas">'
        f'<input type="hidden" name="action" value="apply">'
        f'<input type="hidden" name="post_id" value="{int(draft["id"])}">'
        f'<input type="hidden" name="kind" value="{kind}">'
        f'<input type="hidden" name="text" value="{html.escape(item, quote=True)}">'
        f'<button class="pill" type="submit">Use {kind}</button></form> '
        for kind, values in (("hook", payload.get("hooks") or []), ("caption", payload.get("captions") or []))
        for item in values[:2]
    )
    return f"""
      <form method="post" action="/studio/ideas">
        <input type="hidden" name="action" value="suggest">
        <input type="hidden" name="post_id" value="{int(draft["id"])}">
        <label class="field">Brief (optional)
          <input type="text" name="instruction" maxlength="300" placeholder="Focus on the product, keep it calm">
        </label>
        <button class="pill" type="submit">Suggest ideas</button>
      </form>
      <div class="overview-columns">
        <div><h3>Topics</h3><ul>{chips("topics")}</ul></div>
        <div><h3>Angles</h3><ul>{chips("angles")}</ul></div>
      </div>
      <h3>Hooks</h3><ul>{chips("hooks")}</ul>
      <h3>Captions</h3><ul>{chips("captions")}</ul>
      <h3>Suggested clip order</h3><ul>{order}</ul>
      <p>{apply_rows}</p>
      <p class="hint">Suggestions are checked against the available file names and durations. Nothing is published or queued.</p>
    """


def repurpose_editor_html(draft, sources, networks):
    if draft is None:
        return '<p class="hint">Choose a draft to write platform variants from its caption, transcript, another post, or a pasted brief.</p>'
    chosen = networks or ["facebook"]
    boxes = "".join(
        f'<label class="hint"><input type="checkbox" name="network_{network}" checked> {html.escape(platform_label(network))}</label>'
        for network in chosen
    )
    options = "".join(
        f'<option value="{int(item["id"])}">{html.escape(clip(item["label"], 70))} · {html.escape(item["status"])}</option>'
        for item in (sources or []) if int(item["id"]) != int(draft["id"])
    )
    existing = ""
    kind = str(draft.get("repurpose_kind") or "")
    if kind:
        label = str(draft.get("repurpose_label") or "")
        if kind == "brief":
            existing = '<p class="hint">Repurposed from a pasted brief.</p>'
        elif label:
            existing = f'<p class="hint">Repurposed from {html.escape(label)}.</p>'
    return f"""
      {existing}
      <form method="post" action="/studio/repurpose">
        <input type="hidden" name="post_id" value="{int(draft["id"])}">
        <label class="field">Source
          <select name="source_kind" id="repurpose-source-kind">
            <option value="current">This draft’s caption and transcript</option>
            <option value="post">Another post on this Page</option>
            <option value="brief">A pasted brief or blog</option>
          </select>
        </label>
        <div id="repurpose-post-row">
          <label class="field">Another post
            <select name="source_post_id"><option value="">Choose a post</option>{options}</select>
          </label>
        </div>
        <div id="repurpose-brief-row">
          <label class="field">Pasted brief or blog
            <textarea name="brief" rows="4" maxlength="6000" placeholder="Paste the approved source text."></textarea>
          </label>
        </div>
        <p class="hint">Write independent variants for:</p>
        <div class="tool-row">{boxes}</div>
        <p><button class="pill" type="submit">Generate platform variants</button></p>
      </form>
      <p class="hint">Only connected platforms are offered, so unsupported networks are not shown. Choosing one also adds it to this draft’s targets. Variants stay on this draft and nothing is published or queued.</p>
      <script>
      (function () {{
        var source = document.getElementById("repurpose-source-kind");
        var postRow = document.getElementById("repurpose-post-row");
        var briefRow = document.getElementById("repurpose-brief-row");
        if (!source || !postRow || !briefRow) return;
        function paint() {{
          postRow.hidden = source.value !== "post";
          briefRow.hidden = source.value !== "brief";
        }}
        source.addEventListener("change", paint);
        paint();
      }})();
      </script>
    """


def subtitle_editor_html(draft, srt_text):
    if draft is None:
        return '<p class="hint">Choose a video draft to transcribe, edit, or burn subtitles.</p>'
    return f"""
      <p class="hint">Whisper uses the local model. Edit the SRT text directly. Burn writes a new 9:16 copy; the original stays in the library.</p>
      <form method="post" action="/studio/subtitles">
        <input type="hidden" name="post_id" value="{int(draft["id"])}">
        <label class="field">Subtitles (SRT)
          <textarea name="srt" rows="10" spellcheck="false" placeholder="1\n00:00:00,000 --> 00:00:02,000\nYour words">{html.escape(srt_text or "")}</textarea>
        </label>
        <p>
          <button class="pill" type="submit" name="action" value="save">Save subtitles</button>
          <button class="pill" type="submit" name="action" value="transcribe">Transcribe audio</button>
          <button class="pill" type="submit" name="action" value="burn">Burn into draft</button>
        </p>
      </form>
    """


def clip_editor_html(draft, clips, videos, duration_ms, drafts):
    if draft is None:
        links = "".join(
            f'<a class="pill" href="/studio?draft={int(item["row"]["id"])}">{html.escape(clip(item["row"]["hook"] or item["row"]["caption"] or "Draft", 50))}</a> '
            for item in (drafts or []) if item["row"]["media_kind"] == "video"
        )
        return ('<p class="hint">Choose a video draft to trim and order its clips.</p>'
                + (links or '<p class="hint">No video drafts yet.</p>'))
    rows = []
    for index, item in enumerate(clips or []):
        rows.append(
            '<div class="reel-row"><span class="reel-file">'
            f'<span>{index + 1}. {html.escape(item["source_name"])}</span>'
            f'<span class="hint">{int(item["start_ms"]) / 1000:.1f}s – {int(item["end_ms"]) / 1000:.1f}s</span></span>'
            f'<form class="inline" method="post" action="/studio/clips"><input type="hidden" name="action" value="up">'
            f'<input type="hidden" name="post_id" value="{int(draft["id"])}"><input type="hidden" name="clip_id" value="{int(item["id"])}">'
            '<button class="pill" type="submit">Up</button></form>'
            f'<form class="inline" method="post" action="/studio/clips"><input type="hidden" name="action" value="down">'
            f'<input type="hidden" name="post_id" value="{int(draft["id"])}"><input type="hidden" name="clip_id" value="{int(item["id"])}">'
            '<button class="pill" type="submit">Down</button></form>'
            f'<form class="inline" method="post" action="/studio/clips"><input type="hidden" name="action" value="remove">'
            f'<input type="hidden" name="post_id" value="{int(draft["id"])}"><input type="hidden" name="clip_id" value="{int(item["id"])}">'
            '<button class="danger" type="submit">Remove</button></form></div>'
        )
    options = "".join(
        f'<option value="{html.escape(name, quote=True)}">{html.escape(name)}</option>'
        for name in (videos or [])
    )
    duration = f"{int(duration_ms) / 1000:.1f}s" if duration_ms else "unknown length"
    return f"""
      <p class="hint">{html.escape(clip(draft["hook"] or draft["caption"] or "Draft", 80))} · {duration} source</p>
      {''.join(rows) or '<p class="hint">No clips yet. Add the first segment below.</p>'}
      <form method="post" action="/studio/clips">
        <input type="hidden" name="action" value="add">
        <input type="hidden" name="post_id" value="{int(draft["id"])}">
        <label class="field">Source video<select name="source_name">{options}</select></label>
        <div class="tool-row">
          <label class="field">Start seconds<input type="number" name="start" min="0" step="0.1" value="0"></label>
          <label class="field">End seconds<input type="number" name="end" min="0.1" step="0.1" value="3"></label>
        </div>
        <p><button class="pill" type="submit">Add clip</button></p>
      </form>
      <form method="post" action="/studio/clips">
        <input type="hidden" name="action" value="render">
        <input type="hidden" name="post_id" value="{int(draft["id"])}">
        <button class="pill" type="submit">Render clips into draft</button>
      </form>
    """


def render_studio(row, drafts, library, reel_files, reel_error, slots, prepare_status, has_youtube=False, notice="", clip_draft=None, clips=None, clip_videos=None, clip_duration_ms=None, subtitle_text="", ideas=None, times=None, repurpose_sources=None, repurpose_networks=None, prepare_html=""):
    if row is None:
        return page_shell(
            "Reel Studio",
            '<section class="panel"><h1>Reel Studio</h1><p>Add a Facebook Page on Connections before producing reels.</p>'
            '<p><a class="create" href="/connections">Connections</a></p></section>',
        )
    running = bool(prepare_status) and prepare_status.get("stage") in {"fill", "prepare", "recheck"}
    media_cards = "".join(
        f'<a class="library-card" href="/library">{file_thumb(item["name"]) or html.escape(item["name"])}</a>'
        for item in (library or [])[:8]
    )
    reel_rows = "".join(
        '<div class="reel-row"><span class="reel-file">'
        f'{file_thumb(name) or ""}<span>{html.escape(name)}</span></span>'
        f'<form method="post" action="/planner/settings"><input type="hidden" name="action" value="draft_reel">'
        f'<input type="hidden" name="filename" value="{html.escape(name)}">'
        f'<button class="pill" type="submit" aria-label="Make draft from {html.escape(name, quote=True)}">Make draft</button></form></div>'
        for name in (reel_files or [])[:8]
    )
    draft_html = render_draft_strip(
        drafts, running, False, None, False, "", bool(row["ig_user_id"]), has_youtube,
    )
    slot_text = ", ".join(slots or []) or "No slots saved"
    draft_options = "".join(
        f'<option value="{int(item["row"]["id"])}"{" selected" if clip_draft and int(item["row"]["id"]) == int(clip_draft["id"]) else ""}>'
        f'{html.escape(clip(item["row"]["hook"] or item["row"]["caption"] or "Draft", 60))}</option>'
        for item in (drafts or [])
    ) or '<option value="">No drafts yet</option>'
    body = f"""
    <div class="page-head">
      <div><h1>Reel Studio</h1>
        <p class="sub">{html.escape(row["page_name"])} · prepare footage, review drafts, and send finished reels to the calendar.</p></div>
      <div class="head-actions">
        <label class="studio-draft-pick"><span class="hint">Draft</span>
          <select onchange="if(this.value) location.href='/studio?draft='+this.value">{draft_options}</select>
        </label>
        <a class="pill" href="/schedule">Open Planning</a>
        <a class="pill" href="/library">Media library</a>
      </div>
    </div>
    <div class="kpis">
      <article class="kpi"><span>Drafts</span><strong>{len(drafts or [])}</strong><em>ready to review</em></article>
      <article class="kpi"><span>Footage</span><strong>{len(reel_files or [])}</strong><em>videos in the reel folder</em></article>
      <article class="kpi"><span>Library</span><strong>{len(library or [])}</strong><em>workspace media files</em></article>
      <article class="kpi"><span>Posting slots</span><strong>{html.escape(slot_text)}</strong><em>India time</em></article>
    </div>
    {f'<p class="hint">{html.escape(notice)}</p>' if notice else ''}
    {smart_times_html(times)}
    <p class="hint">Prepare uses Brand voice and approved knowledge. Caption instructions live in Brand.</p>
    <div class="studio-tabs" role="tablist" aria-label="Studio tools">
      <button type="button" class="pill on" data-studio-tab="prepare">Prepare</button>
      <button type="button" class="pill" data-studio-tab="clips">Clips</button>
      <button type="button" class="pill" data-studio-tab="ideas">Ideas</button>
      <button type="button" class="pill" data-studio-tab="repurpose">Repurpose</button>
      <button type="button" class="pill" data-studio-tab="subtitles">Subtitles</button>
      <button type="button" class="pill" data-studio-tab="export">Export</button>
      <button type="button" class="pill" data-studio-tab="footage">Footage</button>
    </div>
    <div class="studio-tab" data-studio-panel="prepare">
      {prepare_banner(prepare_status)}
      {prepare_html or '<section class="panel"><p class="hint">Prepare is not available until a Page is open.</p></section>'}
    </div>
    <div class="studio-tab" data-studio-panel="clips" hidden>
      <section class="panel"><h2>Clip editor</h2>
        {clip_editor_html(clip_draft, clips, clip_videos, clip_duration_ms, drafts)}
      </section>
    </div>
    <div class="studio-tab" data-studio-panel="ideas" hidden>
      <section class="panel"><h2>AI ideas</h2>
        {ideas_editor_html(clip_draft, ideas)}
      </section>
    </div>
    <div class="studio-tab" data-studio-panel="repurpose" hidden>
      <section class="panel"><h2>Repurpose</h2>
        {repurpose_editor_html(clip_draft, repurpose_sources, repurpose_networks)}
      </section>
    </div>
    <div class="studio-tab" data-studio-panel="subtitles" hidden>
      <section class="panel"><h2>Subtitles</h2>
        {subtitle_editor_html(clip_draft, subtitle_text)}
      </section>
    </div>
    <div class="studio-tab" data-studio-panel="export" hidden>
      <section class="panel"><h2>Export preset</h2>
        <p class="hint">Creates a new 9:16 file from the selected draft and points the draft at the export. The original file stays in the library.</p>
        <form method="post" action="/studio/export">
          <label class="field">Draft
            <select name="post_id">
              {''.join(f'<option value="{int(item["row"]["id"])}"{" selected" if clip_draft and int(item["row"]["id"]) == int(clip_draft["id"]) else ""}>{html.escape(clip(item["row"]["hook"] or item["row"]["caption"] or "Draft", 70))}</option>' for item in (drafts or []) if item["row"]["media_kind"] == "video")}
            </select>
          </label>
          <label class="field">Preset
            <select name="preset">
              {''.join(f'<option value="{html.escape(key, quote=True)}">{html.escape(label)} · {html.escape(note)}</option>' for key, label, note in presets.choices())}
            </select>
          </label>
          <p><button type="submit">Export copy</button></p>
        </form>
      </section>
    </div>
    <div class="studio-tab" data-studio-panel="footage" hidden>
      <section class="panel"><h2>Footage</h2>
        <p class="hint">The reel folder is chosen in Planning. Making a draft copies the video; nothing is published until it is scheduled.</p>
        {f'<p class="error">{html.escape(reel_error)}</p>' if reel_error else ''}
        {reel_rows or '<p class="hint">No videos in the reel folder. Set the folder on Planning.</p>'}
      </section>
    </div>
    """
    body += """
    <script>
    (function () {
      var tabs = document.querySelectorAll("[data-studio-tab]");
      var panels = document.querySelectorAll("[data-studio-panel]");
      function show(name) {
        for (var i = 0; i < tabs.length; i++) {
          tabs[i].classList.toggle("on", tabs[i].getAttribute("data-studio-tab") === name);
        }
        for (var j = 0; j < panels.length; j++) {
          panels[j].hidden = panels[j].getAttribute("data-studio-panel") !== name;
        }
      }
      for (var k = 0; k < tabs.length; k++) {
        tabs[k].addEventListener("click", function () {
          show(this.getAttribute("data-studio-tab"));
        });
      }
      show("prepare");
    })();
    </script>
    """
    return page_shell("Reel Studio", body)


def render_schedule(rows, selected_id=None, slots=None, hashtags=None, reel_inbox="", reel_files=None, reel_error=None, good_labels=None, good_weekdays=None, music_dir="", music_volume=80, video_volume=40, music_count=0, music_next="", music_error=None, caption_prompt="", prepare_status=None, queue_notice="", select_all=False, month=False, music_mode="order", caption_notice="", music_mix=False, pick="", listing=None, saved_reel="", saved_music="", browse_notice="", checks=None, network="", prepare_networks=None, has_instagram=True, has_youtube=False, view="", day="", campaigns=None, campaign_filter=""):
    shown = network if network in NETWORK_CHOICES else "all"
    link_network = network if network in NETWORK_CHOICES else ""
    view_mode = view if view in {"week", "month", "day", "list"} else ("month" if month else "week")
    if view_mode == "month":
        month = True
    limited = planner_is_limited(shown, has_youtube)
    net = hidden_network(link_network)
    posts = [post for post in unique_posts(rows) if post_on_network(post, shown)]
    drafts = [post for post in posts if post["row"]["status"] == "draft"]
    running = bool(prepare_status) and prepare_status.get("stage") in {"fill", "prepare"}
    ideas = render_draft_strip(drafts, running, select_all=select_all, selected_id=selected_id, month=month, network=link_network, has_instagram=has_instagram, has_youtube=has_youtube)
    banner = prepare_banner(prepare_status)
    if queue_notice:
        banner += f'<p class="warn">{html.escape(queue_notice)}</p>'
    if browse_notice:
        banner += f'<p class="error">{html.escape(browse_notice)}</p>'
    prepare_tools = render_prepare_tools(
        caption_prompt, prepare_status, music_mode, caption_notice, music_mix, checks,
        network=link_network, prepare_networks=prepare_networks, has_instagram=has_instagram, has_youtube=has_youtube,
    )
    mix = week_mix(posts, 4 if month else 1)
    mix_items = sorted(mix.items(), key=lambda pair: (-pair[1], pair[0]))
    top_bits = "".join(f'<span class="mini">{html.escape(tag)} {count}</span>' for tag, count in mix_items[:3])
    rest_bits = "".join(f'<span class="mini">{html.escape(tag)} {count}</span>' for tag, count in mix_items[3:])
    empty_mix = "Tag a post to see the mix for this month." if month else "Tag a post to see the mix for this week."
    if mix_items:
        mix_row = f'<div class="mix">{top_bits}</div>'
        if rest_bits:
            mix_row += (
                f'<details class="mix-more"><summary>{len(mix_items) - 3} more tags</summary>'
                f'<div class="mix">{rest_bits}</div></details>'
            )
    else:
        mix_row = f'<p class="hint">{empty_mix}</p>'
    good_line = ""
    cards = []
    for post in posts:
        if post["row"]["status"] in {"draft", "cancelled"}:
            continue
        row = post["row"]
        caption = clip(row["caption"], 120) or row["media_kind"] or "Attachment"
        cards.append(
            f"""
            <a class="plan-card {post["accent"]}" href="{schedule_href(row["id"], select_all, month, network=link_network)}">
              {plan_thumb(post)}
              <div>
                <div class="plan-main">
                  <span class="status {html.escape(row["status"])}">{html.escape(row["status"])}</span>
                  {network_badges(row)}
                  {audience_marks(row)}
                  <span class="muted">{html.escape(format_ist(row["publish_at"]))}</span>
                  {result_bits(post)}
                </div>
                <strong>{html.escape(caption)}</strong>
              </div>
            </a>
            """
        )
    list_html = "".join(cards) if cards else '<p class="hint">No scheduled posts yet.</p>'
    slot_value = html.escape(", ".join(slots or []))
    hash_rows = []
    for item in hashtags or []:
        hash_rows.append(
            f'<div class="reel-row"><span><strong>{html.escape(item["name"])}</strong><br><span class="hint">{html.escape(clip(item["body"], 80))}</span></span>'
            f'<form method="post" action="/hashtags"><input type="hidden" name="action" value="delete">{net}<input type="hidden" name="set_id" value="{int(item["id"])}"><button class="quiet" type="submit">Delete</button></form></div>'
        )
    reel_root, _reel_root_error = safe_reel_root(reel_inbox) if reel_inbox else (None, None)
    reel_rows = []
    for name in reel_files or []:
        thumb = reel_thumb(reel_root, name) if reel_root else ""
        reel_rows.append(
            f'<div class="reel-row"><span class="reel-file">{thumb}<span>{html.escape(name)}</span></span>'
            f'<form method="post" action="/planner/settings"><input type="hidden" name="action" value="draft_reel">{net}<input type="hidden" name="filename" value="{html.escape(name)}"><button class="pill" type="submit" aria-label="Make draft from {html.escape(name, quote=True)}">Make draft</button></form></div>'
        )
    reel_note = f'<p class="error">{html.escape(reel_error)}</p>' if reel_error else ""
    mix_checked = " checked" if music_mix else ""
    kept = ""
    if str(selected_id or "").isdigit():
        kept += f'<input type="hidden" name="post" value="{int(selected_id)}">'
    if select_all:
        kept += '<input type="hidden" name="select" value="all">'
    if month:
        kept += '<input type="hidden" name="view" value="month">'
    kept += net
    browse_forms = (
        f'<form id="reel-browse" method="post" action="/planner/browse"><input type="hidden" name="target" value="reel">{kept}</form>'
        f'<form id="music-browse" method="post" action="/planner/browse"><input type="hidden" name="target" value="music">{kept}</form>'
    )
    browser = render_browser(
        pick,
        listing,
        selected_id,
        select_all,
        month,
        saved_reel if pick == "reel" else saved_music,
        link_network,
    ) if pick in {"reel", "music"} and listing else ""
    reel_browser = browser if pick == "reel" else ""
    music_browser = browser if pick == "music" else ""
    reel_list = "" if pick == "reel" else ("".join(reel_rows) or '<p class="hint">No videos listed.</p>')
    choice_hint = music_choice_hint(music_mode) if music_mix else "Saved for when mixing is on."
    prepare_html, prompt_html = prepare_tools.split("<!-- tool-split -->", 1)
    stage = str((prepare_status or {}).get("stage") or "")
    slots_html = f"""
      <section class="panel">
        <h2>Posting slots</h2>
        <p class="hint">India times. Prepare uses these saved times. Create post can use the next open slot.</p>
        <form method="post" action="/planner/settings">
          <input type="hidden" name="action" value="slots">
          {net}
          <label class="field">Times
            <input type="text" name="slots" placeholder="10:00, 18:00" value="{slot_value}">
          </label>
          <button class="pill" type="submit">Save slots</button>
          <a class="pill" href="/compose?slot=next">Next slot</a>
        </form>
      </section>
    """
    hash_html = f"""
      <section class="panel">
        <h2>Hashtag sets</h2>
        <p class="hint">Saved lines you can insert while writing a caption.</p>
        {''.join(hash_rows) or '<p class="hint">No sets yet.</p>'}
        <form method="post" action="/hashtags">
          <input type="hidden" name="action" value="save">
          {net}
          <label class="field">Name
            <input type="text" name="name" maxlength="40">
          </label>
          <label class="field">Hashtags
            <textarea name="body" maxlength="500"></textarea>
          </label>
          <button class="pill" type="submit">Save set</button>
        </form>
      </section>
    """
    reel_html = f"""
      <section class="panel">
        <h2>Reel folder</h2>
        <p class="hint">Browse opens a window for folders in your home directory and on mounted drives. The chosen folder fills the box and is stored when you press Save folder. Making a draft copies the video. A song is mixed in only when Mix a song into each reel is on for this Page. Nothing is published until you schedule it.</p>
        {reel_note}
        <form method="post" action="/planner/settings">
          <input type="hidden" name="action" value="inbox">
          {net}
          <div class="path-line">
            <label class="field">Folder
              <input type="text" name="reel_inbox" value="{html.escape(reel_inbox or "")}">
            </label>
            <button class="pill" type="submit" form="reel-browse">Browse</button>
          </div>
          <button class="pill" type="submit">Save folder</button>
        </form>
        {reel_browser}
        {reel_list}
      </section>
    """
    music_html = f"""
      <section class="panel">
        <h2>Music</h2>
        <p class="hint">Browse opens a window for folders in your home directory and on mounted drives. Save music stores the folder. When mixing is on, Prepare mixes one song into each reel and saves that copy for Instagram and Facebook.</p>
        {f'<p class="error">{html.escape(music_error)}</p>' if music_error else ''}
        <form method="post" action="/planner/settings">
          <input type="hidden" name="action" value="music">
          {net}
          <label class="field"><input type="checkbox" name="music_mix" value="1"{mix_checked}> Mix a song into each reel</label>
          {music_choice_html(music_mode)}
          <p class="hint">{html.escape(choice_hint)}</p>
          <div class="path-line">
            <label class="field">Folder
              <input type="text" name="music_dir" value="{html.escape(music_dir or "")}">
            </label>
            <button class="pill" type="submit" form="music-browse">Browse</button>
          </div>
          <div class="tool-row">
            <label class="field">Song volume
              <input type="number" name="music_volume" min="0" max="100" value="{int(music_volume)}">
            </label>
            <label class="field">Original volume
              <input type="number" name="video_volume" min="0" max="100" value="{int(video_volume)}">
            </label>
          </div>
          <button class="pill" type="submit">Save music</button>
        </form>
        {music_browser}
        {music_folder_hint(music_mode, music_dir, music_next, music_count, music_mix)}
      </section>
    """
    folds = "".join((
        tool_fold("Posting slots", slots_html, False),
        tool_fold("Hashtag sets", hash_html, False),
        tool_fold("Reel folder", reel_html, pick == "reel" or bool(reel_error)),
        tool_fold("Music", music_html, pick == "music" or bool(music_error)),
        tool_fold("Campaigns", render_campaign_panel(campaigns or [], campaign_filter, view_mode, day, link_network), False),
    ))
    if view_mode == "day":
        calendar = '<div class="calendar-block">' + render_day(posts, day, link_network) + "</div><!-- /calendar -->"
    elif view_mode == "list":
        calendar = '<div class="calendar-block">' + render_list(posts, 30, link_network) + "</div><!-- /calendar -->"
    else:
        calendar = (
            '<div class="calendar-block">'
            + render_week(posts, good_weekdays, select_all, 4 if month else 1, link_network)
            + "</div><!-- /calendar -->"
        )
    body = f"""
    <div class="page-head">
      <div>
        <h1>Planning</h1>
        <p class="hint">Click a day name to schedule then. Click a post to open it. Drag a draft or a queued post onto another day. Its clock time stays. India time.</p>
        {network_strip(shown, "plan", selected_id, month)}
      </div>
    </div>
    {banner}
    {render_schedule_limit(shown) if limited else ""}
    <div class="plan-board">
      <div class="plan-calendar">
        <div class="view-head">
          <div>
            <h2>{'This month' if view_mode == 'month' else 'Day' if view_mode == 'day' else 'Upcoming' if view_mode == 'list' else 'This week'}</h2>
            {f'<p class="hint">{html.escape(planner_monday().strftime("%d %b"))} – {html.escape((planner_monday() + timedelta(days=27)).strftime("%d %b"))}</p>' if view_mode == 'month' else ''}
            {f'<p class="hint">{html.escape(day or "")}</p>' if view_mode == 'day' and day else ''}
          </div>
          <div class="row" style="gap:8px">
            <a class="pill" href="/studio">Prepare in Studio</a>
            <div class="draft-tools">
              <a class="{"pill on" if view_mode == 'week' else "pill"}" href="{schedule_href(selected_id, select_all, False, network=link_network)}">Week</a>
              <a class="{"pill on" if view_mode == 'month' else "pill"}" href="{schedule_href(selected_id, select_all, True, network=link_network)}">Month</a>
              <a class="{"pill on" if view_mode == 'day' else "pill"}" href="/schedule?view=day&day={datetime.now(IST).date().isoformat()}{('&network=' + link_network) if link_network else ''}">Day</a>
              <a class="{"pill on" if view_mode == 'list' else "pill"}" href="/schedule?view=list{('&network=' + link_network) if link_network else ''}">List</a>
            </div>
          </div>
        </div>
        {mix_row}
        {calendar}
      </div>
      <section class="plan-posts">
        <details class="posts-fold">
          <summary><span class="section-label">All posts</span> <span class="mini">{len([post for post in posts if post["row"]["status"] not in {"draft", "cancelled"}])}</span></summary>
          <div class="post-list-fold">{list_html}</div>
        </details>
      </section>
      <div class="plan-rail">
        {render_side_panel(posts, selected_id, month, link_network, has_instagram, has_youtube, campaigns)}
        {"" if limited else f'''<section class="drafts">
          <h2>Drafts</h2>
          {ideas}
        </section>
        {browse_forms}
        {folds}'''}
      </div>
    </div>
    """
    return page_shell("Planning", body + DRAG_SCRIPT)


def parse_request_body(content_type, raw, multi=False):
    if "multipart/form-data" not in (content_type or ""):
        parsed = parse_qs(raw.decode(), keep_blank_values=True)
        return parsed, ([] if multi else None)
    message = email.message_from_bytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + raw,
        policy=policy.default,
    )
    if not message.is_multipart():
        raise ValueError("Could not read that form.")
    fields = {}
    uploads = []
    for part in message.iter_parts():
        if "form-data" not in (part.get("Content-Disposition") or ""):
            continue
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename and payload:
            uploads.append({"filename": Path(filename).name, "data": payload, "type": part.get_content_type()})
        elif name:
            fields.setdefault(name, []).append(payload.decode(errors="replace"))
    if multi:
        return fields, uploads
    return fields, (uploads[-1] if uploads else None)


def valid_upload_content(upload):
    """Check the bytes, not just the extension, for browser uploads."""
    extension = Path(upload["filename"]).suffix.lower()
    kind = media_kind_for(upload["filename"])
    data = upload.get("data") or b""
    if kind == "image":
        sniffed = image_extension(upload.get("type") or "", data)
        if extension in {".jpg", ".jpeg"}:
            return sniffed == ".jpg"
        return sniffed == extension
    if kind == "video":
        return len(data) >= 12 and data[4:8] == b"ftyp"
    return False


def save_upload(upload, validate=False):
    MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
    extension = Path(upload["filename"]).suffix.lower()
    kind = media_kind_for(upload["filename"])
    if kind is None:
        raise ValueError("Use a jpg, png, or webp image, or an mp4 or mov video.")
    if len(upload["data"]) > MAX_UPLOAD:
        raise ValueError("That file is larger than 100 MB.")
    if validate and not valid_upload_content(upload):
        raise ValueError("That file is not a valid image or video.")
    stored = secrets.token_hex(8) + extension
    path = MEDIA_DIR / stored
    path.write_bytes(upload["data"])
    os.chmod(path, 0o600)
    return stored, kind


def delete_media(stored_name, db=None, except_id=None):
    if not stored_name:
        return
    safe = Path(stored_name).name
    if db is not None:
        rows = db.execute("SELECT id FROM post WHERE media_path = ?", (safe,)).fetchall()
        if any(row["id"] != except_id for row in rows):
            return
    path = MEDIA_DIR / safe
    if path.is_file():
        path.unlink()
    if db is not None:
        db.execute("DELETE FROM media_file WHERE name = ?", (safe,))
        db.commit()


def insight_number(metric):
    total = metric.get("total_value")
    if isinstance(total, dict) and isinstance(total.get("value"), (int, float)) and not isinstance(total.get("value"), bool):
        return int(total["value"])
    values = metric.get("values") or []
    amount = 0
    seen = False
    for item in values:
        value = item.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            amount += int(value)
            seen = True
    return amount if seen else None


def insight_float(metric):
    total = metric.get("total_value")
    if isinstance(total, dict) and isinstance(total.get("value"), (int, float)) and not isinstance(total.get("value"), bool):
        return float(total["value"])
    for item in metric.get("values") or []:
        value = item.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def graph_optional(path, params, timeout=120):
    try:
        return graph(path, params, timeout=timeout), None
    except RuntimeError as error:
        return None, str(error)


def thumb_digest(key):
    return hashlib.sha256(key.encode()).hexdigest()[:20]


def thumb_file(key):
    if not THUMB_DIR.is_dir():
        return None
    digest = thumb_digest(key)
    for extension in (".jpg", ".png", ".webp"):
        path = THUMB_DIR / (digest + extension)
        if path.is_file() and path.stat().st_size >= 32:
            return path.name
    return None


def image_extension(content_type, data):
    if data.startswith(b"\xff\xd8"):
        sniffed = ".jpg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        sniffed = ".png"
    elif len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        sniffed = ".webp"
    else:
        return None
    declared = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
    }.get(content_type)
    if declared is not None and declared != sniffed:
        return None
    return sniffed


def cache_picture(url, key):
    if not url or not str(url).startswith("https://") or not key:
        return None
    saved = thumb_file(key)
    if saved:
        return saved
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urlopen(request, timeout=30) as response:
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            data = response.read(MAX_THUMB + 1)
    except (HTTPError, URLError, TimeoutError, OSError):
        return None
    extension = image_extension(content_type, data)
    if extension is None or len(data) < 32 or len(data) > MAX_THUMB:
        return None
    THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
    name = thumb_digest(key) + extension
    path = THUMB_DIR / name
    path.write_bytes(data)
    os.chmod(path, 0o600)
    return name


def network_picture(network, remote_id, token):
    if not remote_id:
        return None
    if network == "instagram":
        payload, _error = graph_optional(
            remote_id,
            {"fields": "media_type,thumbnail_url,media_url", "access_token": token},
        )
        if not payload:
            payload, _error = graph_optional(
                remote_id,
                {"fields": "media_type,thumbnail_url", "access_token": token},
            )
        if not payload:
            return None
        if payload.get("media_type") in {"VIDEO", "REELS"}:
            urls = [payload.get("thumbnail_url")]
        else:
            urls = [payload.get("media_url"), payload.get("thumbnail_url")]
    else:
        payload, _error = graph_optional(
            remote_id,
            {"fields": "full_picture,picture", "access_token": token},
        )
        if not payload:
            payload, _error = graph_optional(
                remote_id,
                {"fields": "picture", "access_token": token},
            )
        urls = [(payload or {}).get("full_picture"), (payload or {}).get("picture")]
        if not any(urls):
            picture, _error = graph_optional(
                f"{remote_id}/picture",
                {"redirect": "false", "access_token": token},
            )
            data = (picture or {}).get("data") or {}
            if not data.get("is_silhouette"):
                urls.append(data.get("url"))
    key = f"{network}:{remote_id}"
    for url in urls:
        saved = cache_picture(url, key)
        if saved:
            return saved
    return None


def thumb_img(name, large=False):
    if not name or not re.fullmatch(r"[0-9a-f]{20}\.(jpg|png|webp)", name):
        return ""
    css = ' class="thumb"' if large else ""
    return f'<img{css} src="/thumbs/{name}" alt="">'


def video_still(path, key, allowed_parent):
    saved = thumb_file(key)
    if saved:
        return saved
    path = Path(path).resolve()
    parent = Path(allowed_parent).resolve()
    if path.parent != parent or not path.is_file() or media_kind_for(path.name) != "video":
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    with THUMB_LOCK:
        saved = thumb_file(key)
        if saved:
            return saved
        THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
        dest = THUMB_DIR / (thumb_digest(key) + ".jpg")
        tmp = THUMB_DIR / ("." + thumb_digest(key) + ".jpg")
        for seek in ("1", "0"):
            try:
                subprocess.run(
                    [
                        ffmpeg,
                        "-nostdin",
                        "-y",
                        "-ss",
                        seek,
                        "-i",
                        str(path),
                        "-frames:v",
                        "1",
                        "-update",
                        "1",
                        "-vf",
                        "scale=480:-2",
                        "-q:v",
                        "5",
                        str(tmp),
                    ],
                    check=True,
                    timeout=20,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (subprocess.SubprocessError, OSError):
                if tmp.is_file():
                    tmp.unlink()
                continue
            data = tmp.read_bytes() if tmp.is_file() else b""
            if data.startswith(b"\xff\xd8") and 32 <= len(data) <= MAX_THUMB:
                tmp.replace(dest)
                os.chmod(dest, 0o600)
                return dest.name
            if tmp.is_file():
                tmp.unlink()
        return None


def reel_thumb(root, filename):
    safe = Path(filename or "").name
    if safe != (filename or "") or root is None:
        return ""
    path = (Path(root) / safe).resolve()
    parent = Path(root).resolve()
    if path.parent != parent or not path.is_file():
        return ""
    stat = path.stat()
    key = f"reel:{path}:{stat.st_mtime_ns}:{stat.st_size}"
    return thumb_img(video_still(path, key, parent) or "")


POST_WINDOW_DAYS = 30
POST_FETCH_CAP = 40


def window_items(path, token, field_sets, time_key):
    """Newest posts inside 30 days, at most 40. An older post ends the walk."""
    last_error = None
    cutoff = datetime.now(timezone.utc) - timedelta(days=POST_WINDOW_DAYS)
    for fields in field_sets:
        params = {"fields": fields, "limit": "25", "access_token": token}
        payload, error = graph_optional(path, params)
        if payload is None:
            last_error = error
            continue
        collected = []
        seen = set()
        while True:
            stop = False
            before = len(collected)
            for item in payload.get("data") or []:
                moment = parse_iso(item.get(time_key)) if item.get(time_key) else None
                if moment is not None and moment < cutoff:
                    stop = True
                    break
                ident = str(item.get("id") or "")
                if ident and ident in seen:
                    continue
                if ident:
                    seen.add(ident)
                collected.append(item)
                if len(collected) >= POST_FETCH_CAP:
                    stop = True
                    break
            if stop or len(collected) == before:
                return collected, None
            after = ((payload.get("paging") or {}).get("cursors") or {}).get("after")
            if not after or after == params.get("after") or not (payload.get("data") or []):
                return collected, None
            params = {"fields": fields, "limit": "25", "after": after, "access_token": token}
            payload, error = graph_optional(path, params)
            if payload is None:
                return collected, None
    return [], last_error


def posted_stamp(value):
    moment = parse_iso(value) if value else None
    if moment is None:
        return ""
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def recent_facebook_posts(page_id, token):
    fields = "id,message,created_time,permalink_url,full_picture,picture"
    items, error = window_items(
        f"{page_id}/published_posts",
        token,
        (
            fields + ",shares,reactions.summary(true),comments.summary(true)",
            fields,
            "id,message,created_time,permalink_url",
        ),
        "created_time",
    )
    if error and not items:
        return [], error
    posts = []
    for item in items:
        reactions = ((item.get("reactions") or {}).get("summary") or {}).get("total_count")
        comments = ((item.get("comments") or {}).get("summary") or {}).get("total_count")
        thumb = None
        if item.get("id"):
            key = f"facebook:{item['id']}"
            thumb = cache_picture(item.get("full_picture"), key) or cache_picture(item.get("picture"), key)
        share_count = (item.get("shares") or {}).get("count") if isinstance(item.get("shares"), dict) else None
        posts.append(
            {
                "id": item.get("id") or "",
                "caption": item.get("message") or "",
                "at": posted_stamp(item.get("created_time")),
                "when": format_ist(item.get("created_time")),
                "link": item.get("permalink_url"),
                "likes": reactions,
                "comments": comments,
                "shares": share_count if isinstance(share_count, int) else None,
                "thumb": thumb,
            }
        )
    return posts, None


def recent_instagram_posts(ig_id, token):
    base = "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink"
    items, error = window_items(
        f"{ig_id}/media",
        token,
        (base + ",thumbnail_url,media_url", "id,caption,media_type,timestamp,like_count,comments_count,permalink"),
        "timestamp",
    )
    if error and not items:
        return [], error
    posts = []
    for item in items:
        product = (item.get("media_product_type") or "").upper()
        media_type = (item.get("media_type") or "").upper()
        if product == "REELS" or media_type in {"VIDEO", "REELS"}:
            picture = item.get("thumbnail_url")
            media_kind = "reel"
        else:
            picture = item.get("media_url") or item.get("thumbnail_url")
            media_kind = "image" if media_type in {"IMAGE", "CAROUSEL_ALBUM"} else ""
        posts.append(
            {
                "id": item.get("id") or "",
                "caption": item.get("caption") or item.get("media_type") or "",
                "at": posted_stamp(item.get("timestamp")),
                "when": format_ist(item.get("timestamp")),
                "link": item.get("permalink"),
                "likes": item.get("like_count"),
                "comments": item.get("comments_count"),
                "media_kind": media_kind,
                "thumb": cache_picture(picture, f"instagram:{item['id']}") if item.get("id") else None,
            }
        )
    return posts, None


def summed_metric(path, token, metric, since, until, extra=None):
    params = {
        "metric": metric,
        "period": "day",
        "since": str(since),
        "until": str(until),
        "access_token": token,
    }
    if extra:
        params.update(extra)
    payload, error = graph_optional(path, params)
    if payload is None:
        return None, error
    data = payload.get("data") or []
    if not data:
        return None, None
    return insight_number(data[0]), None


def insight_map(payload):
    found = {}
    for item in (payload or {}).get("data") or []:
        name = item.get("name")
        number = insight_number(item)
        if name and number is not None:
            found[name] = number
    return found


def media_numbers(path, token, metric):
    attempts = (
        {"metric": metric, "access_token": token},
        {"metric": metric, "period": "lifetime", "metric_type": "total_value", "access_token": token},
    )
    for params in attempts:
        payload, _error = graph_optional(path, params)
        found = insight_map(payload)
        if found:
            return found
    return {}


def attach_post_results(posts, network, token):
    for post in posts or []:
        remote_id = str(post.get("id") or "")
        if not remote_id:
            continue
        if network == "instagram":
            found = media_numbers(f"{remote_id}/insights", token, "reach,saved,shares")
            if "reach" in found:
                post["reach"] = found["reach"]
            if "saved" in found:
                post["saves"] = found["saved"]
            if "shares" in found:
                post["shares"] = found["shares"]
            viewed = media_numbers(f"{remote_id}/insights", token, "views")
            if "views" not in viewed:
                viewed = media_numbers(f"{remote_id}/insights", token, "plays")
            if "views" in viewed:
                post["views"] = viewed["views"]
            elif "plays" in viewed:
                post["views"] = viewed["plays"]
            if post.get("media_kind") == "reel":
                timing = media_numbers(
                    f"{remote_id}/insights",
                    token,
                    "ig_reels_avg_watch_time,ig_reels_video_view_total_time,follows",
                )
                if "ig_reels_avg_watch_time" in timing:
                    post["avg_watch_ms"] = timing["ig_reels_avg_watch_time"]
                if "ig_reels_video_view_total_time" in timing:
                    post["watch_ms"] = timing["ig_reels_video_view_total_time"]
                if "follows" in timing:
                    post["follows"] = timing["follows"]
                for params in (
                    {"metric": "reels_skip_rate", "access_token": token},
                    {"metric": "reels_skip_rate", "period": "lifetime", "metric_type": "total_value", "access_token": token},
                ):
                    payload, _error = graph_optional(f"{remote_id}/insights", params)
                    data = (payload or {}).get("data") or []
                    rate = insight_float(data[0]) if data else None
                    if rate is not None:
                        post["skip_rate"] = rate
                        break
            continue
        if post.get("shares") is None:
            payload, _error = graph_optional(remote_id, {"fields": "shares", "access_token": token})
            count = ((payload or {}).get("shares") or {}).get("count")
            if isinstance(count, int):
                post["shares"] = count
        found = media_numbers(f"{remote_id}/insights", token, "post_impressions_unique")
        if "post_impressions_unique" in found:
            post["reach"] = found["post_impressions_unique"]
        viewed = media_numbers(f"{remote_id}/insights", token, "post_media_view")
        if "post_media_view" not in viewed:
            viewed = media_numbers(f"{remote_id}/insights", token, "post_impressions")
        if "post_media_view" in viewed:
            post["views"] = viewed["post_media_view"]
        elif "post_impressions" in viewed:
            post["views"] = viewed["post_impressions"]


def remember_delta(block, key, delta):
    if not isinstance(delta, int) or not isinstance(block.get(key), int):
        return
    block.setdefault("deltas", {})[key] = delta


def window_delta(path, token, metric, until, extra=None):
    week = 7 * 24 * 3600
    current, _current_error = summed_metric(path, token, metric, until - week, until, extra)
    previous, _previous_error = summed_metric(path, token, metric, until - 2 * week, until - week, extra)
    if current is None or previous is None:
        return None
    return int(current) - int(previous)


def series_delta(path, token, metric):
    until = int(time.time())
    since = until - 8 * 24 * 3600
    payload, _error = graph_optional(
        path,
        {"metric": metric, "period": "day", "since": str(since), "until": str(until), "access_token": token},
    )
    values = ((payload or {}).get("data") or [{}])[0].get("values") or []
    points = []
    for item in values:
        value = item.get("value")
        end = item.get("end_time")
        if isinstance(value, (int, float)) and end and parse_iso(end) is not None:
            points.append((parse_iso(end), int(value)))
    if len(points) < 2:
        return None
    points.sort(key=lambda item: item[0])
    latest_moment, latest = points[-1]
    target = latest_moment - timedelta(days=7)
    prior_moment, prior = min(points[:-1], key=lambda item: abs(item[0] - target))
    if abs(prior_moment - target) > timedelta(days=2):
        return None
    return latest - prior


def follower_delta(path, token, metrics):
    for metric in metrics:
        delta = series_delta(path, token, metric)
        if delta is not None:
            return delta
    return None


def breakdown_pairs(payload):
    pairs = []
    data = (payload or {}).get("data") or []
    if not data:
        return pairs
    item = data[0]
    for breakdown in ((item.get("total_value") or {}).get("breakdowns") or []):
        for result in breakdown.get("results") or []:
            dims = [str(dim) for dim in (result.get("dimension_values") or []) if str(dim).strip()]
            value = result.get("value")
            if dims and isinstance(value, (int, float)):
                pairs.append((" · ".join(dims), int(value)))
    if pairs:
        return pairs
    values = item.get("values") or []
    raw = values[-1].get("value") if values else None
    if isinstance(raw, dict):
        for name, count in raw.items():
            if isinstance(count, (int, float)):
                pairs.append((str(name), int(count)))
    return pairs


def top_labels(pairs, limit):
    ranked = sorted(pairs, key=lambda item: item[1], reverse=True)
    return [name for name, _count in ranked[:limit]]


def age_pairs(pairs):
    totals = {}
    for name, count in pairs:
        band = name.split(".", 1)[1] if "." in name else name
        totals[band] = totals.get(band, 0) + count
    return list(totals.items())


def read_audience(path, token, facebook=False):
    if facebook:
        cities, _error = graph_optional(
            path,
            {"metric": "page_fans_city", "period": "lifetime", "access_token": token},
        )
        ages, _age_error = graph_optional(
            path,
            {"metric": "page_fans_gender_age", "period": "lifetime", "access_token": token},
        )
    else:
        base = {
            "metric": "follower_demographics",
            "period": "lifetime",
            "metric_type": "total_value",
            "timeframe": "this_month",
            "access_token": token,
        }
        city_params = dict(base, breakdown="city")
        age_params = dict(base, breakdown="age")
        cities, _error = graph_optional(path, city_params)
        ages, _age_error = graph_optional(path, age_params)
    audience = {
        "cities": top_labels(breakdown_pairs(cities), 3),
        "ages": top_labels(age_pairs(breakdown_pairs(ages)), 2),
    }
    if not audience["cities"] and not audience["ages"]:
        return None
    return audience


def read_online_hours(path, token):
    payload, _error = graph_optional(
        path,
        {"metric": "online_followers", "period": "lifetime", "access_token": token},
    )
    counts = {}
    for item in (payload or {}).get("data") or []:
        values = item.get("values") or []
        raw = values[-1].get("value") if values else None
        if not isinstance(raw, dict):
            continue
        for hour, count in raw.items():
            if str(hour).isdigit() and isinstance(count, (int, float)) and not isinstance(count, bool):
                counts[int(hour) % 24] = int(count)
    if not counts or max(counts.values()) <= 0:
        return []
    ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:3]
    return [f"{hour:02d}:00" for hour, _count in ranked]


def take_recent(block, posts, error, token, network, page_id, ig_username):
    block["posts"] = []
    if error:
        block["errors"].append(error)
        return
    if posts:
        block["month"] = posts
    shown = list(posts[:6])
    block["posts"] = shown
    attach_post_results(posts, network, token)
    targets = list(shown)
    best, _rest = split_best(posts)
    if best is not None and all(best is not item for item in shown):
        targets.append(best)
    note = attach_comment_threads(targets, network, token, page_id, ig_username)
    if note:
        block["comment_note"] = note


def fetch_analytics(row):
    if account_platform(row) != "facebook":
        raise RuntimeError(f"{platform_label(account_platform(row))} analytics are not built yet.")
    until = int(time.time())
    since = until - 29 * 24 * 3600
    facebook = {"errors": [], "views_label": "Views", "interactions_label": "Interactions"}
    page, error = graph_optional(
        row["page_id"],
        {"fields": "name,followers_count,fan_count", "access_token": row["page_token"]},
    )
    if error:
        facebook["errors"].append(error)
    elif page:
        facebook["followers"] = page.get("followers_count")
        if facebook["followers"] is None:
            facebook["followers"] = page.get("fan_count")
    views, error = summed_metric(f"{row['page_id']}/insights", row["page_token"], "page_media_view", since, until)
    if error:
        facebook["errors"].append(error)
    facebook["views"] = views
    interactions, error = summed_metric(f"{row['page_id']}/insights", row["page_token"], "page_post_engagements", since, until)
    if error:
        facebook["errors"].append(error)
    facebook["interactions"] = interactions
    insights = f"{row['page_id']}/insights"
    remember_delta(facebook, "views", window_delta(insights, row["page_token"], "page_media_view", until))
    remember_delta(facebook, "interactions", window_delta(insights, row["page_token"], "page_post_engagements", until))
    remember_delta(facebook, "followers", follower_delta(insights, row["page_token"], ("page_follows", "page_fans")))
    audience = read_audience(insights, row["page_token"], facebook=True)
    if audience:
        facebook["audience"] = audience
    posts, error = recent_facebook_posts(row["page_id"], row["page_token"])
    take_recent(facebook, posts, error, row["page_token"], "facebook", row["page_id"], row.get("ig_username"))
    # Page insight totals are withheld until the Page has 100 likes. An empty result is not an error.
    followers = facebook.get("followers")
    if isinstance(followers, int) and followers < 100 and facebook.get("views") is None and facebook.get("interactions") is None:
        facebook["note"] = "Facebook only returns view and interaction totals for Pages with at least 100 likes. Recent posts are still listed."

    instagram = None
    if row["ig_user_id"]:
        instagram = {"errors": [], "views_label": "Views", "interactions_label": "Interactions"}
        profile, error = graph_optional(
            row["ig_user_id"],
            {"fields": "username,followers_count", "access_token": row["page_token"]},
        )
        if error:
            instagram["errors"].append(error)
        elif profile:
            instagram["followers"] = profile.get("followers_count")
        extra = {"metric_type": "total_value"}
        for key, metric in (("reach", "reach"), ("views", "views"), ("interactions", "total_interactions")):
            value, metric_error = summed_metric(
                f"{row['ig_user_id']}/insights",
                row["page_token"],
                metric,
                since,
                until,
                extra,
            )
            instagram[key] = value
            if metric_error:
                instagram["errors"].append(metric_error)
            remember_delta(
                instagram,
                key,
                window_delta(f"{row['ig_user_id']}/insights", row["page_token"], metric, until, extra),
            )
        remember_delta(
            instagram,
            "followers",
            follower_delta(f"{row['ig_user_id']}/insights", row["page_token"], ("follower_count",)),
        )
        audience = read_audience(f"{row['ig_user_id']}/insights", row["page_token"])
        if audience:
            instagram["audience"] = audience
        online = read_online_hours(f"{row['ig_user_id']}/insights", row["page_token"])
        if online:
            instagram["online_hours"] = online
        posts, error = recent_instagram_posts(row["ig_user_id"], row["page_token"])
        take_recent(instagram, posts, error, row["page_token"], "instagram", row["page_id"], row.get("ig_username"))
    return {"facebook": facebook, "instagram": instagram, "errors": []}


def stat_value(post, key):
    value = post.get(key)
    if isinstance(value, bool) or value is None:
        return None
    if key == "skip_rate" and isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (int, float)):
        return int(value)
    return None


def record_post_stats(db, payload, account_id):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).replace(microsecond=0).isoformat()
    db.execute("DELETE FROM post_stat WHERE posted_at != '' AND posted_at < ?", (cutoff,))
    owner = db.execute("SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)).fetchone()
    workspace_id = int(owner["workspace_id"] or 1) if owner else 1
    moment = now_iso()
    for network in ("facebook", "instagram"):
        block = payload.get(network) or {}
        for post in (block.get("month") or block.get("posts") or []):
            remote_id = str(post.get("id") or "")
            if not remote_id:
                continue
            values = (
                int(account_id),
                workspace_id,
                network,
                remote_id,
                str(post.get("at") or ""),
                clip(post.get("caption"), 180),
                str(post.get("link") or "")[:300],
                stat_value(post, "views"),
                stat_value(post, "reach"),
                stat_value(post, "likes"),
                stat_value(post, "comments"),
                stat_value(post, "saves"),
                stat_value(post, "shares"),
                stat_value(post, "avg_watch_ms"),
                stat_value(post, "watch_ms"),
                stat_value(post, "skip_rate"),
                stat_value(post, "follows"),
                str(post.get("media_kind") or ""),
                moment,
            )
            db.execute(
                """
                INSERT INTO post_stat (
                    account_id, workspace_id, network, remote_id, posted_at, caption, link,
                    views, reach, likes, comments, saves, shares,
                    avg_watch_ms, watch_ms, skip_rate, follows, media_kind, fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, network, remote_id) DO UPDATE SET
                    posted_at = CASE WHEN excluded.posted_at != '' THEN excluded.posted_at ELSE post_stat.posted_at END,
                    caption = CASE WHEN excluded.caption != '' THEN excluded.caption ELSE post_stat.caption END,
                    link = CASE WHEN excluded.link != '' THEN excluded.link ELSE post_stat.link END,
                    views = COALESCE(excluded.views, post_stat.views),
                    reach = COALESCE(excluded.reach, post_stat.reach),
                    likes = COALESCE(excluded.likes, post_stat.likes),
                    comments = COALESCE(excluded.comments, post_stat.comments),
                    saves = COALESCE(excluded.saves, post_stat.saves),
                    shares = COALESCE(excluded.shares, post_stat.shares),
                    avg_watch_ms = COALESCE(excluded.avg_watch_ms, post_stat.avg_watch_ms),
                    watch_ms = COALESCE(excluded.watch_ms, post_stat.watch_ms),
                    skip_rate = COALESCE(excluded.skip_rate, post_stat.skip_rate),
                    follows = COALESCE(excluded.follows, post_stat.follows),
                    media_kind = CASE WHEN excluded.media_kind != '' THEN excluded.media_kind ELSE post_stat.media_kind END,
                    fetched_at = excluded.fetched_at
                """,
                values,
            )


def store_analytics(db, payload, account_id=None):
    if account_id is None:
        account_id = selected_account_id(db) or 1
    owner = db.execute("SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)).fetchone()
    workspace_id = int(owner["workspace_id"] or 1) if owner else 1
    db.execute(
        """
        INSERT INTO metric_snapshot (id, workspace_id, payload_json, fetched_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            workspace_id = excluded.workspace_id,
            payload_json = excluded.payload_json,
            fetched_at = excluded.fetched_at
        """,
        (int(account_id), workspace_id, json.dumps(payload), now_iso()),
    )
    record_metric_points(db, payload, account_id)
    record_post_stats(db, payload, account_id)
    db.commit()


def record_metric_points(db, payload, account_id=None):
    if account_id is None:
        account_id = selected_account_id(db) or 1
    moment = now_iso()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).replace(microsecond=0).isoformat()
    db.execute("DELETE FROM metric_point WHERE fetched_at < ?", (cutoff,))
    owner = db.execute("SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)).fetchone()
    workspace_id = int(owner["workspace_id"] or 1) if owner else 1
    for network in ("facebook", "instagram", "youtube"):
        block = payload.get(network) or {}
        if not block:
            continue
        values = [block.get(key) for key in ("followers", "views", "interactions", "reach")]
        if not any(isinstance(value, int) for value in values):
            continue
        db.execute(
            """
            INSERT INTO metric_point (
                fetched_at, network, followers, views, interactions, reach, account_id, workspace_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                moment, network,
                *[value if isinstance(value, int) else None for value in values],
                int(account_id), workspace_id,
            ),
        )


def signed_change(latest, prior, label):
    if not isinstance(latest, int) or isinstance(latest, bool):
        return ""
    if not isinstance(prior, int) or isinstance(prior, bool):
        return ""
    return f"{latest - prior:+,} {label}"


def account_week_lines(db, account_id=None):
    lines = []
    for account in list_accounts(db):
        if account_platform(account) != "facebook":
            continue
        if account_id is not None and int(account["id"]) != int(account_id):
            continue
        network = "instagram" if account["ig_user_id"] else "facebook"
        rows = db.execute(
            """
            SELECT fetched_at, followers, views FROM metric_point
            WHERE account_id = ? AND network = ?
            ORDER BY fetched_at
            """,
            (int(account["id"]), network),
        ).fetchall()
        text = "No week yet"
        if rows:
            latest = rows[-1]
            moment = parse_iso(latest["fetched_at"])
            if moment is not None:
                early = (moment - timedelta(days=10)).isoformat()
                late = (moment - timedelta(days=6)).isoformat()
                earlier = [row for row in rows if early <= row["fetched_at"] <= late]
                if earlier:
                    prior = earlier[-1]
                    bits = [
                        signed_change(latest["followers"], prior["followers"], "followers"),
                        signed_change(latest["views"], prior["views"], "views"),
                    ]
                    bits = [bit for bit in bits if bit]
                    if bits:
                        text = " · ".join(bits)
        lines.append({"id": account["id"], "label": account_label(account), "text": text})
    return lines


def own_hashtag_ranks(db, account_id, limit=6):
    since = (datetime.now(timezone.utc) - timedelta(days=POST_WINDOW_DAYS)).replace(microsecond=0).isoformat()
    rows = db.execute(
        """
        SELECT post.id AS post_id, post.tags AS tags, delivery.network AS network,
               post_stat.likes AS likes, post_stat.comments AS comments,
               post_stat.saves AS saves, post_stat.shares AS shares
        FROM post
        JOIN delivery ON delivery.post_id = post.id
        JOIN post_stat ON post_stat.account_id = post.account_id
            AND post_stat.network = delivery.network
            AND post_stat.remote_id = delivery.remote_id
        WHERE post.account_id = ?
          AND delivery.status = 'published'
          AND post.tags != ''
          AND (post_stat.posted_at = '' OR post_stat.posted_at >= ?)
        """,
        (int(account_id), since),
    ).fetchall()
    chosen = {}
    for row in rows:
        current = chosen.get(row["post_id"])
        if current is None or (row["network"] == "instagram" and current["network"] != "instagram"):
            chosen[row["post_id"]] = row
    buckets = {}
    for row in chosen.values():
        score = post_score(dict(row))
        for tag in clean_tags(row["tags"]):
            buckets.setdefault(tag, []).append(score)
    ranked = sorted(
        buckets.items(),
        key=lambda item: (sum(item[1]) / len(item[1]), len(item[1])),
        reverse=True,
    )
    return [(tag, int(round(sum(scores) / len(scores)))) for tag, scores in ranked[:limit]]


def stored_month(db, account_id, network):
    since = (datetime.now(timezone.utc) - timedelta(days=POST_WINDOW_DAYS)).replace(microsecond=0).isoformat()
    rows = db.execute(
        """
        SELECT remote_id, posted_at, caption, link, views, reach, likes, comments, saves, shares,
               avg_watch_ms, watch_ms, skip_rate, follows, media_kind
        FROM post_stat
        WHERE account_id = ? AND network = ? AND (posted_at = '' OR posted_at >= ?)
        ORDER BY posted_at DESC
        """,
        (int(account_id), network, since),
    ).fetchall()
    posts = []
    for row in rows:
        post = {
            "id": row["remote_id"],
            "caption": row["caption"],
            "at": row["posted_at"],
            "when": format_ist(row["posted_at"]) if row["posted_at"] else "",
            "link": row["link"],
            "views": row["views"],
            "reach": row["reach"],
            "likes": row["likes"],
            "comments": row["comments"],
            "saves": row["saves"],
            "shares": row["shares"],
            "avg_watch_ms": row["avg_watch_ms"],
            "watch_ms": row["watch_ms"],
            "skip_rate": row["skip_rate"],
            "follows": row["follows"],
            "media_kind": row["media_kind"],
        }
        posts.append({key: value for key, value in post.items() if value is not None})
    return posts


def stored_reel_hours(db, account_id):
    since = (datetime.now(timezone.utc) - timedelta(days=POST_WINDOW_DAYS)).replace(microsecond=0).isoformat()
    rows = db.execute(
        """
        SELECT posted_at, views, likes, comments FROM post_stat
        WHERE account_id = ? AND network = 'instagram' AND media_kind = 'reel' AND posted_at >= ?
        """,
        (int(account_id), since),
    ).fetchall()
    posts = []
    for row in rows:
        moment = parse_iso(row["posted_at"])
        if moment is None:
            continue
        local = moment.astimezone(IST)
        views = row["views"] if isinstance(row["views"], int) else None
        score = views if views is not None else int(row["likes"] or 0) + int(row["comments"] or 0)
        posts.append({"when": local.strftime("%d %b %Y, %H:%M IST"), "likes": score, "comments": 0})
    labels, weekdays = best_time_summary(posts)
    if not labels:
        return None
    return labels, weekdays


def snapshot_messages(payload):
    messages = list(payload.get("errors") or [])
    for key in ("facebook", "instagram"):
        block = payload.get(key) or {}
        messages.extend(block.get("errors") or [])
    return [str(item) for item in messages if item]


def transient_message(text):
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in TRANSIENT_MARKERS)


def finish_sentence(text):
    cleaned = " ".join(str(text or "").split())
    if cleaned and cleaned[-1] not in ".!?":
        cleaned += "."
    return cleaned


def transient_failure(payload):
    messages = snapshot_messages(payload)
    if not messages:
        return False
    return all(transient_message(message) for message in messages)


def analytics_stale(db, account_id=None):
    if account_id is None:
        account_id = selected_account_id(db) or 1
    row = db.execute(
        "SELECT fetched_at, payload_json FROM metric_snapshot WHERE id = ?",
        (int(account_id),),
    ).fetchone()
    if row is None:
        return True
    age = datetime.now(timezone.utc) - parse_iso(row["fetched_at"])
    if age > ANALYTICS_MAX_AGE:
        return True
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError:
        return True
    return transient_failure(payload) and age > ANALYTICS_RETRY_AGE


EXTERNAL_ID = re.compile(r"[0-9A-Za-z_-]{1,80}")
PENDING_YOUTUBE = "pending_youtube"
EXTERNAL_REFRESH_WINDOW = timedelta(minutes=10)


def login_redirect(platform):
    spec = LOGIN_APPS[platform]
    configured = str(ENV.get(spec["redirect_key"]) or "").strip()
    return configured or spec["redirect_default"]


def missing_login_keys(platform):
    return [key for key in LOGIN_APPS[platform]["keys"] if not str(ENV.get(key) or "").strip()]


def login_setup_html(platform):
    spec = LOGIN_APPS[platform]
    missing = missing_login_keys(platform)
    names = " and ".join(missing) if missing else "the app keys"
    return (
        '<section class="panel">'
        f'<h1>{html.escape(spec["label"])} login</h1>'
        f"<p>Add {html.escape(names)} to the .env file on this computer, then connect again.</p>"
        f'<p class="hint">Register this redirect on that app: {html.escape(login_redirect(platform))}</p>'
        '<p><a href="/connections">Back to Connections</a></p></section>'
    )


def pkce_pair():
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def basic_auth(client_id, secret):
    token = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return f"Basic {token}"


def oauth_error_message(raw):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return scrub(raw) or "The login service did not answer."
    if not isinstance(payload, dict):
        return "The login service did not answer."
    error = payload.get("error")
    if isinstance(error, dict):
        return scrub(error.get("message") or "The login service refused the request.")
    description = payload.get("error_description") or error
    if description:
        return scrub(description)
    return "The login service refused the request."


def open_oauth(request):
    try:
        with urlopen(request, timeout=120) as response:
            raw = response.read().decode(errors="replace")
    except HTTPError as error:
        raise RuntimeError(oauth_error_message(error.read().decode(errors="replace"))) from None
    except URLError as error:
        raise RuntimeError(scrub(error.reason)) from None
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("The login service did not return JSON.") from None
    if isinstance(body, dict) and body.get("error"):
        raise RuntimeError(oauth_error_message(raw))
    return body


def form_post(url, fields, headers=None):
    body = urlencode({key: value for key, value in fields.items() if value is not None}).encode()
    extra = {"Content-Type": "application/x-www-form-urlencoded"}
    if headers:
        extra.update(headers)
    return open_oauth(Request(url, data=body, method="POST", headers=extra))


def bearer_get(url, token, params=None):
    query = f"?{urlencode(params)}" if params else ""
    request = Request(url + query, method="GET", headers={"Authorization": f"Bearer {token}"})
    return open_oauth(request)


def open_exchange(request, timeout=120):
    """Status, lowercase headers, and raw body. An HTTP error stays data, not an exception."""
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            headers = {key.lower(): value for key, value in response.headers.items()}
            return response.status, headers, raw
    except HTTPError as error:
        raw = error.read()
        headers = {key.lower(): value for key, value in (error.headers.items() if error.headers else [])}
        return error.code, headers, raw
    except URLError as error:
        raise RuntimeError(scrub(error.reason)) from None


def state_cookie(name, value):
    return f"{name}={value}; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=600"


def begin_external_login(handler, platform):
    spec = LOGIN_APPS[platform]
    if missing_login_keys(platform):
        handler.send_html(200, page_shell(spec["label"], login_setup_html(platform)))
        return
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": str(ENV[spec["keys"][0]]).strip(),
        "redirect_uri": login_redirect(platform),
        "response_type": "code",
        "scope": spec["scope"],
        "state": state,
    }
    params.update(spec["extra"])
    headers = [("Set-Cookie", state_cookie(spec["state_cookie"], state))]
    verifier_name = spec.get("verifier_cookie")
    if verifier_name:
        verifier, challenge = pkce_pair()
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
        headers.append(("Set-Cookie", state_cookie(verifier_name, verifier)))
    handler.redirect(spec["auth_url"] + "?" + urlencode(params), headers)


def login_declined(handler, platform, query):
    spec = LOGIN_APPS[platform]
    if missing_login_keys(platform):
        handler.send_html(200, page_shell(spec["label"], login_setup_html(platform)))
        return True
    if query.get("error"):
        message = (query.get("error_description") or query.get("error") or ["The login was declined"])[0]
        handler.send_html(400, page_shell("Connect failed", error_page([str(message)[:300]])))
        return True
    state = (query.get("state") or [""])[0]
    saved = handler.cookies().get(spec["state_cookie"])
    if not state or state != saved:
        handler.send_html(400, page_shell("Connect failed", error_page(["The login session did not match. Start again from Connections."])))
        return True
    return False


def exchange_login_code(platform, code, verifier=""):
    spec = LOGIN_APPS[platform]
    client_id = str(ENV[spec["keys"][0]]).strip()
    secret = str(ENV[spec["keys"][1]]).strip()
    fields = {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": login_redirect(platform),
        "client_id": client_id,
    }
    headers = {}
    if spec.get("basic"):
        headers["Authorization"] = basic_auth(client_id, secret)
        fields["code_verifier"] = verifier
    else:
        fields["client_secret"] = secret
    payload = form_post(spec["token_url"], fields, headers or None)
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise RuntimeError(f"{spec['label']} did not return a login.")
    return token, expiry_iso(payload.get("expires_in")), str(payload.get("refresh_token") or "").strip()


def refresh_login_token(platform, refresh_token):
    spec = LOGIN_APPS[platform]
    missing = missing_login_keys(platform)
    if missing:
        raise RuntimeError(f"Add {' and '.join(missing)} to renew this login.")
    client_id = str(ENV[spec["keys"][0]]).strip()
    secret = str(ENV[spec["keys"][1]]).strip()
    fields = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    headers = {}
    if spec.get("basic"):
        headers["Authorization"] = basic_auth(client_id, secret)
    else:
        fields["client_secret"] = secret
    payload = form_post(spec["token_url"], fields, headers or None)
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise RuntimeError(f"{spec['label']} did not return a renewed login.")
    return token, expiry_iso(payload.get("expires_in")), str(payload.get("refresh_token") or "").strip()


def google_identity(token):
    payload = bearer_get("https://www.googleapis.com/oauth2/v3/userinfo", token)
    person_id = str(payload.get("sub") or "").strip()
    name = " ".join(str(payload.get("name") or "").split())[:80]
    if not EXTERNAL_ID.fullmatch(person_id):
        raise RuntimeError("Google did not name this login.")
    return person_id, name or "Google"


def youtube_channels(token):
    channels = []
    page = ""
    for _ in range(3):
        params = {"part": "snippet", "mine": "true", "maxResults": "50"}
        if page:
            params["pageToken"] = page
        payload = bearer_get("https://www.googleapis.com/youtube/v3/channels", token, params)
        for item in payload.get("items") or []:
            channel_id = str(item.get("id") or "").strip()
            snippet = item.get("snippet") or {}
            title = " ".join(str(snippet.get("title") or "").split())[:80]
            handle = str(snippet.get("customUrl") or "").strip().lstrip("@")[:80]
            if EXTERNAL_ID.fullmatch(channel_id) and title:
                channels.append({"id": channel_id, "title": title, "handle": handle})
        page = str(payload.get("nextPageToken") or "")
        if not page:
            break
    return channels


def youtube_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if text.isdigit():
        return int(text)
    return None


def youtube_public_error(error, kind="read"):
    text = " ".join(str(error or "").split())
    lowered = text.casefold()
    if "analytics api" in lowered and ("disabled" in lowered or "has not been used" in lowered or "accessnotconfigured" in lowered):
        return "Turn on the YouTube Analytics API, then refresh."
    if "insufficient" in lowered and "scope" in lowered:
        if kind == "upload":
            return "Reconnect YouTube and allow uploading videos."
        if kind == "analytics":
            return "Reconnect YouTube to load watch time."
        return "Reconnect YouTube and allow View your YouTube account."
    if not text:
        if kind == "upload":
            return "YouTube did not confirm the upload."
        if kind == "analytics":
            return "YouTube did not return watch time."
        return "YouTube did not return numbers."
    return text[:300]


def youtube_thumb_url(snippet):
    thumbs = snippet.get("thumbnails") if isinstance(snippet, dict) else None
    if not isinstance(thumbs, dict):
        return ""
    for name in ("high", "medium", "standard", "default"):
        item = thumbs.get(name)
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if url.startswith("https://"):
            return url
    return ""


def analytics_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return float(value)


def report_cell(headers, row, name, index):
    if name in headers:
        index = headers.index(name)
    if not isinstance(row, list) or index >= len(row):
        return None
    return row[index]


def youtube_report_dates():
    today = datetime.now(IST).date()
    return (today - timedelta(days=29)).isoformat(), today.isoformat()


def attach_youtube_watch(block, token, channel_id):
    """Watch time and 30-day views. A missing permission keeps the numbers already stored."""
    start, end = youtube_report_dates()
    common = {"ids": f"channel=={channel_id}", "startDate": start, "endDate": end}
    try:
        report = bearer_get(
            "https://youtubeanalytics.googleapis.com/v2/reports",
            token,
            {**common, "metrics": "views,estimatedMinutesWatched,averageViewDuration"},
        )
    except RuntimeError as error:
        block["analytics_note"] = youtube_public_error(error, "analytics")
        return
    except Exception as error:
        print("youtube:", scrub(error), file=sys.stderr)
        block["analytics_note"] = "YouTube did not return watch time."
        return
    headers = [str(item.get("name") or "") for item in (report.get("columnHeaders") or []) if isinstance(item, dict)]
    rows = report.get("rows") or []
    if rows:
        views_30 = analytics_number(report_cell(headers, rows[0], "views", 0))
        if views_30 is not None:
            block["views_30"] = int(views_30)
    posts = block.get("posts") or []
    if not posts:
        return
    try:
        video_report = bearer_get(
            "https://youtubeanalytics.googleapis.com/v2/reports",
            token,
            {
                **common,
                "metrics": "views,estimatedMinutesWatched,averageViewDuration,shares,subscribersGained",
                "dimensions": "video",
                "filters": "video==" + ",".join(post["id"] for post in posts),
            },
        )
    except RuntimeError as error:
        block["analytics_note"] = youtube_public_error(error, "analytics")
        return
    except Exception as error:
        print("youtube:", scrub(error), file=sys.stderr)
        block["analytics_note"] = "YouTube did not return watch time."
        return
    video_headers = [
        str(item.get("name") or "")
        for item in (video_report.get("columnHeaders") or [])
        if isinstance(item, dict)
    ]
    by_id = {}
    for row in video_report.get("rows") or []:
        video_id = str(report_cell(video_headers, row, "video", 0) or "")
        if video_id:
            by_id[video_id] = row
    for post in posts:
        row = by_id.get(post["id"])
        if row is None:
            continue
        minutes = analytics_number(report_cell(video_headers, row, "estimatedMinutesWatched", 2))
        average = analytics_number(report_cell(video_headers, row, "averageViewDuration", 3))
        shares = analytics_number(report_cell(video_headers, row, "shares", 4))
        follows = analytics_number(report_cell(video_headers, row, "subscribersGained", 5))
        if average is not None:
            post["avg_watch_ms"] = int(round(average * 1000))
        if minutes is not None:
            post["watch_ms"] = int(round(minutes * 60 * 1000))
        if shares is not None:
            post["shares"] = int(shares)
        if follows is not None:
            post["follows"] = int(follows)


def youtube_video_id(entry):
    details = entry.get("contentDetails") or {}
    snippet = entry.get("snippet") or {}
    resource = snippet.get("resourceId") or {}
    video_id = str(details.get("videoId") or resource.get("videoId") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{6,32}", video_id):
        return video_id
    return ""


def fetch_youtube_numbers(channel):
    """Subscribers, lifetime views, recent videos, and watch time when the login allows it."""
    token = str(row_value(channel, "page_token", "") or row_value(channel, "user_token", "") or "").strip()
    channel_id = external_id_of(channel)
    if not token or not EXTERNAL_ID.fullmatch(channel_id):
        return {"errors": ["YouTube is not connected yet."]}
    try:
        payload = bearer_get(
            "https://www.googleapis.com/youtube/v3/channels",
            token,
            {"part": "statistics,snippet,contentDetails", "id": channel_id},
        )
    except RuntimeError as error:
        return {"errors": [youtube_public_error(error)]}
    items = payload.get("items") or []
    if not items:
        return {"errors": ["YouTube did not return this channel."]}
    item = items[0]
    stats = item.get("statistics") or {}
    uploads = str((((item.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")) or "").strip()
    block = {
        "followers": youtube_int(stats.get("subscriberCount")),
        "views": youtube_int(stats.get("viewCount")),
        "video_count": youtube_int(stats.get("videoCount")),
        "hidden": stats.get("hiddenSubscriberCount") is True,
        "views_label": "Channel views",
        "posts": [],
        "errors": [],
    }
    if not EXTERNAL_ID.fullmatch(uploads):
        return block
    try:
        listed = bearer_get(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            token,
            {"part": "snippet,contentDetails", "playlistId": uploads, "maxResults": "6"},
        )
    except RuntimeError as error:
        block["errors"].append(youtube_public_error(error))
        return block
    pending = []
    seen = set()
    for entry in listed.get("items") or []:
        video_id = youtube_video_id(entry)
        if not video_id or video_id in seen:
            continue
        seen.add(video_id)
        snippet = entry.get("snippet") or {}
        pending.append({
            "id": video_id,
            "caption": " ".join(str(snippet.get("title") or "").split()),
            "at": str(snippet.get("publishedAt") or ""),
            "thumb_url": youtube_thumb_url(snippet),
        })
        if len(pending) == 6:
            break
    details_by_id = {}
    if pending:
        try:
            details = bearer_get(
                "https://www.googleapis.com/youtube/v3/videos",
                token,
                {"part": "snippet,statistics", "id": ",".join(item["id"] for item in pending)},
            )
            details_by_id = {str(video.get("id") or ""): video for video in details.get("items") or []}
        except RuntimeError as error:
            block["errors"].append(youtube_public_error(error))
    posts = []
    for item in pending:
        video = details_by_id.get(item["id"]) or {}
        snippet = video.get("snippet") or {}
        statistics = video.get("statistics") or {}
        title = " ".join(str(snippet.get("title") or "").split()) or item["caption"]
        published = str(snippet.get("publishedAt") or item["at"] or "")
        thumb_url = youtube_thumb_url(snippet) or item.get("thumb_url") or ""
        thumb = cache_picture(thumb_url, f"youtube:{item['id']}") if thumb_url else None
        posts.append({
            "id": item["id"],
            "caption": title,
            "at": published,
            "when": format_ist(published) if published else "",
            "views": youtube_int(statistics.get("viewCount")),
            "likes": youtube_int(statistics.get("likeCount")),
            "comments": youtube_int(statistics.get("commentCount")),
            "thumb": thumb or "",
            "link": "https://www.youtube.com/watch?v=" + item["id"],
        })
    block["posts"] = posts
    attach_youtube_watch(block, token, channel_id)
    return block


def youtube_title(post):
    hook = " ".join(str(post_field(post, "hook", "") or "").split())
    if hook:
        return hook[:100]
    caption = str(post_field(post, "caption", "") or "")
    for line in caption.splitlines():
        first = " ".join(line.split())
        if first:
            return first[:100]
    return "Video"


def youtube_tags(raw):
    found = []
    seen = set()
    for bit in re.split(r"[,#]+", str(raw or "")):
        tag = re.sub(r"[^\w\s-]", "", " ".join(bit.split()), flags=re.UNICODE).strip()[:30]
        key = tag.casefold()
        if not tag or key in seen:
            continue
        seen.add(key)
        found.append(tag)
        if len(found) == 15:
            break
    return found


def youtube_video_file(post):
    raw = str(post_field(post, "media_path", "") or "")
    name = Path(raw).name
    if post_field(post, "media_kind", "") != "video" or not name or name != raw:
        return None, "YouTube needs the video file."
    path = (MEDIA_DIR / name).resolve()
    try:
        if path.parent != MEDIA_DIR.resolve() or not path.is_file():
            return None, "YouTube needs the video file."
        size = path.stat().st_size
    except OSError:
        return None, "YouTube needs the video file."
    if size < 32 or size > MAX_UPLOAD:
        return None, "That video is empty or larger than 100 MB."
    return path, None


def youtube_content_type(path):
    if path.suffix.lower() == ".mov":
        return "video/quicktime"
    return "video/mp4"


def upload_youtube_video(db, account, post):
    """Send the stored file when the post is due. It goes out public, not as a private scheduled video."""
    channel = creator_channel(list_accounts(db, active_only=True), account)
    if channel is None:
        raise RuntimeError("YouTube is not connected yet.")
    try:
        maybe_refresh_external(db, channel)
    except Exception as error:
        print("youtube:", scrub(error), file=sys.stderr)
    fresh = creator_channel(list_accounts(db, active_only=True), account) or channel
    token = str(row_value(fresh, "page_token", "") or row_value(fresh, "user_token", "") or "").strip()
    if not token:
        raise RuntimeError("YouTube is not connected yet.")
    path, file_error = youtube_video_file(post)
    if file_error:
        raise RuntimeError(file_error)
    content_type = youtube_content_type(path)
    size = path.stat().st_size
    metadata = {
        "snippet": {
            "title": youtube_title(post),
            "description": str(post_field(post, "caption", "") or "")[:5000],
            "categoryId": "22",
        },
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    tags = youtube_tags(post_field(post, "tags", ""))
    if tags:
        metadata["snippet"]["tags"] = tags
    start = Request(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        data=json.dumps(metadata).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": content_type,
            "X-Upload-Content-Length": str(size),
        },
    )
    status, headers, raw = open_exchange(start, timeout=120)
    if not 200 <= status < 300:
        raise RuntimeError(youtube_public_error(oauth_error_message(raw.decode(errors="replace")), "upload"))
    location = str(headers.get("location") or "")
    if not location.startswith("https://"):
        raise RuntimeError("YouTube did not start the upload.")
    with path.open("rb") as handle:
        put = Request(
            location,
            data=handle,
            method="PUT",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": content_type,
                "Content-Length": str(size),
            },
        )
        status, _headers, raw = open_exchange(put, timeout=600)
    if not 200 <= status < 300:
        raise RuntimeError(youtube_public_error(oauth_error_message(raw.decode(errors="replace")), "upload"))
    try:
        payload = json.loads(raw.decode(errors="replace") or "{}")
    except json.JSONDecodeError:
        payload = {}
    video_id = str((payload or {}).get("id") or "") if isinstance(payload, dict) else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,32}", video_id):
        raise RuntimeError("YouTube did not confirm the upload.")
    return video_id


def linkedin_identity(token):
    payload = bearer_get("https://api.linkedin.com/v2/userinfo", token)
    person_id = str(payload.get("sub") or "").strip()
    name = " ".join(str(payload.get("name") or "").split())[:80]
    if not name:
        name = " ".join(f"{payload.get('given_name') or ''} {payload.get('family_name') or ''}".split())[:80]
    if not EXTERNAL_ID.fullmatch(person_id):
        raise RuntimeError("LinkedIn did not name this login.")
    return person_id, name or "LinkedIn"


def x_identity(token):
    payload = bearer_get("https://api.twitter.com/2/users/me", token, {"user.fields": "name,username"})
    data = payload.get("data") or {}
    person_id = str(data.get("id") or "").strip()
    name = " ".join(str(data.get("name") or "").split())[:80]
    username = str(data.get("username") or "").strip().lstrip("@")[:15]
    if not re.fullmatch(r"[0-9]{1,32}", person_id):
        raise RuntimeError("X did not name this login.")
    if username and not re.fullmatch(r"[A-Za-z0-9_]{1,15}", username):
        username = ""
    return person_id, name or username or "X", username


def external_id_of(row):
    page_id = str(row_value(row, "page_id", "") or "")
    prefix = account_platform(row) + ":"
    if page_id.startswith(prefix):
        return page_id[len(prefix):]
    return ""


def save_external_login(db, platform, external_id, name, handle, access_token, expiry, refresh_token="", person_id="", person_name=""):
    """Save one YouTube, LinkedIn, or X account. The token stays on this row."""
    if platform not in EXTERNAL_PLATFORMS:
        raise RuntimeError("That network is not a login on this page.")
    external_id = str(external_id or "").strip()
    if not EXTERNAL_ID.fullmatch(external_id):
        raise RuntimeError("The login did not name this account.")
    page_id = f"{platform}:{external_id}"
    stored_name = " ".join(str(name or "").split())[:80] or platform_label(platform)
    stored_handle = " ".join(str(handle or "").split()).lstrip("@")[:80]
    person = str(person_id or "").strip()
    if not EXTERNAL_ID.fullmatch(person):
        person = external_id
    person_label = " ".join(str(person_name or "").split())[:80]
    moment = now_iso()
    existing = db.execute(
        "SELECT id, refresh_token, workspace_id FROM connection WHERE page_id = ?",
        (page_id,),
    ).fetchone()
    scope = current_workspace_id()
    if existing is not None and scope is not None and int(existing["workspace_id"] or 1) != int(scope):
        raise RuntimeError("That account belongs to another workspace.")
    workspace_id = int(existing["workspace_id"] or 1) if existing is not None else int(scope or 1)
    kept_refresh = crypto.decrypt(str(refresh_token or "").strip())
    if not kept_refresh and existing is not None:
        kept_refresh = crypto.decrypt(existing["refresh_token"] or "")
    access_token = crypto.encrypt(access_token)
    kept_refresh = crypto.encrypt(kept_refresh)
    if existing:
        account_id = existing["id"]
        db.execute(
            """
            UPDATE connection SET
                page_name = ?, page_token = ?, ig_user_id = NULL, ig_username = ?,
                user_token = ?, user_token_expires_at = ?, updated_at = ?,
                fb_user_id = ?, fb_user_name = ?, platform = ?, refresh_token = ?,
                next_refresh_at = NULL, refresh_attempts = 0
            WHERE id = ?
            """,
            (
                stored_name, access_token, stored_handle,
                access_token, expiry, moment, person, person_label,
                platform, kept_refresh, account_id,
            ),
        )
    else:
        cursor = db.execute(
            """
            INSERT INTO connection (
                page_id, page_name, page_token, ig_user_id, ig_username,
                user_token, user_token_expires_at, updated_at, active,
                fb_user_id, fb_user_name, platform, refresh_token, workspace_id
            ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                page_id, stored_name, access_token, stored_handle,
                access_token, expiry, moment, person, person_label, platform, kept_refresh,
                workspace_id,
            ),
        )
        account_id = cursor.lastrowid
    if state_get(db, "legacy_account") is None:
        state_set(db, "legacy_account", str(account_id))
    if state_get(db, "account_id") is None:
        state_set(db, "account_id", str(account_id))
    db.commit()
    return account_id


def clear_pending_youtube(db):
    db.execute("DELETE FROM app_state WHERE key = ?", (PENDING_YOUTUBE,))
    db.commit()


def load_pending_youtube(db):
    raw = crypto.decrypt(state_get(db, PENDING_YOUTUBE))
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def channels_for_login(rows, channels, person_id):
    shown = []
    for channel in channels or []:
        owner = None
        page_id = f"youtube:{channel.get('id')}"
        for row in rows or []:
            if str(row_value(row, "page_id", "")) == page_id:
                owner = row
                break
        owner_id = str(row_value(owner, "fb_user_id", "") or "").strip() if owner is not None else ""
        if owner is not None and owner_id and owner_id != person_id:
            continue
        shown.append(channel)
    return shown


def external_needs_choice(rows, shown, person_id):
    owned = {
        external_id_of(row)
        for row in rows or []
        if account_platform(row) == "youtube" and str(row_value(row, "fb_user_id", "") or "") == person_id
    }
    return any(str(channel.get("id")) not in owned for channel in shown or [])


def external_prechecked(rows, shown, person_id):
    shown_ids = {str(channel.get("id")) for channel in shown}
    owned = [
        row for row in rows or []
        if account_platform(row) == "youtube" and str(row_value(row, "fb_user_id", "") or "") == person_id
    ]
    if not owned:
        return shown_ids
    ticked = set()
    for row in owned:
        if int(row_value(row, "active", 1) or 0) != 1:
            continue
        channel_id = external_id_of(row)
        if channel_id in shown_ids:
            ticked.add(channel_id)
    return ticked


def render_channel_choices(channels, precheck):
    options = []
    for channel in channels:
        handle = channel.get("handle") or ""
        detail = f"@{handle}" if handle else "YouTube channel"
        checked = " checked" if str(channel.get("id")) in precheck else ""
        title = channel.get("title") or "Channel"
        options.append(
            '<label class="account-chip choose-chip">'
            f'<span class="avatar">{connection_initial(title)}</span>'
            '<div class="chip-main"><span class="hint">Channel</span>'
            f"<strong>{html.escape(title)}</strong>"
            f'<span class="hint">{html.escape(detail)}</span>'
            '<span class="choose-state"></span></div>'
            f'<input type="checkbox" name="channel_id" value="{html.escape(str(channel.get("id") or ""))}"{checked}>'
            "</label>"
        )
    return (
        "<p>Choose the YouTube channels to connect. Leave a channel unticked to hide it. "
        "Its posts stay on this computer. Channels saved for another Google login are not in this list.</p>"
        '<p class="hint">On keeps the channel in the menu. Off hides it.</p>'
        '<form method="post" action="/auth/youtube/choose"><div class="choose-list">'
        + "".join(options)
        + '</div><p><button type="submit">Save</button></p></form>'
    )


def store_youtube_login(db, channel, token, expiry, refresh, person_id, person_name):
    return save_external_login(
        db, "youtube", channel["id"], channel.get("title") or "YouTube", channel.get("handle") or "",
        token, expiry, refresh, person_id, person_name,
    )


def finish_youtube_channels(db, channels, token, expiry, refresh, person_id, person_name):
    """Save immediately when there is nothing new to tick. Otherwise hold the list."""
    rows = list_accounts(db, active_only=False)
    shown = channels_for_login(rows, channels, person_id)
    if not shown:
        return "taken", None
    if len(shown) == 1 or not external_needs_choice(rows, shown, person_id):
        for channel in shown:
            store_youtube_login(db, channel, token, expiry, refresh, person_id, person_name)
        clear_pending_youtube(db)
        return "saved", None
    state_set(db, PENDING_YOUTUBE, crypto.encrypt(json.dumps({
        "access_token": token,
        "expiry": expiry,
        "refresh_token": refresh,
        "person_id": person_id,
        "person_name": person_name,
        "channels": shown,
        "workspace_id": current_workspace_id() or 1,
    })))
    return "choose", external_prechecked(rows, shown, person_id)


def complete_youtube_login(handler, query):
    if login_declined(handler, "youtube", query):
        return
    code = (query.get("code") or [""])[0]
    if not code:
        handler.send_html(400, page_shell("Connect failed", error_page(["Google did not return a login code."])))
        return
    try:
        token, expiry, refresh = exchange_login_code("youtube", code)
        person_id, person_name = google_identity(token)
        channels = youtube_channels(token)
    except RuntimeError as error:
        handler.send_html(502, page_shell("Connect failed", error_page([str(error)])))
        return
    if not channels:
        handler.send_html(
            200,
            page_shell(
                "No channel",
                '<p class="error">This Google account has no YouTube channel.</p><p><a href="/connections">Back</a></p>',
            ),
        )
        return
    with db_session() as db:
        outcome, precheck = finish_youtube_channels(db, channels, token, expiry, refresh, person_id, person_name)
        shown = channels_for_login(list_accounts(db, active_only=False), channels, person_id)
    if outcome == "taken":
        handler.send_html(
            200,
            page_shell(
                "No channel",
                '<p class="error">The channels from this login are already connected to another Google login.</p><p><a href="/connections">Back</a></p>',
            ),
        )
        return
    if outcome == "saved":
        handler.redirect("/connections")
        return
    handler.send_html(200, page_shell("Choose a channel", render_channel_choices(shown, precheck or set())))


def complete_youtube_choice(handler, channel_id):
    if isinstance(channel_id, str):
        chosen_ids = [channel_id] if channel_id else []
    else:
        chosen_ids = [item for item in (channel_id or []) if item]
    with db_session() as db:
        pending = load_pending_youtube(db)
        if pending is None:
            handler.send_html(400, page_shell("Choose a channel", error_page(["The channel list expired. Connect again."])))
            return
        if int(pending.get("workspace_id") or 1) != int(current_workspace_id() or 1):
            handler.send_html(400, page_shell("Choose a channel", error_page(["That channel list belongs to another workspace. Connect again."])))
            return
        channels = pending.get("channels") or []
        by_id = {str(channel.get("id")): channel for channel in channels}
        rows = list_accounts(db, active_only=False)
        person_id = str(pending.get("person_id") or "")
        shown = channels_for_login(rows, channels, person_id)
        shown_ids = {str(channel.get("id")) for channel in shown}
        if not chosen_ids:
            handler.send_html(400, page_shell("Choose a channel", error_page(["Choose at least one channel."])))
            return
        if any(str(item) not in shown_ids for item in chosen_ids):
            handler.send_html(400, page_shell("Choose a channel", error_page(["That channel was not in the list."])))
            return
        saved_channels = {
            external_id_of(row) for row in rows if account_platform(row) == "youtube"
        }
        new_channels = [item for item in chosen_ids if str(item) not in saved_channels]
        if new_channels:
            limit = plans.limit_error(
                db, int(current_workspace_id() or 1), "accounts", adding=len(new_channels)
            )
            if limit:
                handler.send_html(400, page_shell("Choose a channel", error_page([limit])))
                return
        for item in chosen_ids:
            store_youtube_login(
                db, by_id[str(item)], pending.get("access_token") or "", pending.get("expiry"),
                pending.get("refresh_token") or "", person_id, pending.get("person_name") or "",
            )
        chosen = {str(item) for item in chosen_ids}
        moment = now_iso()
        for row in list_accounts(db, active_only=False):
            if account_platform(row) != "youtube":
                continue
            owner = str(row_value(row, "fb_user_id", "") or "")
            if owner not in {person_id, ""}:
                continue
            channel = external_id_of(row)
            if channel in shown_ids and channel not in chosen:
                db.execute(
                    "UPDATE connection SET active = 0, updated_at = ? WHERE id = ?",
                    (moment, row["id"]),
                )
        db.commit()
        clear_pending_youtube(db)
    handler.redirect("/connections")


def complete_linkedin_login(handler, query):
    if login_declined(handler, "linkedin", query):
        return
    code = (query.get("code") or [""])[0]
    if not code:
        handler.send_html(400, page_shell("Connect failed", error_page(["LinkedIn did not return a login code."])))
        return
    try:
        token, expiry, refresh = exchange_login_code("linkedin", code)
        person_id, person_name = linkedin_identity(token)
    except RuntimeError as error:
        handler.send_html(502, page_shell("Connect failed", error_page([str(error)])))
        return
    with db_session() as db:
        existing = db.execute(
            "SELECT id FROM connection WHERE page_id = ?", (f"linkedin:{person_id}",)
        ).fetchone()
        if existing is None:
            limit = plans.limit_error(db, int(current_workspace_id() or 1), "accounts")
            if limit:
                handler.send_html(400, page_shell("Connect failed", error_page([limit])))
                return
        save_external_login(db, "linkedin", person_id, person_name, "", token, expiry, refresh, person_id, person_name)
    handler.redirect("/connections")


def complete_x_login(handler, query):
    if login_declined(handler, "x", query):
        return
    code = (query.get("code") or [""])[0]
    verifier = handler.cookies().get("x_verifier") or ""
    if not code or not verifier:
        handler.send_html(400, page_shell("Connect failed", error_page(["The login session did not match. Start again from Connections."])))
        return
    try:
        token, expiry, refresh = exchange_login_code("x", code, verifier)
        person_id, person_name, username = x_identity(token)
    except RuntimeError as error:
        handler.send_html(502, page_shell("Connect failed", error_page([str(error)])))
        return
    with db_session() as db:
        existing = db.execute(
            "SELECT id FROM connection WHERE page_id = ?", (f"x:{person_id}",)
        ).fetchone()
        if existing is None:
            limit = plans.limit_error(db, int(current_workspace_id() or 1), "accounts")
            if limit:
                handler.send_html(400, page_shell("Connect failed", error_page([limit])))
                return
        save_external_login(db, "x", person_id, person_name, username, token, expiry, refresh, person_id, person_name)
    handler.redirect("/connections")


def external_rows_for(db, row):
    platform = account_platform(row)
    person = str(row_value(row, "fb_user_id", "") or "")
    matched = []
    for saved in list_accounts(db, active_only=False):
        if account_platform(saved) != platform:
            continue
        if person and str(row_value(saved, "fb_user_id", "") or "") == person:
            matched.append(saved)
        elif not person and int(row_value(saved, "id", 0) or 0) == int(row_value(row, "id", 0) or 0):
            matched.append(saved)
    return matched


def set_external_notice(db, rows, text):
    for row in rows:
        state_set(db, external_notice_key(row), text or "")


def set_token_schedule(db, rows, next_at, attempts):
    for saved in rows:
        db.execute(
            "UPDATE connection SET next_refresh_at = ?, refresh_attempts = ? WHERE id = ?",
            (next_at, int(attempts or 0), saved["id"]),
        )
    db.commit()


def meta_token_expiry(token):
    """Ask Meta when this token dies. Returns None when Meta will not say.

    ``expires_at`` of 0 means the user token never expires. In that case the
    data-access deadline is the useful renewal trigger.
    """
    app_token = f"{ENV['META_APP_ID']}|{ENV['META_APP_SECRET']}"
    try:
        body = graph("debug_token", {"input_token": token, "access_token": app_token})
    except Exception as error:
        LOGGER.warning("debug_token failed error=%s", scrub(error))
        return None
    data = body.get("data") or {}
    if not isinstance(data, dict):
        return None
    for key in ("expires_at", "data_access_expires_at"):
        expires = data.get(key)
        if isinstance(expires, int) and not isinstance(expires, bool) and expires > 0:
            return datetime.fromtimestamp(expires, tz=timezone.utc).replace(microsecond=0).isoformat()
    return None


def ensure_meta_expiry(db, row, now=None):
    """Backfill an unknown Facebook expiry from debug_token once every 12 hours."""
    if account_platform(row) != "facebook":
        return False
    if parse_iso(row_value(row, "user_token_expires_at")) is not None:
        return False
    now = utc_now(now)
    group = login_group(row)
    checked = f"token_expiry_checked:{group}"
    last = parse_iso(state_get(db, checked))
    if last is not None and now - last < timedelta(hours=12):
        return False
    state_set(db, checked, now.replace(microsecond=0).isoformat())
    try:
        expiry = meta_token_expiry(row_value(row, "user_token"))
    except Exception:
        return False
    if not expiry:
        return False
    for saved in list_accounts(db, active_only=False):
        if account_platform(saved) != "facebook" or login_group(saved) != group:
            continue
        db.execute(
            "UPDATE connection SET user_token_expires_at = ? WHERE id = ?",
            (expiry, saved["id"]),
        )
    db.commit()
    return True


def refresh_group_row(db, row):
    if row is None or not row_value(row, "id"):
        return row
    fresh = db.execute("SELECT * FROM connection WHERE id = ?", (int(row_value(row, "id")),)).fetchone()
    return decrypt_connection_row(fresh) if fresh is not None else row


def maybe_refresh_external(db, row, now=None):
    """Renew a YouTube, LinkedIn, or X login from its own refresh token. Meta is not called."""
    platform = account_platform(row)
    if platform == "facebook":
        return None
    now = utc_now(now)
    expiry = parse_iso(row_value(row, "user_token_expires_at"))
    if expiry is None or expiry - now > TOKEN_REFRESH_LEAD:
        return None
    group = external_rows_for(db, row)
    stored = state_get(db, external_notice_key(row)) or ""
    next_at = parse_iso(row_value(row, "next_refresh_at"))
    if next_at is not None and next_at > now:
        return stored or None
    label = platform_label(platform)
    refresh = str(row_value(row, "refresh_token", "") or "")
    when = format_ist(row_value(row, "user_token_expires_at"))
    attempts = int(row_value(row, "refresh_attempts", 0) or 0)
    if not refresh:
        notice = f"This {label} login cannot be renewed from here."
        if when:
            notice = (f"{notice} {expiry_sentence(row_value(row, 'user_token_expires_at'))}").strip()
        set_token_schedule(db, group, (now + timedelta(days=1)).replace(microsecond=0).isoformat(), attempts + 1)
        set_external_notice(db, group, notice)
        return notice
    try:
        token, fresh_expiry, fresh_refresh = refresh_login_token(platform, refresh)
        for saved in group:
            save_external_login(
                db, platform, external_id_of(saved),
                row_value(saved, "page_name", "") or label,
                row_value(saved, "ig_username", "") or "",
                token, fresh_expiry, fresh_refresh or refresh,
                row_value(saved, "fb_user_id", "") or "",
                row_value(saved, "fb_user_name", "") or "",
            )
        fresh_at = parse_iso(fresh_expiry)
        if fresh_at is not None:
            next_check = fresh_at - TOKEN_REFRESH_LEAD
            if next_check <= now:
                next_check = now + timedelta(minutes=5)
        else:
            next_check = now + timedelta(minutes=20)
        set_token_schedule(db, group, next_check.replace(microsecond=0).isoformat(), 0)
        set_external_notice(db, group, "")
        return None
    except RuntimeError as error:
        notice = f"Could not renew the {label} login: {finish_sentence(error)}"
        if when:
            notice = (f"{notice} {expiry_sentence(row_value(row, 'user_token_expires_at'))}").strip()
        attempts += 1
        if classify_error(notice) == "transient":
            next_check = now + refresh_backoff(attempts)
        else:
            next_check = now + timedelta(days=1)
        set_token_schedule(db, group, next_check.replace(microsecond=0).isoformat(), attempts)
        set_external_notice(db, group, notice)
        return notice


def attach_youtube_numbers(db, creator, payload):
    """Store the matching channel on this Page's snapshot. A YouTube failure stays in that block."""
    if not isinstance(payload, dict) or creator is None:
        return
    channel = creator_channel(list_accounts(db, active_only=True), creator)
    if channel is None:
        return
    try:
        maybe_refresh_external(db, channel)
    except Exception as error:
        print("youtube:", scrub(error), file=sys.stderr)
    fresh = creator_channel(list_accounts(db, active_only=True), creator) or channel
    try:
        payload["youtube"] = fetch_youtube_numbers(fresh)
    except Exception as error:
        print("youtube:", scrub(error), file=sys.stderr)
        payload["youtube"] = {"errors": ["YouTube did not return numbers."]}


def refresh_external_logins(db):
    soonest = {}
    for saved in list_accounts(db, active_only=False):
        platform = account_platform(saved)
        if platform == "facebook":
            continue
        person = str(row_value(saved, "fb_user_id", "") or "") or str(row_value(saved, "page_id", "") or "")
        key = (platform, person)
        current = soonest.get(key)
        if current is None or _expiry_rank(saved) < _expiry_rank(current):
            soonest[key] = saved
    for saved in soonest.values():
        maybe_refresh_external(db, saved)


def maybe_refresh_token(db, row, now=None):
    if account_platform(row) != "facebook":
        return None
    now = utc_now(now)
    ensure_meta_expiry(db, row, now)
    row = refresh_group_row(db, row)
    expiry = parse_iso(row_value(row, "user_token_expires_at"))
    group = login_group(row)
    if expiry is None:
        warning_key = "token_expiry_unknown:" + group
        today = now.astimezone(IST).date().isoformat()
        if state_get(db, warning_key) != today:
            state_set(db, warning_key, today)
            set_login_notice(
                db,
                group,
                "The Meta login expiry is unknown. Reconnect the login if publishing fails.",
            )
        return login_notice(db, row) or None
    if expiry - now > TOKEN_REFRESH_WINDOW:
        return None
    next_at = parse_iso(row_value(row, "next_refresh_at"))
    if next_at is not None and next_at > now:
        return login_notice(db, row) or None
    adopt_legacy_token_check(db)
    attempts = int(row_value(row, "refresh_attempts", 0) or 0)
    try:
        renewed = graph(
            "oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": ENV["META_APP_ID"],
                "client_secret": ENV["META_APP_SECRET"],
                "fb_exchange_token": row_value(row, "user_token"),
            },
        )
        pages = fetch_pages(renewed["access_token"])
        fresh_token = renewed["access_token"]
        fresh_expiry = expiry_iso(renewed.get("expires_in")) or meta_token_expiry(fresh_token)
        for saved in list_accounts(db, active_only=False):
            if account_platform(saved) != "facebook" or login_group(saved) != group:
                continue
            match = next((page for page in pages if page["id"] == saved["page_id"]), None)
            if match is None:
                continue
            save_connection(
                db,
                match,
                fresh_token,
                fresh_expiry,
                activate=False,
                fb_user_id=row_value(saved, "fb_user_id", ""),
                fb_user_name=row_value(saved, "fb_user_name", ""),
            )
        page_id = str(row_value(row, "page_id", "") or "")
        chosen = next((page for page in pages if page["id"] == page_id), None)
        if page_id and chosen is None:
            raise RuntimeError("The saved Page was not in the renewed login.")
        fresh_at = parse_iso(fresh_expiry)
        if fresh_at is not None:
            next_check = fresh_at - TOKEN_REFRESH_WINDOW
            if next_check <= now:
                next_check = now + timedelta(hours=1)
        else:
            next_check = now + timedelta(hours=1)
        group_rows = [
            saved for saved in list_accounts(db, active_only=False)
            if account_platform(saved) == "facebook" and login_group(saved) == group
        ]
        set_token_schedule(db, group_rows, next_check.replace(microsecond=0).isoformat(), 0)
        set_login_notice(db, group, "")
        return None
    except RuntimeError as error:
        notice = f"Could not renew the Meta login: {error}"
        when = format_ist(row_value(row, "user_token_expires_at"))
        if when:
            notice = (f"{notice} {expiry_sentence(row_value(row, 'user_token_expires_at'))}").strip()
        attempts += 1
        if classify_error(notice) == "transient":
            next_check = now + refresh_backoff(attempts)
        else:
            next_check = now + timedelta(days=1)
        group_rows = [
            saved for saved in list_accounts(db, active_only=False)
            if account_platform(saved) == "facebook" and login_group(saved) == group
        ]
        set_token_schedule(db, group_rows, next_check.replace(microsecond=0).isoformat(), attempts)
        set_login_notice(db, group, notice)
        return notice


def refresh_due_logins(db):
    """Renew each Facebook login on its own. One failure leaves the other login alone."""
    adopt_legacy_token_check(db)
    soonest = {}
    for saved in list_accounts(db, active_only=False):
        if account_platform(saved) != "facebook":
            continue
        group = login_group(saved)
        current = soonest.get(group)
        if current is None or _expiry_rank(saved) < _expiry_rank(current):
            soonest[group] = saved
    notice = None
    for saved in soonest.values():
        result = maybe_refresh_token(db, saved)
        if result:
            notice = result
    refresh_external_logins(db)
    return notice


def _expiry_rank(row):
    moment = parse_iso(row_value(row, "user_token_expires_at"))
    if moment is None:
        return datetime.max.replace(tzinfo=timezone.utc)
    return moment


def wait_until(predicate, attempts, pause, timeout_message):
    last = None
    for _ in range(attempts):
        done, last = predicate()
        if done:
            return last
        time.sleep(pause)
    raise RuntimeError(last or timeout_message)


def ig_processing_blip(body):
    """Instagram can say the upload failed and then finish that same container."""
    code = str((body or {}).get("status_code") or "")
    status = str((body or {}).get("status") or "").casefold()
    return code == "ERROR" and "request processing failed" in status


def ig_container_action(container_id, token):
    """Whether a saved container should be published, polled, or replaced."""
    if not container_id:
        return "new"
    try:
        body = graph(container_id, {"fields": "status_code,status", "access_token": token})
    except RuntimeError:
        return "new"
    code = str(body.get("status_code") or "")
    if code in {"FINISHED", "PUBLISHED"}:
        return "publish"
    if code == "EXPIRED" or (code == "ERROR" and not ig_processing_blip(body)):
        return "new"
    return "wait"


def wait_ig_ready(container_id, token):
    def check():
        body = graph(container_id, {"fields": "status_code,status", "access_token": token})
        code = body.get("status_code")
        if code in {"FINISHED", "PUBLISHED"}:
            return True, code
        if code == "EXPIRED" or (code == "ERROR" and not ig_processing_blip(body)):
            raise RuntimeError(body.get("status") or code)
        return False, body.get("status") or code

    wait_until(check, 40, 3, "Instagram is still processing the video. Retry from Schedule in a minute.")


def wait_fb_reel_ready(video_id, token):
    def check():
        body = graph(video_id, {"fields": "status", "access_token": token})
        status = body.get("status") or {}
        if not isinstance(status, dict):
            return False, str(status)
        video_status = status.get("video_status")
        processing = status.get("processing_phase") or {}
        processing_error = processing.get("error") if isinstance(processing, dict) else None
        if isinstance(processing_error, dict) and processing_error.get("message"):
            raise RuntimeError(processing_error["message"])
        if isinstance(processing_error, str) and processing_error:
            raise RuntimeError(processing_error)
        uploading = status.get("uploading_phase") or {}
        if not isinstance(uploading, dict):
            uploading = {}
        if video_status in {"error", "expired", "upload_failed"}:
            raise RuntimeError(str(video_status))
        if uploading.get("status") == "error":
            raise RuntimeError("Facebook could not upload the video.")
        # Finish is allowed once the bytes are on Meta. Processing starts after finish.
        if uploading.get("status") in {"complete", "completed"} or video_status in {"ready", "upload_complete"}:
            return True, video_status
        return False, video_status

    wait_until(check, 20, 3, "Facebook is still processing the Reel. Retry from Schedule in a minute.")


def publish_facebook(post, token, page_id, video_id=None, on_video=None):
    caption = outgoing_caption(post)
    if post["media_kind"] == "video":
        if video_id is None:
            video_id = getattr(_FB_RESUME, "video_id", None)
        if on_video is None:
            on_video = getattr(_FB_RESUME, "on_video", None)
        resuming = bool(video_id)
        upload_url = None
        if not video_id:
            started = graph_post(f"{page_id}/video_reels", token, {"upload_phase": "start"})
            video_id = started["video_id"]
            upload_url = started.get("upload_url")
            if on_video:
                on_video(video_id)
        upload_url = upload_url or f"https://rupload.facebook.com/video-upload/{ENV['META_GRAPH_VERSION']}/{video_id}"
        if not resuming or not fb_reel_uploaded(video_id, token):
            upload_bytes(upload_url, token, MEDIA_DIR / post["media_path"])
        wait_fb_reel_ready(video_id, token)
        graph_post(
            f"{page_id}/video_reels",
            token,
            {
                "upload_phase": "finish",
                "video_id": video_id,
                "video_state": "PUBLISHED",
                "description": caption,
            },
        )
        return video_id
    if post["media_kind"] == "image" or post["public_image_url"]:
        if post["media_kind"] == "image" and post["media_path"]:
            data = (MEDIA_DIR / post["media_path"]).read_bytes()
            result = graph_multipart(
                f"{page_id}/photos",
                token,
                {"message": caption, "published": "true"},
                "source",
                Path(post["media_path"]).name,
                "application/octet-stream",
                data,
            )
        else:
            result = graph_post(
                f"{page_id}/photos",
                token,
                {"url": post["public_image_url"], "message": caption, "published": "true"},
            )
        return result.get("post_id") or result.get("id")
    result = graph_post(f"{page_id}/feed", token, {"message": caption})
    return result.get("id")


def fb_reel_uploaded(video_id, token):
    """Whether the bytes for this Reel are already on Meta."""
    try:
        body = graph(video_id, {"fields": "status", "access_token": token})
    except RuntimeError:
        return False
    status = body.get("status") or {}
    if not isinstance(status, dict):
        return False
    uploading = status.get("uploading_phase") or {}
    if not isinstance(uploading, dict):
        uploading = {}
    return uploading.get("status") in {"complete", "completed"} or status.get("video_status") in {
        "ready",
        "upload_complete",
    }


def publish_instagram(post, token, ig_id, container_id=None, on_container=None, db=None):
    if not ig_id:
        raise RuntimeError("Instagram is not connected.")
    trial = trial_value(post)
    asking = ask_comment_on(post)
    if trial and post["media_kind"] != "video":
        raise RuntimeError("A trial Reel has to be a video.")
    if trial and db is not None and trial_already_posted(db, post):
        raise RuntimeError("A trial has to be a new video. This one was already posted.")
    caption = instagram_publish_caption(post)
    if asking and not caption.strip():
        raise RuntimeError("A comment prompt needs caption text.")
    # A finished container already has the trial and comment-prompt flags from this post.
    if post["media_kind"] == "video":
        needs_upload = True
        action = ig_container_action(container_id, token)
        if action == "new":
            container_id = None
        else:
            needs_upload = False
        if not container_id:
            fields = {"media_type": "REELS", "upload_type": "resumable", "caption": caption}
            offset = cover_offset(post)
            # thumb_offset is milliseconds into the reel. cover_url would need a public URL, which this app does not have.
            if offset is not None:
                fields["thumb_offset"] = offset
            if trial == "manual":
                fields["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"}, separators=(",", ":"))
            elif trial == "performance":
                fields["trial_params"] = json.dumps({"graduation_strategy": "SS_PERFORMANCE"}, separators=(",", ":"))
            if asking:
                fields["is_comment_prompt_used"] = "true"
            created = graph_post(f"{ig_id}/media", token, fields)
            container_id = created["id"]
            if on_container:
                on_container(container_id)
            upload_url = created.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{ENV['META_GRAPH_VERSION']}/{container_id}"
            upload_bytes(upload_url, token, MEDIA_DIR / post["media_path"])
            needs_upload = False
        if needs_upload:
            upload_url = f"https://rupload.facebook.com/ig-api-upload/{ENV['META_GRAPH_VERSION']}/{container_id}"
            upload_bytes(upload_url, token, MEDIA_DIR / post["media_path"])
        wait_ig_ready(container_id, token)
        published = graph_post(f"{ig_id}/media_publish", token, {"creation_id": container_id})
        remote = published.get("id") or container_id
        post_hashtag_comment(remote, token, post)
        publish_instagram_story(post, token, ig_id, db)
        return remote, container_id
    image_url = instagram_image_url(post["public_image_url"], post["media_path"], post["media_kind"])
    if not image_url:
        raise RuntimeError("Instagram feed photos need a public https image URL.")
    if ig_container_action(container_id, token) == "new":
        container_id = None
    if not container_id:
        fields = {"image_url": image_url, "caption": caption}
        if asking:
            fields["is_comment_prompt_used"] = "true"
        created = graph_post(f"{ig_id}/media", token, fields)
        container_id = created["id"]
        if on_container:
            on_container(container_id)
    wait_ig_ready(container_id, token)
    published = graph_post(f"{ig_id}/media_publish", token, {"creation_id": container_id})
    remote = published.get("id") or container_id
    post_hashtag_comment(remote, token, post)
    return remote, container_id


def post_hashtag_comment(remote_id, token, post):
    comment = hashtag_comment(post)
    if not comment or not remote_id:
        return
    try:
        graph_post(f"{remote_id}/comments", token, {"message": comment})
    except Exception as error:
        print("instagram:", scrub(error), file=sys.stderr)


def story_file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def story_skip_reason(post):
    """Why this Reel cannot also go out as a Story. None means send it."""
    if trial_value(post):
        return "A trial Reel is not posted as a Story."
    name = str(post_field(post, "media_path", "") or "")
    path = MEDIA_DIR / name if name else None
    if path is None or not path.is_file():
        return "The video file is missing."
    size = story_file_size(path)
    if size is None:
        return "The video file is missing."
    if size > STORY_MAX_BYTES:
        return "A story has to be 100 MB or smaller."
    seconds = media_seconds(path)
    if seconds is None:
        return "The video length could not be read, so no Story was posted."
    if seconds < STORY_MIN_SECONDS:
        return "A story has to be at least 3 seconds."
    if seconds > STORY_MAX_SECONDS:
        return "A story has to be 60 seconds or less."
    return None


def save_story_delivery(db, post_id, status, remote_id=None, error=None):
    if db is None or not post_id:
        return
    owner = db.execute("SELECT workspace_id FROM post WHERE id = ?", (int(post_id),)).fetchone()
    workspace_id = int(owner["workspace_id"] or 1) if owner else 1
    db.execute(
        """
        INSERT INTO delivery (post_id, network, status, remote_id, error, updated_at, workspace_id)
        VALUES (?, 'instagram_story', ?, ?, ?, ?, ?)
        ON CONFLICT(post_id, network) DO UPDATE SET
            status = excluded.status,
            remote_id = COALESCE(excluded.remote_id, delivery.remote_id),
            error = excluded.error,
            updated_at = excluded.updated_at
        """,
        (int(post_id), status, remote_id, scrub(error) if error else None, now_iso(), workspace_id),
    )
    db.commit()


def publish_story_container(token, ig_id, file_path):
    # The Story container is not saved on the Reel delivery. A retry uploads a new one.
    created = graph_post(f"{ig_id}/media", token, {"media_type": "STORIES", "upload_type": "resumable"})
    container_id = created["id"]
    upload_url = created.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{ENV['META_GRAPH_VERSION']}/{container_id}"
    upload_bytes(upload_url, token, file_path)
    wait_ig_ready(container_id, token)
    published = graph_post(f"{ig_id}/media_publish", token, {"creation_id": container_id})
    return published.get("id") or container_id


def publish_instagram_story(post, token, ig_id, db=None):
    """Publish the same video as a Story. A failure here never fails the Reel."""
    try:
        raw = int(post_field(post, "id", 0) or 0)
    except (TypeError, ValueError):
        raw = 0
    attempt_id = None
    try:
        if post_field(post, "media_kind", "") != "video":
            return
        if db is not None and raw:
            row = db.execute(
                "SELECT status FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                (raw,),
            ).fetchone()
            if row is not None and row["status"] == "published":
                return
            prior = attempts.latest(db, raw, "instagram_story")
            if prior is not None and prior["phase"] == attempts.PUBLISHED:
                save_story_delivery(db, raw, "published", remote_id=prior["remote_id"])
                return
            if prior is not None and prior["phase"] in attempts.BLOCKING:
                save_story_delivery(
                    db, raw, "failed",
                    error="The last Story attempt reached the platform, but its result is unknown. Check the platform before retrying.",
                )
                return
        reason = story_skip_reason(post)
        if reason:
            save_story_delivery(db, raw, "skipped", error=reason)
            return
        if not ig_id:
            save_story_delivery(db, raw, "failed", error="Instagram is not connected.")
            return
        if db is not None and raw:
            attempt_id = attempts.start(db, post_field(post, "workspace_id", 1), raw, "instagram_story")
            attempts.mark_remote_started(db, attempt_id)
        remote = publish_story_container(token, ig_id, MEDIA_DIR / post_field(post, "media_path", ""))
        if attempt_id:
            attempts.mark_published(db, attempt_id, remote_id=remote)
        save_story_delivery(db, raw, "published", remote_id=remote)
    except Exception as error:
        message = scrub(error)
        print("instagram:", message, file=sys.stderr)
        if attempt_id:
            try:
                attempts.mark_failed(
                    db, attempt_id, message,
                    "uncertain" if uncertain_error(message) else "permanent",
                    attempts.UNCERTAIN if uncertain_error(message) else attempts.FAILED,
                )
            except Exception as mark_error:
                print("instagram:", scrub(mark_error), file=sys.stderr)
        try:
            save_story_delivery(db, raw, "failed", error=message)
        except Exception as save_error:
            print("instagram:", scrub(save_error), file=sys.stderr)


def publish_claimed(db, post_id):
    post_row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
    if post_row is None:
        return
    post = dict(post_row)
    account_id = post.get("account_id") or 1
    connection_row = load_connection(db, account_id)
    if connection_row is None or not connection_row["active"]:
        db.execute(
            """
            UPDATE post SET status = 'queued', lease_owner = '', lease_until = NULL, updated_at = ?
            WHERE id = ? AND status = 'publishing'
            """,
            (now_iso(), post_id),
        )
        db.commit()
        return
    account = dict(connection_row)
    if account_platform(account) != "facebook":
        deliveries = [dict(item) for item in db.execute("SELECT * FROM delivery WHERE post_id = ?", (post_id,))]
        db.commit()
        label = platform_label(account_platform(account))
        message = f"{label} is connected. Publishing to it is not built yet."
        for delivery in deliveries:
            if delivery["status"] == "published":
                continue
            mark_delivery(
                db, post_id, delivery["network"], "failed", error=message,
                next_attempt_at=None, error_kind="permanent",
            )
        sync_post_status(db, post_id)
        return
    deliveries = [dict(item) for item in db.execute("SELECT * FROM delivery WHERE post_id = ?", (post_id,))]
    db.commit()
    started_at = time.monotonic()
    for delivery in deliveries:
        if delivery["status"] in {"published", "cancelled", "skipped"}:
            continue
        next_at = parse_iso(delivery.get("next_attempt_at"))
        if delivery["status"] in {"retry", "failed"} and next_at is not None and next_at > datetime.now(timezone.utc):
            continue
        if delivery["status"] == "failed" and (delivery.get("error_kind") or "") == "permanent":
            continue
        container_id = delivery["container_id"]
        network = delivery["network"]
        delivery_post = variant_post(
            db, post, "instagram" if network == "instagram_story" else network
        )

        if network == "instagram_story":
            publish_instagram_story(delivery_post, account["page_token"], account["ig_user_id"], db)
            continue

        capability_errors = capabilities.reasons(
            network,
            delivery_post.get("media_kind"),
            public_image_url=delivery_post.get("public_image_url") or "",
            image_url_available=bool(
                instagram_image_url(
                    delivery_post.get("public_image_url"),
                    delivery_post.get("media_path"),
                    delivery_post.get("media_kind"),
                )
            ),
        )
        # A missing Instagram link is an account problem handled above; here we
        # only refuse content the destination can never accept.
        blocking = [item for item in capability_errors if "not connected" not in item]
        if blocking:
            message = " ".join(blocking)
            mark_delivery(
                db, post_id, network, "failed", error=message,
                next_attempt_at=None, error_kind="permanent",
            )
            auth.audit(
                db, post.get("workspace_id"), None, "publish_blocked",
                f"{post_id}:{network}", message, "",
            )
            LOGGER.warning(
                "publish post=%s network=%s outcome=blocked error=%s",
                post_id, network, message,
            )
            continue

        prior = attempts.latest(db, post_id, network)
        if prior is not None and prior["phase"] == attempts.PUBLISHED:
            mark_delivery_published(
                db, post_id, network,
                remote_id=prior["remote_id"], container_id=prior["container_id"],
            )
            auth.audit(
                db, post.get("workspace_id"), None, "publish_recovered",
                f"{post_id}:{network}", prior["remote_id"] or "", "",
            )
            continue
        if prior is not None and prior["phase"] in attempts.BLOCKING:
            message = (
                "The last publish attempt reached the platform, but its result is unknown. "
                "Check the platform before retrying this network."
            )
            mark_delivery(
                db, post_id, network, "failed", error=message,
                attempts=int(delivery.get("attempts") or 0), next_attempt_at=None,
                error_kind="uncertain",
            )
            auth.audit(
                db, post.get("workspace_id"), None, "publish_uncertain",
                f"{post_id}:{network}", message, "",
            )
            LOGGER.warning("publish post=%s network=%s outcome=uncertain", post_id, network)
            continue

        attempt_id = attempts.start(db, post.get("workspace_id"), post_id, network)
        attempts.mark_remote_started(db, attempt_id, container_id)

        def remember(new_container_id, saved=container_id):
            nonlocal container_id
            container_id = new_container_id or saved
            mark_delivery(db, post_id, network, "publishing", container_id=container_id)
            attempts.mark_container(db, attempt_id, container_id)

        try:
            if network == "facebook":
                if delivery_post.get("media_kind") == "video":
                    _FB_RESUME.video_id = container_id
                    _FB_RESUME.on_video = remember
                    try:
                        remote_id = publish_facebook(delivery_post, account["page_token"], account["page_id"])
                    finally:
                        _FB_RESUME.video_id = None
                        _FB_RESUME.on_video = None
                else:
                    remote_id = publish_facebook(delivery_post, account["page_token"], account["page_id"])
                attempts.mark_published(db, attempt_id, remote_id=remote_id, container_id=container_id)
                mark_delivery_published(db, post_id, "facebook", remote_id=remote_id)
                auth.audit(db, post.get("workspace_id"), None, "publish_success", f"{post_id}:facebook", remote_id or "", "")
            elif network == "instagram":
                remote_id, container_id = publish_instagram(
                    delivery_post,
                    account["page_token"],
                    account["ig_user_id"],
                    container_id,
                    on_container=remember,
                    db=db,
                )
                attempts.mark_published(db, attempt_id, remote_id=remote_id, container_id=container_id)
                mark_delivery_published(db, post_id, "instagram", remote_id=remote_id, container_id=container_id)
                auth.audit(db, post.get("workspace_id"), None, "publish_success", f"{post_id}:instagram", remote_id or "", "")
            elif network == "youtube":
                saved_id = str(delivery.get("remote_id") or "").strip()
                if saved_id:
                    attempts.mark_published(db, attempt_id, remote_id=saved_id)
                    mark_delivery_published(db, post_id, "youtube", remote_id=saved_id)
                    auth.audit(db, post.get("workspace_id"), None, "publish_success", f"{post_id}:youtube", saved_id, "")
                else:
                    remote_id = upload_youtube_video(db, account, delivery_post)
                    attempts.mark_published(db, attempt_id, remote_id=remote_id)
                    mark_delivery_published(db, post_id, "youtube", remote_id=remote_id)
                    auth.audit(db, post.get("workspace_id"), None, "publish_success", f"{post_id}:youtube", remote_id or "", "")
            else:
                mark_delivery(
                    db, post_id, network, "failed", error="Unknown network",
                    next_attempt_at=None, error_kind="permanent",
                )
            LOGGER.info(
                "publish post=%s network=%s outcome=published in=%.1fs",
                post_id, network, time.monotonic() - started_at,
            )
        except Exception as error:
            message = scrub(error)
            kind = classify_error(message)
            attempt_count = int(delivery.get("attempts") or 0) + 1
            uncertain = kind == "transient" and uncertain_error(message)
            if uncertain:
                attempts.mark_failed(
                    db, attempt_id, message, "uncertain", attempts.UNCERTAIN,
                )
                mark_delivery(
                    db, post_id, network, "failed", container_id=container_id, error=message,
                    attempts=attempt_count, next_attempt_at=None, error_kind="uncertain",
                )
                auth.audit(
                    db, post.get("workspace_id"), None, "publish_uncertain",
                    f"{post_id}:{network}", f"attempt {attempt_count}: {message}", "",
                )
                LOGGER.warning(
                    "publish post=%s network=%s outcome=uncertain attempt=%s error=%s",
                    post_id, network, attempt_count, message,
                )
            elif kind == "transient" and attempt_count < MAX_PUBLISH_ATTEMPTS:
                attempts.mark_failed(
                    db, attempt_id, message, "transient", attempts.RETRYING,
                )
                when = (datetime.now(timezone.utc) + retry_delay(attempt_count)).replace(microsecond=0).isoformat()
                mark_delivery(
                    db, post_id, network, "retry", container_id=container_id, error=message,
                    attempts=attempt_count, next_attempt_at=when, error_kind=kind,
                )
                auth.audit(
                    db, post.get("workspace_id"), None, "publish_retry",
                    f"{post_id}:{network}", f"attempt {attempt_count}: {message}", "",
                )
                LOGGER.warning(
                    "publish post=%s network=%s outcome=retry attempt=%s next=%s error=%s",
                    post_id, network, attempt_count, when, message,
                )
            else:
                attempts.mark_failed(
                    db, attempt_id, message, kind, attempts.FAILED,
                )
                mark_delivery(
                    db, post_id, network, "failed", container_id=container_id, error=message,
                    attempts=attempt_count, next_attempt_at=None, error_kind=kind,
                )
                auth.audit(
                    db, post.get("workspace_id"), None, "publish_failed",
                    f"{post_id}:{network}", f"attempt {attempt_count}: {message}", "",
                )
                LOGGER.warning(
                    "publish post=%s network=%s outcome=failed attempt=%s kind=%s error=%s",
                    post_id, network, attempt_count, kind, message,
                )
    db.execute(
        "UPDATE post SET lease_owner = '', lease_until = NULL WHERE id = ?",
        (post_id,),
    )
    sync_post_status(db, post_id)


def reclaim_stuck(db, moment=None, owned_only=False):
    moment = moment or now_iso()
    if owned_only:
        # Reset only work owned by a previous process or whose lease has expired.
        cursor = db.execute(
            """
            UPDATE post SET status = 'queued', lease_owner = '', lease_until = NULL, updated_at = ?
            WHERE status = 'publishing'
              AND (lease_owner != ? OR lease_until IS NULL OR lease_until <= ?)
            """,
            (moment, CLAIM_OWNER, moment),
        )
    else:
        # The scheduler publishes one post at a time. A row still marked
        # publishing when a cycle starts was left behind by a crash.
        cursor = db.execute(
            """
            UPDATE post SET status = 'queued', lease_owner = '', lease_until = NULL, updated_at = ?
            WHERE status = 'publishing'
            """,
            (moment,),
        )
    if cursor.rowcount:
        db.commit()


def run_due(db, publisher=publish_claimed):
    reclaim_stuck(db)
    for post_id in claim_due(db, now_iso()):
        publisher(db, post_id)


def weekly_facts(payload):
    posts = list(((payload or {}).get("instagram") or {}).get("posts") or [])
    labels, _weekdays = best_time_summary(posts)
    tags = stronger_hashtags(posts)[:8]
    bits = []
    if labels:
        bits.append("Better hours: " + ", ".join(str(item) for item in labels))
    if tags:
        bits.append("Stronger tags: " + ", ".join(tags))
    for post in sorted(posts, key=post_score, reverse=True)[:5]:
        caption = " ".join(str(post.get("caption") or "").split())[:140]
        if caption:
            bits.append(f"{post_score(post)} from likes, comments, saves, and shares: {caption}")
    return "\n".join(bits)


def weekly_needed(db):
    today = datetime.now(IST).date().isoformat()
    needed = []
    for row in list_accounts(db, active_only=True):
        account = dict(row)
        if account_platform(account) != "facebook":
            continue
        if read_setting(db, "weekly_note_on", account["id"]) == today:
            continue
        snap = db.execute(
            "SELECT payload_json FROM metric_snapshot WHERE id = ?",
            (account["id"],),
        ).fetchone()
        if snap is None:
            continue
        try:
            payload = json.loads(snap["payload_json"])
        except json.JSONDecodeError:
            continue
        facts = weekly_facts(payload)
        if facts:
            needed.append((account, facts))
    return needed


def write_weekly_note(account_id, facts):
    prompt = (
        "Write three short sentences about this Page's recent posts. "
        "Be casual. Do not use hashtags. Do not invent numbers. "
        'Reply with JSON only: {"note": ""}\n\n'
        + facts
    )
    parsed = ollama_chat(prompt, None)
    note = " ".join(str((parsed or {}).get("note") or "").split())[:500] if isinstance(parsed, dict) else ""
    if not note:
        return False
    with db_session() as db:
        today = datetime.now(IST).date().isoformat()
        write_setting(db, "weekly_note", note, account_id)
        write_setting(db, "weekly_note_on", today, account_id)
    return True


def run_weekly(pending):
    try:
        for account, facts in pending:
            try:
                write_weekly_note(account["id"], facts)
            except Exception as error:
                print("weekly:", scrub(error), file=sys.stderr)
    finally:
        if WEEKLY_LOCK.locked():
            WEEKLY_LOCK.release()


def start_weekly(pending):
    if not pending or not WEEKLY_LOCK.acquire(blocking=False):
        return False
    threading.Thread(target=run_weekly, args=(list(pending),), name="personal-poster-weekly", daemon=True).start()
    return True


def maintenance_cycle():
    thanks_on = False
    try:
        maybe_backup()
    except Exception as error:
        LOGGER.warning("backup check failed error=%s", scrub(error))
    with db_session() as db:
        if PUBLISH_JOBS:
            reclaim_stuck(db)
            due = db.execute(
                """
                SELECT COUNT(*) FROM post
                WHERE status IN ('queued', 'retrying') AND publish_at <= ?
                """,
                (now_iso(),),
            ).fetchone()[0]
            heartbeat = parse_iso(state_get(db, "last_jobs_cycle_at"))
            stale = heartbeat is None or (
                datetime.now(timezone.utc) - heartbeat > timedelta(minutes=2)
            )
            if due and not stale:
                jobs.enqueue(
                    db, 1, "publish_due", {},
                    dedupe_key="publish_due:" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M"),
                )
            elif due and stale:
                LOGGER.warning("jobs worker stale; publishing directly")
                run_due(db)
        else:
            run_due(db)
        scan_at = parse_iso(state_get(db, "last_media_scan_at"))
        if scan_at is None or datetime.now(timezone.utc) - scan_at > timedelta(hours=20):
            try:
                reconcile_media(db, delete_orphan_thumbs=False)
                state_set(db, "last_media_scan_at", now_iso())
            except Exception as error:
                LOGGER.warning("media scan failed error=%s", scrub(error))
        saved = [dict(row) for row in list_accounts(db, active_only=False)]
        state_set(db, "last_cycle_at", now_iso())
        if not saved:
            return
        refresh_due_logins(db)
        for row in list_accounts(db, active_only=True):
            account = dict(row)
            if account_platform(account) != "facebook":
                continue
            if analytics_stale(db, account["id"]):
                jobs.enqueue(
                    db, account["workspace_id"], "analytics_refresh",
                    {"account_id": account["id"]},
                    dedupe_key="analytics:%s:%s" % (
                        account["id"], datetime.now(timezone.utc).date().isoformat()
                    ),
                )
            if read_setting(db, "comment_thanks", account["id"]) == "1" or read_setting(db, "comment_likes", account["id"]) == "1":
                thanks_on = True
        db.commit()
    if thanks_on:
        start_comment_thanks()
    try:
        sync_ig_inboxes()
    except Exception as error:
        print("messages:", scrub(error), file=sys.stderr)


def setup_logging():
    """Keep a small rotating log next to the app. Tests do not call this."""
    try:
        LOG_DIR.mkdir(mode=0o700, exist_ok=True)
        if not LOGGER.handlers:
            formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            file_handler = logging.handlers.RotatingFileHandler(
                LOG_DIR / "poster.log", maxBytes=2 * 1024 * 1024, backupCount=3
            )
            file_handler.setFormatter(formatter)
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(formatter)
            LOGGER.addHandler(file_handler)
            LOGGER.addHandler(stream_handler)
            LOGGER.setLevel(logging.INFO)
    except OSError:
        pass


def dir_size(path):
    total = 0
    count = 0
    try:
        for item in Path(path).iterdir():
            try:
                if item.is_file():
                    total += item.stat().st_size
                    count += 1
            except OSError:
                continue
    except OSError:
        return 0, 0
    return total, count


def backup_database(now=None, force=False):
    """Make a WAL-safe online copy of the SQLite database. Returns the new path."""
    if database.is_postgres():
        raise RuntimeError("Use pg_dump for a PostgreSQL backup.")
    now = now or datetime.now(timezone.utc)
    if not Path(DB_PATH).exists() or Path(DB_PATH).stat().st_size == 0:
        return None
    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    daily = BACKUP_DIR / f"data-{stamp}.sqlite"
    if daily.exists() and not force:
        return daily
    source = sqlite3.connect(f"file:{Path(DB_PATH)}?mode=ro", uri=True, timeout=30)
    target = sqlite3.connect(daily)
    try:
        source.backup(target)
        # A single self-contained file is easier to copy and restore than a
        # WAL-mode database with sidecar files.
        target.execute("PRAGMA journal_mode=DELETE").fetchone()
        check = target.execute("PRAGMA integrity_check").fetchone()
        if not check or str(check[0]).lower() != "ok":
            raise RuntimeError("The backup did not pass an integrity check.")
    finally:
        target.close()
        source.close()
    for sidecar in (Path(str(daily) + "-wal"), Path(str(daily) + "-shm")):
        try:
            sidecar.unlink()
        except OSError:
            pass
    os.chmod(daily, 0o600)
    keep_daily = 7
    dailies = sorted(BACKUP_DIR.glob("data-*.sqlite"))
    for old in dailies[:-keep_daily]:
        try:
            old.unlink()
        except OSError:
            continue
    if now.weekday() == 6:  # Sunday
        year, week, _day = now.isocalendar()
        weekly = BACKUP_DIR / f"weekly-{year}-W{week:02d}.sqlite"
        shutil.copy2(daily, weekly)
        os.chmod(weekly, 0o600)
        weeklies = sorted(BACKUP_DIR.glob("weekly-*.sqlite"))
        for old in weeklies[:-4]:
            try:
                old.unlink()
            except OSError:
                continue
    LOGGER.info("backup path=%s", daily)
    try:
        backup_media(now=now)
    except Exception as error:
        LOGGER.warning("media backup failed error=%s", scrub(error))
    return daily


def backup_media(now=None):
    """Hard-link snapshot of immutable media files.

    Media names are random and files are written once, so hard links are both
    cheap and faithful. A file that is later deleted from `media/` still has a
    copy in the snapshot. If the filesystem cannot hard-link, fall back to a
    byte copy.
    """
    if not MEDIA_DIR.is_dir():
        return None
    now = now or datetime.now(timezone.utc)
    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    target = BACKUP_DIR / f"media-{stamp}"
    if target.exists():
        return target
    target.mkdir(mode=0o700)
    files = 0
    total = 0
    for path in MEDIA_DIR.iterdir():
        if not path.is_file():
            continue
        destination = target / path.name
        try:
            os.link(path, destination)
        except OSError:
            try:
                shutil.copy2(path, destination)
            except OSError:
                continue
        files += 1
        try:
            total += path.stat().st_size
        except OSError:
            pass
    manifest = {
        "created_at": now.replace(microsecond=0).isoformat(),
        "files": files,
        "bytes": total,
        "source": str(MEDIA_DIR),
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    snapshots = sorted(BACKUP_DIR.glob("media-*"))
    for old in snapshots[:-3]:
        if not old.is_dir():
            continue
        try:
            shutil.rmtree(old)
        except OSError:
            continue
    LOGGER.info("media backup path=%s files=%s", target, files)
    return target


def media_backup_age():
    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    newest = None
    for path in BACKUP_DIR.glob("media-*"):
        if not path.is_dir():
            continue
        try:
            moment = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if newest is None or moment > newest:
            newest = moment
    if newest is None:
        return None
    return (datetime.now(timezone.utc) - newest).total_seconds()


def verify_sqlite_backup(path):
    """Check a database backup without touching the live database."""
    source = Path(path)
    result = {"path": str(source), "ok": False, "issues": [], "counts": {}}
    if not source.is_file():
        result["issues"].append("The backup file does not exist.")
        return result
    connection = None
    try:
        connection = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        check = connection.execute("PRAGMA integrity_check").fetchone()
        if not check or str(check[0]).lower() != "ok":
            result["issues"].append("The database failed its integrity check.")
        present = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table in ("post", "delivery", "connection", "schema_migrations"):
            if table not in present:
                result["issues"].append(f"The {table} table is missing.")
                continue
            try:
                result["counts"][table] = connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
            except sqlite3.DatabaseError:
                result["issues"].append(f"The {table} table could not be read.")
        if "workspace" in present:
            try:
                result["counts"]["workspace"] = connection.execute(
                    "SELECT COUNT(*) FROM workspace"
                ).fetchone()[0]
            except sqlite3.DatabaseError:
                pass
    except sqlite3.DatabaseError as error:
        result["issues"].append(scrub(error))
    finally:
        if connection is not None:
            connection.close()
    result["ok"] = not result["issues"]
    return result


def postgres_backup_age():
    folder = BACKUP_DIR / "postgres"
    if not folder.is_dir():
        return None
    newest = None
    for path in folder.glob("socreeel-*.dump"):
        try:
            moment = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if newest is None or moment > newest:
            newest = moment
    if newest is None:
        return None
    return (datetime.now(timezone.utc) - newest).total_seconds()


def backup_age():
    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    newest = None
    for path in BACKUP_DIR.glob("*.sqlite"):
        try:
            moment = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if newest is None or moment > newest:
            newest = moment
    if newest is None:
        return None
    return (datetime.now(timezone.utc) - newest).total_seconds()


def maybe_backup(now=None, force=False):
    if database.is_postgres():
        # The socreeel-pgdump systemd timer owns PostgreSQL backups.
        return None
    now = now or datetime.now(timezone.utc)
    age = backup_age()
    if age is not None and age < 20 * 60 * 60 and not force:
        return None
    try:
        return backup_database(now=now, force=force)
    except Exception as error:
        LOGGER.warning("backup failed error=%s", scrub(error))
        return None


def expected_thumb_digests(db):
    keys = set()
    for row in db.execute("SELECT name FROM media_file"):
        keys.add("media:" + str(row["name"]))
    for row in db.execute("SELECT id, media_path, frame_ms, public_image_url FROM post"):
        keys.add(f"cover:{row['id']}")
        parts = [part for part in (row["frame_ms"] or "").split(",") if part.strip()]
        for index in range(max(len(parts), 8)):
            keys.add(f"frame:{row['id']}:{index}")
        if row["media_path"]:
            keys.add("media:" + str(row["media_path"]))
        if row["public_image_url"]:
            keys.add("link:" + str(row["public_image_url"]))
    for row in db.execute("SELECT network, remote_id FROM delivery WHERE remote_id IS NOT NULL"):
        keys.add(f"{row['network']}:{row['remote_id']}")
    return {thumb_digest(key) for key in keys}


def reconcile_media(db=None, delete_orphan_thumbs=False, older_than=3600):
    """Report missing/untracked media and orphan thumbnails. Deletion is opt-in."""
    owned = db is not None
    if db is None:
        db = connect_db()
    try:
        tracked = {str(row["name"]) for row in db.execute("SELECT name FROM media_file")}
        if MEDIA_DIR.is_dir():
            on_disk = {
                path.name
                for path in MEDIA_DIR.iterdir()
                if path.is_file() and safe_media_name(path.name)
            }
            # Only trust an absence when the folder could actually be listed.
            missing = sorted(tracked - on_disk)
            untracked = sorted(on_disk - tracked)
            for name in missing:
                db.execute("DELETE FROM media_file WHERE name = ?", (name,))
            db.commit()
        else:
            missing = []
            untracked = []
        expected = expected_thumb_digests(db)
        cut_off = time.time() - max(0, int(older_than))
        orphans = []
        removed = 0
        if THUMB_DIR.is_dir():
            for path in THUMB_DIR.iterdir():
                if not path.is_file():
                    continue
                stem = path.stem
                if stem in expected:
                    continue
                try:
                    if path.stat().st_mtime > cut_off:
                        continue
                    if delete_orphan_thumbs:
                        path.unlink()
                        removed += 1
                    else:
                        orphans.append(path.name)
                except OSError:
                    continue
        return {
            "missing_media": missing,
            "untracked_media": untracked,
            "orphan_thumbs": orphans,
            "orphan_thumbs_removed": removed,
        }
    finally:
        if not owned:
            db.close()


def catch_up_overdue(db, minutes=None, moment=None):
    """After a long stop, do not publish every missed post in a burst."""
    minutes = CATCH_UP_MINUTES if minutes is None else int(minutes)
    if minutes <= 0:
        return []
    moment = moment or now_iso()
    cutoff = (parse_iso(moment) - timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    rows = db.execute(
        """
        SELECT id FROM post
        WHERE status IN ('queued', 'retrying') AND publish_at < ?
        ORDER BY publish_at, id
        """,
        (cutoff,),
    ).fetchall()
    missed = []
    for row in rows:
        post_id = row["id"]
        message = "Missed while the app was stopped. Retry from Schedule."
        db.execute(
            """
            UPDATE delivery SET status = 'failed', error = ?, error_kind = 'permanent',
                   next_attempt_at = NULL, updated_at = ?
            WHERE post_id = ? AND status != 'published'
            """,
            (message, moment, post_id),
        )
        db.execute(
            "UPDATE post SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
            (message, moment, post_id),
        )
        missed.append(post_id)
    db.commit()
    return missed


def health_payload(now=None):
    now = now or datetime.now(timezone.utc)
    payload = {
        "ok": True,
        "time": now.replace(microsecond=0).isoformat(),
        "queue": {},
        "backup_age_seconds": (
            postgres_backup_age() if database.is_postgres() else backup_age()
        ),
        "backup_kind": "postgres" if database.is_postgres() else "sqlite",
        "media_backup_age_seconds": media_backup_age(),
        "media": {},
        "disk": {},
    }
    try:
        db = connect_db()
        try:
            payload["database"] = db.execute("PRAGMA integrity_check").fetchone()[0]
            payload["queue"] = {
                "queued": db.execute("SELECT COUNT(*) FROM post WHERE status IN ('queued', 'retrying')").fetchone()[0],
                "publishing": db.execute("SELECT COUNT(*) FROM post WHERE status = 'publishing'").fetchone()[0],
                "failed": db.execute("SELECT COUNT(*) FROM post WHERE status = 'failed'").fetchone()[0],
                "retrying": db.execute("SELECT COUNT(*) FROM delivery WHERE status = 'retry'").fetchone()[0],
            }
            row = db.execute("SELECT value FROM app_state WHERE key = 'last_cycle_at'").fetchone()
            payload["last_cycle_at"] = row["value"] if row else None
            row = db.execute("SELECT MAX(updated_at) FROM post WHERE status = 'published'").fetchone()
            payload["last_published_at"] = row[0] if row else None
            payload["jobs"] = {
                row["status"]: row["n"]
                for row in db.execute("SELECT status, COUNT(*) AS n FROM job GROUP BY status")
            }
            row = db.execute("SELECT MAX(updated_at) FROM job").fetchone()
            payload["last_job_at"] = row[0] if row else None
            row = db.execute("SELECT value FROM app_state WHERE key = 'last_jobs_cycle_at'").fetchone()
            payload["last_jobs_cycle_at"] = row["value"] if row else None
        finally:
            db.close()
    except Exception as error:
        payload["ok"] = False
        payload["database_error"] = scrub(error)
    media_size, media_count = dir_size(MEDIA_DIR)
    thumb_size, thumb_count = dir_size(THUMB_DIR)
    payload["media"] = {"bytes": media_size, "files": media_count}
    payload["thumbs"] = {"bytes": thumb_size, "files": thumb_count}
    try:
        usage = shutil.disk_usage(ROOT)
        payload["disk"] = {"free_bytes": usage.free, "total_bytes": usage.total}
    except OSError:
        pass
    backup_seconds = payload.get("backup_age_seconds")
    if payload["ok"] and (backup_seconds is None or backup_seconds > 48 * 60 * 60):
        payload["ok"] = False
        payload["warning"] = (
            "No recent PostgreSQL dump." if database.is_postgres()
            else "No recent database backup."
        )
    return payload


def run_job(db, job):
    kind = str(job.get("kind") or "")
    payload = job.get("payload") or {}
    if kind == "analytics_refresh":
        account_id = int(payload.get("account_id") or 0)
        account = db.execute(
            "SELECT * FROM connection WHERE id = ? AND workspace_id = ?",
            (account_id, int(job.get("workspace_id") or 1)),
        ).fetchone()
        if account is None:
            raise RuntimeError("The account for this analytics job no longer exists.")
        data = decrypt_connection_row(account)
        body = fetch_analytics(data)
        if transient_failure(body):
            raise RuntimeError("Analytics refresh hit a transient network failure.")
        attach_youtube_numbers(db, data, body)
        store_analytics(db, body, account_id)
        refresh_delivery_counts(db, data)
        return
    raise RuntimeError("Unknown job kind: " + kind)


def run_publish_due(db, job):
    """Durable publishing tick. The post/delivery lease still prevents double claims."""
    run_due(db, publisher=publish_claimed)


JOB_HANDLERS = {"analytics_refresh": run_job, "publish_due": run_publish_due}


def jobs_worker():
    while not STOP.is_set():
        worked = 0
        try:
            with db_session() as db:
                worked = jobs.run_once(db, JOB_HANDLERS, owner=jobs.OWNER, limit=1, scrubber=scrub)
                state_set(db, "last_jobs_cycle_at", now_iso())
        except Exception as error:
            print("jobs:", scrub(error), file=sys.stderr)
            LOGGER.exception("job worker failed")
        if not worked:
            time.sleep(5)


def worker():
    while not STOP.is_set():
        try:
            maintenance_cycle()
        except Exception as error:
            print("queue:", scrub(error), file=sys.stderr)
            LOGGER.exception("maintenance failed")
        WAKE.wait(QUEUE_PAUSE_SECONDS)
        WAKE.clear()


def list_posts(db, account_id=None):
    if account_id is None:
        scope = current_workspace_id()
        if scope is not None:
            return db.execute(
                """
                SELECT post.*, campaign.name AS campaign_name, campaign.color AS campaign_color, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error,
                       delivery.likes, delivery.comments, delivery.remote_id, delivery.next_attempt_at,
                       delivery.attempts AS delivery_attempts, delivery.error_kind AS delivery_error_kind,
                       delivery.container_id, delivery.updated_at AS delivery_updated
                FROM post
                LEFT JOIN campaign ON campaign.id = post.campaign_id
                LEFT JOIN delivery ON delivery.post_id = post.id
                WHERE post.workspace_id = ?
                ORDER BY post.publish_at DESC, post.id DESC, delivery.network
                """,
                (int(scope),),
            ).fetchall()
        return db.execute(
            """
            SELECT post.*, campaign.name AS campaign_name, campaign.color AS campaign_color, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error,
                   delivery.likes, delivery.comments, delivery.remote_id, delivery.next_attempt_at,
                   delivery.attempts AS delivery_attempts, delivery.error_kind AS delivery_error_kind,
                   delivery.container_id, delivery.updated_at AS delivery_updated
            FROM post
            LEFT JOIN campaign ON campaign.id = post.campaign_id
            LEFT JOIN delivery ON delivery.post_id = post.id
            ORDER BY post.publish_at DESC, post.id DESC, delivery.network
            """
        ).fetchall()
    scope = current_workspace_id()
    if scope is not None:
        return db.execute(
            """
            SELECT post.*, campaign.name AS campaign_name, campaign.color AS campaign_color, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error,
                   delivery.likes, delivery.comments, delivery.remote_id, delivery.next_attempt_at,
                   delivery.attempts AS delivery_attempts, delivery.error_kind AS delivery_error_kind,
                   delivery.container_id, delivery.updated_at AS delivery_updated
            FROM post
            LEFT JOIN campaign ON campaign.id = post.campaign_id
            LEFT JOIN delivery ON delivery.post_id = post.id
            WHERE post.account_id = ? AND post.workspace_id = ?
            ORDER BY post.publish_at DESC, post.id DESC, delivery.network
            """,
            (int(account_id), int(scope)),
        ).fetchall()
    return db.execute(
        """
        SELECT post.*, campaign.name AS campaign_name, campaign.color AS campaign_color, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error,
               delivery.likes, delivery.comments, delivery.remote_id, delivery.next_attempt_at,
               delivery.attempts AS delivery_attempts, delivery.error_kind AS delivery_error_kind,
               delivery.container_id, delivery.updated_at AS delivery_updated
        FROM post
        LEFT JOIN campaign ON campaign.id = post.campaign_id
        LEFT JOIN delivery ON delivery.post_id = post.id
        WHERE post.account_id = ?
        ORDER BY post.publish_at DESC, post.id DESC, delivery.network
        """,
        (int(account_id),),
    ).fetchall()


def client_disconnected(error):
    if isinstance(error, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return True
    return isinstance(error, ssl.SSLError)


class PosterServer(ThreadingHTTPServer):
    """A phone opens several keep-alive connections at once."""

    daemon_threads = True
    request_queue_size = 64


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def send_response(self, code, message=None):
        if not getattr(self, "request_id", ""):
            self.request_id = secrets.token_hex(6)
        super().send_response(code, message)
        self.send_header("X-Request-ID", self.request_id)
        for key, value in SECURITY_HEADERS:
            self.send_header(key, value)

    def log_message(self, fmt, *args):
        LOGGER.info(
            "%s %s %s",
            self.address_string(), getattr(self, "request_id", "-"), fmt % args,
        )

    def handle_error(self):
        # A browser that leaves mid-response is not a failed publish.
        if client_disconnected(sys.exception()):
            return
        super().handle_error()

    def send_html(self, status, body, headers=None):
        encoded = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        for key, value in headers or []:
            self.send_header(key, value)
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(encoded)

    def send_json(self, status, payload):
        encoded = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(encoded)

    def send_bytes(self, data, content_type, cache="private, no-cache"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def send_file(self, path, content_type, cache="private, no-cache"):
        try:
            stat = Path(path).stat()
        except OSError:
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        size = stat.st_size
        etag = f'"{stat.st_mtime_ns:x}-{size:x}"'
        last_modified = formatdate(stat.st_mtime, usegmt=True)
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", last_modified)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end, status = 0, size - 1, 200
        wanted = str(self.headers.get("Range") or "").strip()
        if wanted.startswith("bytes=") and "," not in wanted and size > 0:
            piece = wanted[len("bytes="):].strip()
            first, _, last = piece.partition("-")
            try:
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                else:
                    length = int(last)
                    start = max(0, size - length)
                    end = size - 1
                if start < 0 or start >= size or end < start:
                    raise ValueError
                end = min(end, size - 1)
                status = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_modified)
        self.send_header("Cache-Control", cache)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if getattr(self, "_head_only", False) or length == 0:
            return
        try:
            with open(path, "rb") as opened:
                opened.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = opened.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError):
            return

    def redirect(self, location, headers=None):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for key, value in headers or []:
            self.send_header(key, value)
        self.end_headers()

    def cookies(self):
        jar = SimpleCookie(self.headers.get("Cookie"))
        return {key: morsel.value for key, morsel in jar.items()}

    def read_body(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_UPLOAD + 2_000_000:
            raise ValueError("That file is larger than 100 MB.")
        return self.rfile.read(length)

    def client_ip(self):
        return str(getattr(self, "client_address", ("", 0))[0] or "")

    def user_agent(self):
        return str(self.headers.get("User-Agent") or "")[:240]

    def session_token(self):
        return self.cookies().get(auth.SESSION_COOKIE) or ""

    def auth_guard(self, path, method):
        """Require a session when SOCREEL_AUTH is enabled.

        Media, thumbnails, fonts, health, and the three auth pages stay public.
        POST requests must also come from this origin; that blocks ordinary
        cross-site form posts without editing every existing form.
        """
        if not auth.enabled():
            return True
        if method == "POST" and not auth.origin_ok(
            self.headers.get("Origin"), self.headers.get("Referer"),
            self.headers.get("Host"), self.headers.get("Sec-Fetch-Site"),
        ):
            clear_account_bar()
            self.close_connection = True
            self.send_html(403, page_shell("Forbidden", error_page(["That request did not come from this app."])))
            return False
        if not auth.login_required(path):
            return True
        with db_session() as db:
            user = auth.session_user(db, self.session_token())
        if user is None:
            clear_account_bar()
            self.close_connection = True
            if method == "GET":
                self.redirect(auth.login_url(self.path))
            else:
                self.send_html(401, page_shell("Sign in", error_page(["Sign in before changing anything."])))
            return False
        action = auth.required_action(path, method)
        if not auth.role_allows(user["role"], action):
            clear_account_bar()
            self.close_connection = True
            self.send_html(403, page_shell("Forbidden", error_page(["Your workspace role cannot do that."])))
            return False
        self.user = user
        with db_session() as db:
            workspaces = [dict(item) for item in auth.workspaces_for_user(db, user["id"])]
        set_request_scope(user["workspace_id"], user["account_id"], user["role"])
        _ACCOUNT_BAR.authenticated = True
        _ACCOUNT_BAR.workspaces = workspaces
        _ACCOUNT_BAR.workspace_id = user["workspace_id"]
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        clear_request_scope()
        set_request_theme(self.cookies().get(THEME_COOKIE), parsed.path)
        if not auth.enabled():
            set_request_scope(1, None, "owner")
        if not self.auth_guard(parsed.path, "GET"):
            return
        if parsed.path in {"/login", "/register", "/verify", "/reset", "/reset/confirm"}:
            clear_account_bar()
        cheap = (
            parsed.path.startswith("/media/")
            or parsed.path.startswith("/thumbs/")
            or parsed.path.startswith("/fonts/")
            or parsed.path in {
                "/login", "/register", "/verify", "/reset", "/reset/confirm",
                "/updates", "/planner/progress", "/healthz", "/health",
            }
        )
        if not cheap:
            bind_request_accounts()
        try:
            if parsed.path == "/login":
                self.handle_login_form(parse_qs(parsed.query))
            elif parsed.path == "/register":
                self.handle_register_form()
            elif parsed.path == "/verify":
                self.handle_verify(parse_qs(parsed.query))
            elif parsed.path == "/reset":
                self.handle_reset_form()
            elif parsed.path == "/reset/confirm":
                self.handle_reset_confirm_form(parse_qs(parsed.query))
            elif parsed.path in {"/healthz", "/health"}:
                payload = health_payload()
                self.send_json(200 if payload.get("ok") else 503, payload)
            elif parsed.path == "/":
                self.handle_home(parse_qs(parsed.query))
            elif parsed.path == "/compose":
                self.handle_compose_form(parse_qs(parsed.query))
            elif parsed.path == "/schedule":
                self.handle_schedule(parse_qs(parsed.query))
            elif parsed.path == "/queue":
                self.handle_queue(parse_qs(parsed.query))
            elif parsed.path == "/library":
                self.handle_library(parse_qs(parsed.query))
            elif parsed.path == "/studio":
                self.handle_studio(parse_qs(parsed.query))
            elif parsed.path == "/settings/account":
                self.handle_account_settings(parse_qs(parsed.query))
            elif parsed.path == "/settings/workspace":
                self.handle_workspace_settings(parse_qs(parsed.query))
            elif parsed.path == "/settings/plan":
                self.handle_plan(parse_qs(parsed.query))
            elif parsed.path == "/approvals":
                self.handle_approvals(parse_qs(parsed.query))
            elif parsed.path == "/reports":
                self.handle_reports(parse_qs(parsed.query))
            elif parsed.path == "/settings/brand":
                self.handle_brand(parse_qs(parsed.query))
            elif parsed.path == "/settings/brand/source":
                self.handle_brand_source(parse_qs(parsed.query))
            elif parsed.path == "/settings/activity":
                self.handle_activity(parse_qs(parsed.query))
            elif parsed.path == "/settings/members":
                self.handle_members(parse_qs(parsed.query))
            elif parsed.path == "/settings/workspaces":
                self.handle_workspaces(parse_qs(parsed.query))
            elif parsed.path == "/search":
                self.handle_search(parse_qs(parsed.query))
            elif parsed.path == "/connections":
                self.handle_connections()
            elif parsed.path == "/messages":
                self.handle_messages(parse_qs(parsed.query))
            elif parsed.path == "/updates":
                self.handle_updates()
            elif parsed.path == "/planner/progress":
                self.handle_planner_progress()
            elif parsed.path.startswith("/media/"):
                self.handle_media(parsed.path[len("/media/"):])
            elif parsed.path.startswith("/thumbs/"):
                self.handle_thumbs(parsed.path[len("/thumbs/"):])
            elif parsed.path.startswith("/fonts/"):
                self.handle_fonts(parsed.path[len("/fonts/"):])
            elif parsed.path == "/auth/meta/start":
                self.handle_start()
            elif parsed.path == "/auth/meta/callback":
                self.handle_callback(parse_qs(parsed.query))
            elif parsed.path == "/auth/youtube/start":
                begin_external_login(self, "youtube")
            elif parsed.path == "/auth/youtube/callback":
                complete_youtube_login(self, parse_qs(parsed.query))
            elif parsed.path == "/auth/linkedin/start":
                begin_external_login(self, "linkedin")
            elif parsed.path == "/auth/linkedin/callback":
                complete_linkedin_login(self, parse_qs(parsed.query))
            elif parsed.path == "/auth/x/start":
                begin_external_login(self, "x")
            elif parsed.path == "/auth/x/callback":
                complete_x_login(self, parse_qs(parsed.query))
            else:
                self.send_html(404, page_shell("Not found", "<p>That page does not exist.</p>"))
        except Exception as error:
            self.send_error_page(error)
        finally:
            clear_account_bar()
            clear_request_scope()

    def do_HEAD(self):
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_POST(self):
        parsed = urlparse(self.path)
        clear_request_scope()
        set_request_theme(self.cookies().get(THEME_COOKIE), parsed.path)
        if not auth.enabled():
            set_request_scope(1, None, "owner")
        if not self.auth_guard(parsed.path, "POST"):
            return
        if parsed.path in {"/login", "/register", "/reset", "/reset/confirm"}:
            clear_account_bar()
        try:
            raw = self.read_body()
            if parsed.path in {"/library/upload", "/settings/brand/source"}:
                fields, uploads = parse_request_body(self.headers.get("Content-Type"), raw, multi=True)
                upload = None
            else:
                fields, upload = parse_request_body(self.headers.get("Content-Type"), raw)
                uploads = []
        except ValueError as error:
            self.send_html(400, page_shell("Error", error_page([str(error)])))
            return
        except Exception as error:
            if client_disconnected(error):
                return
            raise
        if parsed.path not in {"/login", "/register", "/reset", "/reset/confirm"}:
            bind_request_accounts()
        try:
            if parsed.path == "/register":
                self.handle_register_post(fields)
            elif parsed.path == "/login":
                self.handle_login_post(fields)
            elif parsed.path == "/reset":
                self.handle_reset_post(fields)
            elif parsed.path == "/reset/confirm":
                self.handle_reset_confirm_post(fields)
            elif parsed.path == "/logout":
                self.handle_logout()
            elif parsed.path == "/settings/account/password":
                self.handle_account_password(fields)
            elif parsed.path == "/settings/account/email":
                self.handle_account_email(fields)
            elif parsed.path == "/settings/account/sessions":
                self.handle_account_sessions(fields)
            elif parsed.path == "/settings/account/delete":
                self.handle_account_delete(fields)
            elif parsed.path == "/settings/workspace":
                self.handle_workspace_update(fields)
            elif parsed.path == "/settings/plan":
                self.handle_plan_change(fields)
            elif parsed.path == "/settings/workspaces":
                self.handle_workspace_create(fields)
            elif parsed.path == "/settings/workspaces/switch":
                self.handle_workspace_switch(fields)
            elif parsed.path == "/settings/members/add":
                self.handle_member_add(fields)
            elif parsed.path == "/settings/members/role":
                self.handle_member_role(fields)
            elif parsed.path == "/settings/members/remove":
                self.handle_member_remove(fields)
            elif parsed.path == "/auth/meta/choose":
                self.handle_choose(fields.get("page_id") or [])
            elif parsed.path == "/auth/youtube/choose":
                complete_youtube_choice(self, fields.get("channel_id") or [])
            elif parsed.path == "/connections":
                self.handle_connection_action(fields)
            elif parsed.path == "/messages/refresh":
                self.handle_messages_refresh(fields)
            elif parsed.path == "/messages/send":
                self.handle_messages_send(fields)
            elif parsed.path == "/account":
                self.handle_account(fields)
            elif parsed.path == "/compose":
                self.handle_compose_post(fields, upload)
            elif parsed.path == "/posts/action":
                self.handle_action(fields)
            elif parsed.path == "/analytics/refresh":
                self.handle_refresh(fields)
            elif parsed.path == "/analytics/thanks":
                self.handle_thanks(fields)
            elif parsed.path == "/analytics/likes":
                self.handle_likes(fields)
            elif parsed.path == "/analytics/tone":
                self.handle_tone(fields)
            elif parsed.path == "/analytics/reply-suggest":
                self.handle_reply_suggest(fields)
            elif parsed.path == "/analytics/reply-save":
                self.handle_reply_save(fields)
            elif parsed.path == "/planner/settings":
                self.handle_planner_settings(fields)
            elif parsed.path == "/planner/browse":
                self.handle_planner_browse(fields)
            elif parsed.path == "/compose/browse":
                self.handle_compose_browse(fields)
            elif parsed.path == "/hashtags":
                self.handle_hashtags(fields)
            elif parsed.path == "/library/upload":
                self.handle_library_upload(fields, uploads)
            elif parsed.path == "/library/tag":
                self.handle_library_tag(fields)
            elif parsed.path == "/library/delete":
                self.handle_library_delete(fields)
            elif parsed.path == "/approvals/submit":
                self.handle_approval_submit(fields)
            elif parsed.path == "/approvals/decide":
                self.handle_approval_decide(fields)
            elif parsed.path == "/campaigns":
                self.handle_campaigns(fields)
            elif parsed.path == "/settings/theme":
                self.handle_theme(fields)
            elif parsed.path == "/settings/brand":
                self.handle_brand_save(fields)
            elif parsed.path == "/settings/brand/source":
                self.handle_brand_source_save(fields, uploads)
            elif parsed.path == "/settings/brand/source/delete":
                self.handle_brand_source_delete(fields)
            elif parsed.path == "/studio/export":
                self.handle_studio_export(fields)
            elif parsed.path == "/studio/clips":
                self.handle_studio_clips(fields)
            elif parsed.path == "/studio/subtitles":
                self.handle_studio_subtitles(fields)
            elif parsed.path == "/studio/ideas":
                self.handle_studio_ideas(fields)
            elif parsed.path == "/studio/repurpose":
                self.handle_studio_repurpose(fields)
            else:
                self.send_html(404, page_shell("Not found", "<p>That page does not exist.</p>"))
        except Exception as error:
            self.send_error_page(error)
        finally:
            clear_account_bar()
            clear_request_scope()

    def send_error_page(self, error):
        if client_disconnected(error):
            return
        try:
            self.send_html(500, page_shell("Error", error_page([scrub(error)])))
        except Exception as second:
            if not client_disconnected(second):
                raise

    def auth_unavailable(self):
        self.send_html(404, page_shell("Not found", "<p>That page does not exist.</p>"))

    def login_page(self, message="", next_path="/", status=200):
        note = f'<p class="error">{html.escape(message)}</p>' if message else ""
        body = f"""
        <section class="panel auth-panel">
          <h1>Sign in</h1>
          <p class="hint">SocReel keeps your workspace private. Sign in to continue.</p>
          {note}
          <form method="post" action="/login">
            <input type="hidden" name="next" value="{html.escape(auth.safe_next(next_path), quote=True)}">
            <label class="field">Email
              <input type="email" name="email" autocomplete="email" required autofocus>
            </label>
            <label class="field">Password
              <input type="password" name="password" autocomplete="current-password" required>
            </label>
            <p><button type="submit">Sign in</button></p>
          </form>
          <p class="hint">New here? <a href="/register">Create an account</a>. Forgot your password? <a href="/reset">Reset it</a>.</p>
        </section>
        """
        self.send_html(status, page_shell("Sign in", body))

    def register_page(self, message="", email="", status=200):
        note = f'<p class="error">{html.escape(message)}</p>' if message else ""
        body = f"""
        <section class="panel auth-panel">
          <h1>Create an account</h1>
          <p class="hint">Use at least 10 characters for the password. You will verify the email before signing in.</p>
          {note}
          <form method="post" action="/register">
            <label class="field">Email
              <input type="email" name="email" value="{html.escape(email, quote=True)}" autocomplete="email" required autofocus>
            </label>
            <label class="field">Password
              <input type="password" name="password" autocomplete="new-password" required>
            </label>
            <label class="field">Confirm password
              <input type="password" name="confirm" autocomplete="new-password" required>
            </label>
            <p><button type="submit">Create account</button></p>
          </form>
          <p class="hint">Already have an account? <a href="/login">Sign in</a>.</p>
        </section>
        """
        self.send_html(status, page_shell("Create account", body))

    def handle_login_form(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        query = query or {}
        next_path = auth.safe_next((query.get("next") or ["/"])[0])
        message = ""
        if (query.get("verified") or [""])[0] == "1":
            message = "Email verified. Sign in."
        elif (query.get("reset") or [""])[0] == "1":
            message = "Password changed. Sign in."
        elif (query.get("password") or [""])[0] == "1":
            message = "Password changed. Sign in again."
        elif (query.get("deleted") or [""])[0] == "1":
            message = "Deletion request recorded. Every session was signed out."
        self.login_page(message, next_path)

    def handle_register_form(self):
        if not auth.enabled():
            self.auth_unavailable()
            return
        self.register_page()

    def handle_register_post(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        email = (fields.get("email") or [""])[0]
        password = (fields.get("password") or [""])[0]
        confirm = (fields.get("confirm") or [""])[0]
        if not auth.THROTTLE.allow("register:" + self.client_ip(), 5, 3600):
            self.register_page("Too many attempts. Try again later.", email, 429)
            return
        if password != confirm:
            self.register_page("The passwords do not match.", email, 400)
            return
        try:
            with db_session() as db:
                user_id, token = auth.create_user(db, email, password)
                workspace = auth.workspace_for_user(db, user_id)
                auth.audit(
                    db, workspace["id"] if workspace else 1, user_id, "register",
                    email, "", self.client_ip(),
                )
        except ValueError as error:
            self.register_page(str(error), email, 400)
            return
        host = self.headers.get("Host") or "localhost:8000"
        link = auth.verification_url("https://" + host, token)
        if auth.SHOW_VERIFY_LINK:
            body = f"""
            <section class="panel auth-panel">
              <h1>Verify your email</h1>
              <p>Account created. Open this local verification link, then sign in.</p>
              <p><a class="create" href="{html.escape(link, quote=True)}">Verify email</a></p>
              <p class="hint">Email delivery is not configured on this computer, so this link is shown here for local setup.</p>
            </section>
            """
        else:
            body = """
            <section class="panel auth-panel">
              <h1>Check your email</h1>
              <p>Account created. Open the verification link sent to that address, then sign in.</p>
              <p class="hint">If no message arrives, ask the operator to verify the account or configure email delivery.</p>
            </section>
            """
        self.send_html(201, page_shell("Verify your email", body))

    def handle_verify(self, query):
        if not auth.enabled():
            self.auth_unavailable()
            return
        token = (query.get("token") or [""])[0]
        with db_session() as db:
            user = auth.verify_email(db, token)
            if user is not None:
                workspace = auth.workspace_for_user(db, user["id"])
                auth.audit(
                    db, workspace["id"] if workspace else 1, user["id"], "verify_email",
                    user["email"], "", self.client_ip(),
                )
        if user is None:
            body = """
            <section class="panel auth-panel">
              <h1>That link did not work</h1>
              <p>The verification link is invalid, used, or expired.</p>
              <p><a href="/register">Create the account again</a> or <a href="/login">sign in</a>.</p>
            </section>
            """
            self.send_html(400, page_shell("Verify email", body))
            return
        self.redirect("/login?verified=1")

    def handle_reset_form(self):
        if not auth.enabled():
            self.auth_unavailable()
            return
        body = """
        <section class="panel auth-panel">
          <h1>Reset your password</h1>
          <p class="hint">Enter the account email. A one-use reset token is created.</p>
          <form method="post" action="/reset">
            <label class="field">Email
              <input type="email" name="email" autocomplete="email" required autofocus>
            </label>
            <p><button type="submit">Create reset link</button></p>
          </form>
          <p class="hint"><a href="/login">Back to sign in</a>.</p>
        </section>
        """
        self.send_html(200, page_shell("Reset password", body))

    def handle_reset_post(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        email = (fields.get("email") or [""])[0]
        if not auth.THROTTLE.allow("reset:" + self.client_ip(), 5, 3600):
            self.send_html(429, page_shell("Reset password", error_page(["Too many attempts. Try again later."])))
            return
        with db_session() as db:
            token = auth.create_password_reset(db, email)
        host = self.headers.get("Host") or "localhost:8000"
        link_html = ""
        if token and auth.SHOW_VERIFY_LINK:
            link = auth.reset_url("https://" + host, token)
            link_html = (
                '<p><a class="create" href="'
                + html.escape(link, quote=True)
                + '">Reset password</a></p>'
                '<p class="hint">Email delivery is not configured on this computer, so this link is shown here for local setup.</p>'
            )
        body = (
            "<section class=\"panel auth-panel\"><h1>Check your email</h1>"
            "<p>If that email has an account, a one-use reset link has been created. It expires in one hour.</p>"
            + link_html
            + '<p><a href="/login">Back to sign in</a>.</p></section>'
        )
        self.send_html(200, page_shell("Reset password", body))

    def handle_reset_confirm_form(self, query):
        if not auth.enabled():
            self.auth_unavailable()
            return
        token = (query.get("token") or [""])[0]
        if not token:
            self.send_html(400, page_shell("Reset password", error_page(["That reset link is missing a token."])))
            return
        body = f"""
        <section class="panel auth-panel">
          <h1>Choose a new password</h1>
          <p class="hint">Use at least 10 characters. Every existing session will be signed out.</p>
          <form method="post" action="/reset/confirm">
            <input type="hidden" name="token" value="{html.escape(token, quote=True)}">
            <label class="field">New password
              <input type="password" name="password" autocomplete="new-password" required autofocus>
            </label>
            <label class="field">Confirm new password
              <input type="password" name="confirm" autocomplete="new-password" required>
            </label>
            <p><button type="submit">Change password</button></p>
          </form>
        </section>
        """
        self.send_html(200, page_shell("Reset password", body))

    def handle_reset_confirm_post(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        token = (fields.get("token") or [""])[0]
        password = (fields.get("password") or [""])[0]
        confirm = (fields.get("confirm") or [""])[0]
        if password != confirm:
            self.send_html(400, page_shell("Reset password", error_page(["The passwords do not match."])))
            return
        try:
            with db_session() as db:
                user = auth.reset_password(db, token, password)
                if user is not None:
                    workspace = auth.workspace_for_user(db, user["id"])
                    auth.audit(
                        db, workspace["id"] if workspace else 1, user["id"],
                        "password_reset", user["email"], "", self.client_ip(),
                    )
        except ValueError as error:
            self.send_html(400, page_shell("Reset password", error_page([str(error)])))
            return
        if user is None:
            self.send_html(400, page_shell("Reset password", error_page(["That reset link is invalid, used, or expired."])))
            return
        self.redirect("/login?reset=1")

    def handle_login_post(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        email = (fields.get("email") or [""])[0]
        password = (fields.get("password") or [""])[0]
        next_path = auth.safe_next((fields.get("next") or ["/"])[0])
        ip = self.client_ip()
        if not auth.THROTTLE.allow("login-ip:" + ip, 20, 600):
            self.login_page("Too many attempts. Try again later.", next_path, 429)
            return
        if not auth.THROTTLE.allow("login:" + ip + ":" + email.strip().lower(), 5, 600):
            self.login_page("Too many attempts. Try again later.", next_path, 429)
            return
        with db_session() as db:
            user, reason = auth.authenticate(db, email, password)
            if user is None:
                message = {
                    "invalid": "Email or password is wrong.",
                    "unverified": "Verify your email before signing in.",
                    "disabled": "This account is disabled.",
                }.get(reason, "Email or password is wrong.")
                self.login_page(message, next_path, 401)
                return
            old = self.session_token()
            if old:
                auth.revoke_session(db, old)
            token, _csrf = auth.create_session(db, user["id"], self.client_ip(), self.user_agent())
            workspace = auth.workspace_for_user(db, user["id"])
            auth.audit(
                db, workspace["id"] if workspace else 1, user["id"], "login",
                user["email"], "", self.client_ip(),
            )
        self.redirect(next_path, [("Set-Cookie", auth.session_cookie(token))])

    def handle_logout(self):
        if not auth.enabled():
            self.auth_unavailable()
            return
        token = self.session_token()
        if token:
            with db_session() as db:
                auth.revoke_session(db, token)
                if getattr(self, "user", None) is not None:
                    auth.audit(
                        db, self.user["workspace_id"], self.user["id"], "logout",
                        self.user["email"], "", self.client_ip(),
                    )
        self.redirect("/login", [("Set-Cookie", auth.clear_session_cookie())])

    def show_account_settings(self, message="", status=200, notice=""):
        if not auth.enabled():
            self.auth_unavailable()
            return
        user = getattr(self, "user", None)
        if user is None:
            self.redirect("/login?next=/settings/account")
            return
        with db_session() as db:
            fresh = auth.find_user_by_id(db, user["id"])
            sessions = auth.sessions_for_user(db, user["id"])
        if fresh is None:
            self.send_html(404, page_shell("Account", "<p>That account does not exist.</p>"))
            return
        current_id = user["session_id"] if "session_id" in user.keys() else None
        rows = []
        for item in sessions:
            label = "Current" if item["id"] == current_id else "Session"
            if item["revoked_at"]:
                label += " · revoked"
            when = format_ist(item["created_at"])
            seen = format_ist(item["last_seen_at"]) if item["last_seen_at"] else "—"
            agent = item["user_agent"] or "—"
            ip = item["ip"] or "—"
            rows.append(
                "<tr><td>"
                + html.escape(label)
                + "</td><td>"
                + html.escape(when)
                + "</td><td>"
                + html.escape(seen)
                + "</td><td>"
                + html.escape(ip)
                + "</td><td>"
                + html.escape(agent)
                + "</td></tr>"
            )
        notes = {
            "sessions": "Other sessions were signed out.",
            "email": "Email updated. Verify the new address before signing in again.",
        }
        note = notes.get(notice, "")
        note_html = f'<p class="hint">{html.escape(note)}</p>' if note else ""
        error_html = f'<p class="error">{html.escape(message)}</p>' if message else ""
        pending = (
            '<p class="warn">A deletion request is recorded for this account.</p>'
            if fresh["deletion_requested_at"] else ""
        )
        body = f"""
        <section class="panel">
          <h1>Account</h1>
          {error_html}{note_html}{pending}
          <p><strong>{html.escape(fresh["email"])}</strong></p>
          <p class="hint">Verified: {html.escape(format_ist(fresh["email_verified_at"]) or "not yet")} · Created: {html.escape(format_ist(fresh["created_at"]))}</p>
        </section>
        <section class="panel">
          <h2>Change password</h2>
          <form method="post" action="/settings/account/password">
            <label class="field">Current password
              <input type="password" name="current_password" autocomplete="current-password" required>
            </label>
            <label class="field">New password
              <input type="password" name="password" autocomplete="new-password" required>
            </label>
            <label class="field">Confirm new password
              <input type="password" name="confirm" autocomplete="new-password" required>
            </label>
            <p><button type="submit">Change password</button></p>
          </form>
        </section>
        <section class="panel">
          <h2>Change email</h2>
          <p class="hint">The new address has to be verified again, and every session is signed out.</p>
          <form method="post" action="/settings/account/email">
            <label class="field">Current password
              <input type="password" name="current_password" autocomplete="current-password" required>
            </label>
            <label class="field">New email
              <input type="email" name="email" autocomplete="email" required>
            </label>
            <p><button type="submit">Change email</button></p>
          </form>
        </section>
        <section class="panel">
          <h2>Sessions</h2>
          <table class="table"><thead><tr><th>Session</th><th>Started</th><th>Last seen</th><th>IP</th><th>Device</th></tr></thead>
          <tbody>{''.join(rows)}</tbody></table>
          <form method="post" action="/settings/account/sessions">
            <p><button type="submit">Sign out other sessions</button></p>
          </form>
        </section>
        <section class="panel">
          <h2>Delete account</h2>
          <p class="hint">This records a deletion request and signs out every session. It does not erase data yet.</p>
          <form method="post" action="/settings/account/delete">
            <p><button type="submit" class="danger">Request account deletion</button></p>
          </form>
        </section>
        <p><a href="/settings/workspaces">Workspaces</a> · <a href="/settings/workspace">Workspace settings</a> · <a href="/settings/members">Members</a></p>
        """
        self.send_html(status, page_shell("Account", body))

    def handle_library(self, query=None):
        query = query or {}
        search = (query.get("q") or [""])[0]
        kind = (query.get("kind") or ["all"])[0]
        if kind not in {"all", "image", "video"}:
            kind = "all"
        notice = (query.get("notice") or [""])[0]
        workspace_id = current_workspace_id() or 1
        with db_session() as db:
            account_id = selected_account_id(db)
            assets = library_assets(db, workspace_id, search, kind, account_id)
        self.send_html(200, render_library(assets, search, kind, notice))

    def handle_library_upload(self, fields, uploads):
        with db_session() as db:
            account_id = selected_account_id(db)
            if account_id is None:
                self.send_html(400, page_shell("Library", error_page(["Connect a Page first."])))
                return
            workspace_id = current_workspace_id() or 1
            tags = ",".join(clean_tags((fields.get("tags") or [""])[0]))
            saved = 0
            duplicates = 0
            failed = []
            for upload in uploads or []:
                label = Path(upload.get("filename") or "file").name
                data = upload.get("data") or b""
                if not data:
                    failed.append(f"{label}: the file was empty.")
                    continue
                digest = file_sha256(data)
                duplicate = db.execute(
                    "SELECT name FROM media_file WHERE workspace_id = ? AND account_id = ? AND sha256 = ? AND sha256 != ''",
                    (int(workspace_id), int(account_id), digest),
                ).fetchone()
                if duplicate is not None:
                    duplicates += 1
                    continue
                try:
                    stored, kind = save_upload(upload, validate=True)
                except (ValueError, OSError) as error:
                    # One bad file never fails the rest of the batch.
                    failed.append(f"{label}: {scrub(error)}")
                    continue
                details = media_probe(MEDIA_DIR / stored)
                remember_media(
                    db, stored, account_id, kind=kind, size=len(data),
                    sha256=digest, tags=tags, created_at=now_iso(),
                    width=details["width"], height=details["height"],
                    duration_ms=details["duration_ms"],
                )
                saved += 1
        notice = f"Uploaded {saved} file{'s' if saved != 1 else ''}."
        if duplicates:
            notice += f" Skipped {duplicates} duplicate{'s' if duplicates != 1 else ''}."
        if failed:
            notice += f" {len(failed)} file{'s' if len(failed) != 1 else ''} could not be imported."
            notice += " " + " ".join(failed[:3])
            if len(failed) > 3:
                notice += f" And {len(failed) - 3} more."
        self.redirect("/library?notice=" + quote(notice, safe=""))

    def handle_library_tag(self, fields):
        name = (fields.get("name") or [""])[0]
        tags = ",".join(clean_tags((fields.get("tags") or [""])[0]))
        with db_session() as db:
            row = db.execute(
                "SELECT name FROM media_file WHERE name = ? AND workspace_id = ? AND account_id = ?",
                (Path(name).name, current_workspace_id() or 1, selected_account_id(db)),
            ).fetchone()
            if row is None:
                self.send_html(404, page_shell("Library", "<p>That file is not in this workspace.</p>"))
                return
            db.execute("UPDATE media_file SET tags = ? WHERE name = ?", (tags, row["name"]))
            db.commit()
        self.redirect("/library?notice=Tags%20saved.")

    def handle_library_delete(self, fields):
        name = Path((fields.get("name") or [""])[0]).name
        with db_session() as db:
            row = db.execute(
                "SELECT name FROM media_file WHERE name = ? AND workspace_id = ? AND account_id = ?",
                (name, current_workspace_id() or 1, selected_account_id(db)),
            ).fetchone()
            if row is None:
                self.send_html(404, page_shell("Library", "<p>That file is not in this workspace.</p>"))
                return
            used = db.execute(
                "SELECT COUNT(*) FROM post WHERE media_path = ?", (name,)
            ).fetchone()[0]
            if used:
                self.redirect("/library?notice=" + quote("That file is used by a post and was kept.", safe=""))
                return
            delete_media(name, db)
        self.redirect("/library?notice=" + quote("File deleted.", safe=""))

    def handle_queue(self, query=None):
        status_filter = ((query or {}).get("status") or ["active"])[0]
        if status_filter not in {"active", "all", "queued", "retrying", "publishing", "failed", "published", "cancelled"}:
            status_filter = "active"
        with db_session() as db:
            account_id = selected_account_id(db)
            rows = list_posts(db, account_id)
            accounts = [dict(row) for row in list_accounts(db, active_only=False)]
            scope = current_workspace_id()
            post_ids = sorted({int(item["id"]) for item in rows})
            if scope is None:
                attempt_rows = db.execute("SELECT * FROM delivery_attempt ORDER BY id").fetchall()
            else:
                attempt_rows = db.execute(
                    "SELECT * FROM delivery_attempt WHERE workspace_id = ? ORDER BY id",
                    (int(scope),),
                ).fetchall()
            attempt_rows = [item for item in attempt_rows if int(item["post_id"]) in post_ids]
            attempts_map = {}
            for item in attempt_rows:
                attempts_map[(int(item["post_id"]), item["network"])] = dict(item)
        posts = unique_posts(rows)
        if status_filter == "active":
            posts = [item for item in posts if item["row"]["status"] in {"queued", "retrying", "publishing", "failed"}]
        elif status_filter != "all":
            posts = [item for item in posts if item["row"]["status"] == status_filter]
        self.send_html(200, render_queue(posts, accounts, attempts_map, status_filter))

    def handle_account_settings(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        notice = ((query or {}).get("notice") or [""])[0]
        self.show_account_settings(notice=notice)

    def handle_account_password(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        current = (fields.get("current_password") or [""])[0]
        password = (fields.get("password") or [""])[0]
        confirm = (fields.get("confirm") or [""])[0]
        if password != confirm:
            self.show_account_settings("The new passwords do not match.", 400)
            return
        try:
            with db_session() as db:
                auth.change_password(db, self.user["id"], current, password)
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "password_change",
                    self.user["email"], "", self.client_ip(),
                )
        except ValueError as error:
            self.show_account_settings(str(error), 400)
            return
        self.redirect("/login?password=1", [("Set-Cookie", auth.clear_session_cookie())])

    def handle_account_email(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        current = (fields.get("current_password") or [""])[0]
        email = (fields.get("email") or [""])[0]
        try:
            with db_session() as db:
                token = auth.change_email(db, self.user["id"], current, email)
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "email_change",
                    email, "", self.client_ip(),
                )
        except ValueError as error:
            self.show_account_settings(str(error), 400)
            return
        host = self.headers.get("Host") or "localhost:8000"
        link_html = ""
        if auth.SHOW_VERIFY_LINK:
            link = auth.verification_url("https://" + host, token)
            link_html = (
                '<p><a class="create" href="'
                + html.escape(link, quote=True)
                + '">Verify new email</a></p>'
                '<p class="hint">Email delivery is not configured on this computer, so this link is shown here for local setup.</p>'
            )
        body = (
            "<section class=\"panel\"><h1>Verify your new email</h1>"
            "<p>The address changed. Every session was signed out. Open the verification link, then sign in.</p>"
            + link_html
            + '<p><a href="/login">Back to sign in</a>.</p></section>'
        )
        self.send_html(200, page_shell("Verify email", body), [("Set-Cookie", auth.clear_session_cookie())])

    def handle_account_sessions(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            auth.revoke_other_sessions(db, self.user["id"], self.session_token())
        self.redirect("/settings/account?notice=sessions")

    def handle_account_delete(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            auth.request_deletion(db, self.user["id"], self.client_ip(), self.user["workspace_id"])
            auth.audit(
                db, self.user["workspace_id"], self.user["id"], "deletion_request",
                self.user["email"], "", self.client_ip(),
            )
        self.redirect("/login?deleted=1", [("Set-Cookie", auth.clear_session_cookie())])

    def show_workspace_settings(self, message="", status=200, notice=""):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            workspace = auth.workspace_by_id(db, self.user["workspace_id"])
            members = auth.workspace_members(db, self.user["workspace_id"])
        if workspace is None:
            self.send_html(404, page_shell("Workspace", "<p>That workspace does not exist.</p>"))
            return
        notes = {"saved": "Workspace settings saved."}
        note_html = f'<p class="hint">{html.escape(notes.get(notice, ""))}</p>' if notes.get(notice) else ""
        error_html = f'<p class="error">{html.escape(message)}</p>' if message else ""
        body = f"""
        <section class="panel">
          <h1>Workspace settings</h1>
          {error_html}{note_html}
          <p class="hint">{len(members)} member{'' if len(members) == 1 else 's'} · Your role: {html.escape(self.user["role"])}</p>
          <form method="post" action="/settings/workspace">
            <label class="field">Name
              <input type="text" name="name" value="{html.escape(workspace["name"], quote=True)}" required>
            </label>
            <label class="field">Logo URL
              <input type="url" name="logo_url" value="{html.escape(workspace["logo_url"] or "", quote=True)}">
            </label>
            <label class="field">Timezone
              <input type="text" name="timezone" value="{html.escape(workspace["timezone"], quote=True)}" placeholder="Asia/Kolkata">
            </label>
            <label class="field">Language
              <input type="text" name="language" value="{html.escape(workspace["language"], quote=True)}" placeholder="en">
            </label>
            <label class="field">Preferences JSON
              <textarea name="settings_json" rows="5">{html.escape(workspace["settings_json"] or "{}")}</textarea>
            </label>
            <p><button type="submit">Save workspace</button></p>
          </form>
          <p><a href="/settings/members">Members and roles</a> · <a href="/settings/workspaces">Workspaces</a> · <a href="/settings/activity">Activity</a></p>
        </section>
        """
        self.send_html(status, page_shell("Workspace settings", body))

    def handle_plan(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        notice = ((query or {}).get("notice") or [""])[0]
        with db_session() as db:
            workspace_id = int(current_workspace_id() or 1)
            current = plans.workspace_plan(db, workspace_id)
            usage = plans.workspace_usage(db, workspace_id)
        can_change = self.user["role"] in {"owner", "admin"}
        self.send_html(200, page_shell("Plan", render_plan(current, usage, notice, can_change)))

    def handle_plan_change(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        if self.user["role"] not in {"owner", "admin"}:
            self.send_html(403, page_shell("Plan", error_page(["Only an owner or admin can change the plan."])))
            return
        raw = (fields.get("plan") or [""])[0].strip().lower()
        if raw not in plans.PLANS:
            self.send_html(400, page_shell("Plan", error_page(["Choose a valid plan."])))
            return
        key = raw
        with db_session() as db:
            workspace_id = int(current_workspace_id() or 1)
            before = plans.workspace_plan(db, workspace_id)
            plans.set_workspace_plan(db, workspace_id, key)
            auth.audit(
                db, workspace_id, self.user["id"], "plan_change",
                key, before, self.client_ip(),
            )
        self.redirect("/settings/plan?notice=Plan+updated.")

    def handle_workspace_settings(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        notice = ((query or {}).get("notice") or [""])[0]
        self.show_workspace_settings(notice=notice)

    def handle_workspace_update(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        name = (fields.get("name") or [""])[0]
        logo_url = (fields.get("logo_url") or [""])[0]
        timezone_name = (fields.get("timezone") or ["Asia/Kolkata"])[0]
        language = (fields.get("language") or ["en"])[0]
        raw_settings = (fields.get("settings_json") or ["{}"])[0]
        try:
            ZoneInfo(str(timezone_name))
        except Exception:
            self.show_workspace_settings("Use a valid timezone name.", 400)
            return
        try:
            parsed = json.loads(raw_settings or "{}")
            if not isinstance(parsed, dict):
                raise ValueError
            settings_json = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError, json.JSONDecodeError):
            self.show_workspace_settings("Preferences must be a JSON object.", 400)
            return
        try:
            with db_session() as db:
                auth.update_workspace(
                    db, self.user["workspace_id"], name, logo_url,
                    timezone_name, language, settings_json,
                )
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "workspace_update",
                    name, "", self.client_ip(),
                )
        except ValueError as error:
            self.show_workspace_settings(str(error), 400)
            return
        self.redirect("/settings/workspace?notice=saved")

    def render_approvals(self, rows, notice=""):
        cards = []
        role = self.user["role"] if getattr(self, "user", None) else ""
        can_decide = role in {"owner", "admin"}
        for row in rows:
            title = clip(row["hook"] or row["caption"] or "Draft", 120)
            comment = f'<p>{html.escape(row["comment"])}</p>' if row["comment"] else ""
            actions = ""
            if can_decide and row["status"] == approvals.PENDING and row["post_status"] == "draft":
                actions = (
                    f'<form method="post" action="/approvals/decide">'
                    f'<input type="hidden" name="post_id" value="{int(row["post_id"])}">'
                    f'<label class="field">Comment<input type="text" name="comment" maxlength="500"></label>'
                    f'<p><button type="submit" name="decision" value="approve">Approve</button> '
                    f'<button type="submit" name="decision" value="changes">Request changes</button> '
                    f'<button class="danger" type="submit" name="decision" value="reject">Reject</button></p>'
                    f'</form>'
                )
            cards.append(
                '<article class="panel">'
                f'<p><span class="status {html.escape(row["status"])}">{html.escape(row["status"])}</span> '
                f'<span class="hint">version {int(row["version"] or 1)} · {html.escape(format_ist(row["created_at"]))}</span></p>'
                f'<p><a href="/compose?id={int(row["post_id"])}">{html.escape(title)}</a></p>'
                f'{comment}{actions}</article>'
            )
        note = f'<p class="hint">{html.escape(notice)}</p>' if notice else ""
        body = f"""
        <section class="panel">
          <h1>Approvals</h1>
          {note}
          <p class="hint">Owners and admins decide. Editors can submit a draft from Create post. A draft that was never submitted can still be queued.</p>
        </section>
        {''.join(cards) if cards else '<section class="panel"><p>No drafts are waiting in this view.</p></section>'}
        """
        return page_shell("Approvals", body)

    def handle_theme(self, fields):
        theme = (fields.get("theme") or [""])[0]
        if theme not in THEMES:
            theme = DEFAULT_THEME
        target = (fields.get("next") or ["/"])[0]
        if not target.startswith("/") or target.startswith("//"):
            target = "/"
        self.redirect(target, [("Set-Cookie", f"{THEME_COOKIE}={theme}; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=31536000")])

    def handle_campaigns(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        action = (fields.get("action") or [""])[0]
        try:
            with db_session() as db:
                if action == "create":
                    account_id = selected_account_id(db)
                    campaign_id = create_campaign(
                        db, self.user["workspace_id"],
                        (fields.get("name") or [""])[0],
                        (fields.get("color") or [""])[0],
                        (fields.get("start_date") or [""])[0],
                        (fields.get("end_date") or [""])[0],
                        account_id=account_id,
                    )
                    auth.audit(
                        db, self.user["workspace_id"], self.user["id"], "campaign_create",
                        str(campaign_id), "", self.client_ip(),
                    )
                elif action == "delete":
                    raw = (fields.get("campaign_id") or [""])[0]
                    if not str(raw).isdigit() or not delete_campaign(
                        db, int(raw), self.user["workspace_id"], selected_account_id(db),
                    ):
                        raise ValueError("That campaign does not exist.")
                    auth.audit(
                        db, self.user["workspace_id"], self.user["id"], "campaign_delete",
                        raw, "", self.client_ip(),
                    )
                elif action == "assign":
                    raw = (fields.get("post_id") or [""])[0]
                    chosen = (fields.get("campaign_id") or [""])[0]
                    if not str(raw).isdigit() or not assign_campaign(
                        db, int(raw), chosen, self.user["workspace_id"],
                    ):
                        raise ValueError("That post does not exist in this workspace.")
                    auth.audit(
                        db, self.user["workspace_id"], self.user["id"], "campaign_assign",
                        raw, chosen, self.client_ip(),
                    )
                else:
                    raise ValueError("Unknown campaign action.")
        except ValueError as error:
            self.send_html(400, page_shell("Campaigns", error_page([str(error)])))
            return
        self.redirect("/schedule")

    def handle_reports(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        query = query or {}
        try:
            days = int((query.get("days") or ["30"])[0])
        except ValueError:
            days = 30
        if days not in {7, 30, 90}:
            days = 30
        network = (query.get("network") or [""])[0]
        if network not in {"", "instagram", "facebook"}:
            network = ""
        with db_session() as db:
            account_id = selected_account_id(db)
            account = db.execute("SELECT page_name FROM connection WHERE id = ?", (account_id,)).fetchone()
            report = report_data(db, account_id, days, network) if account_id else None
        if report is None:
            self.send_html(400, page_shell("Reports", error_page(["Choose a Page first."])))
            return
        if (query.get("format") or [""])[0] == "csv":
            self.send_bytes(report_csv(report).encode(), "text/csv", cache="no-store")
            return
        self.send_html(200, render_reports(report, account))

    def handle_brand(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        notice = ((query or {}).get("notice") or [""])[0]
        with db_session() as db:
            account_id = selected_account_id(db)
            account = db.execute("SELECT page_name FROM connection WHERE id = ?", (account_id,)).fetchone()
            profile = get_brand_profile(db, account_id) if account_id else {field: "" for field in BRAND_FIELDS}
            workspace_id = account_workspace_id(db, account_id) if account_id else int(current_workspace_id() or 1)
            sources = list_brand_sources(db, workspace_id, account_id) if account_id else []
            caption_prompt = stored_caption_prompt(db, account_id) if account_id else ""
        self.send_html(200, page_shell("Brand", render_brand(account, profile, sources, notice, caption_prompt)))

    def handle_brand_source(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = ((query or {}).get("id") or [""])[0]
        with db_session() as db:
            account_id = selected_account_id(db)
            account = db.execute("SELECT page_name FROM connection WHERE id = ?", (account_id,)).fetchone()
            workspace_id = account_workspace_id(db, account_id) if account_id else int(current_workspace_id() or 1)
            source = (
                get_brand_source(db, workspace_id, account_id, int(raw))
                if account_id is not None and str(raw).isdigit() else None
            )
        if source is None:
            self.send_html(404, page_shell("Brand source", error_page(["That source is not on this Page."])))
            return
        self.send_html(200, page_shell("Brand source", render_brand_source(account, source)))

    def handle_brand_source_save(self, fields, uploads):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            account_id = selected_account_id(db)
            if account_id is None:
                raise ValueError("Choose a Page first.")
            workspace_id = account_workspace_id(db, account_id)
            limit = plans.limit_error(db, workspace_id, "knowledge_sources")
            if limit:
                self.send_html(400, page_shell("Brand", error_page([limit])))
                return
            body = (fields.get("body") or [""])[0]
            filename = ""
            if uploads:
                try:
                    text, filename = brand_source_text(uploads[-1])
                except ValueError as error:
                    self.send_html(400, page_shell("Brand", error_page([str(error)])))
                    return
                body = (text + ("\n\n" + body.strip() if body.strip() else "")).strip()
            try:
                source_id = save_brand_source(
                    db, workspace_id, account_id,
                    (fields.get("title") or [""])[0],
                    (fields.get("kind") or [""])[0],
                    body,
                    filename,
                )
            except ValueError as error:
                self.send_html(400, page_shell("Brand", error_page([str(error)])))
                return
            auth.audit(db, workspace_id, self.user["id"], "brand_source_add", str(source_id), "", self.client_ip())
        self.redirect("/settings/brand?notice=Source+saved.")

    def handle_brand_source_delete(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = (fields.get("source_id") or [""])[0]
        with db_session() as db:
            account_id = selected_account_id(db)
            workspace_id = account_workspace_id(db, account_id) if account_id else int(current_workspace_id() or 1)
            removed = (
                delete_brand_source(db, workspace_id, account_id, int(raw))
                if account_id is not None and str(raw).isdigit() else False
            )
            if removed:
                auth.audit(db, workspace_id, self.user["id"], "brand_source_delete", str(raw), "", self.client_ip())
        self.redirect("/settings/brand?notice=Source+deleted.")

    def handle_brand_save(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            account_id = selected_account_id(db)
            if account_id is None:
                raise ValueError("Choose a Page first.")
            save_brand_profile(db, self.user["workspace_id"], account_id, {
                field: (fields.get(field) or [""])[0] for field in BRAND_FIELDS
            })
            auth.audit(db, self.user["workspace_id"], self.user["id"], "brand_update", str(account_id), "", self.client_ip())
        self.redirect("/settings/brand?notice=Saved.")

    def handle_approvals(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        notice = ((query or {}).get("notice") or [""])[0]
        with db_session() as db:
            rows = approvals.workspace_queue(
                db, self.user["workspace_id"], approvals.PENDING,
                account_id=selected_account_id(db),
            )
        self.send_html(200, self.render_approvals(rows, notice))

    def handle_approval_submit(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = (fields.get("post_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Approvals", error_page(["Missing draft."])))
            return
        try:
            with db_session() as db:
                post = db.execute("SELECT workspace_id, account_id FROM post WHERE id = ?", (int(raw),)).fetchone()
                if post is None or int(post["workspace_id"] or 1) != int(self.user["workspace_id"]):
                    raise ValueError("That draft is not in this workspace.")
                if int(post["account_id"] or 1) != int(selected_account_id(db) or 1):
                    raise ValueError("That draft belongs to another Page.")
                approvals.submit(
                    db, int(raw), self.user["id"], (fields.get("comment") or [""])[0],
                )
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "approval_submit",
                    raw, "", self.client_ip(),
                )
        except ValueError as error:
            self.send_html(400, page_shell("Approvals", error_page([str(error)])))
            return
        self.redirect("/approvals?notice=Submitted%20for%20approval.")

    def handle_approval_decide(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = (fields.get("post_id") or [""])[0]
        decision = (fields.get("decision") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Approvals", error_page(["Missing draft."])))
            return
        try:
            with db_session() as db:
                post = db.execute("SELECT workspace_id, account_id FROM post WHERE id = ?", (int(raw),)).fetchone()
                if post is None or int(post["workspace_id"] or 1) != int(self.user["workspace_id"]):
                    raise ValueError("That draft is not in this workspace.")
                if int(post["account_id"] or 1) != int(selected_account_id(db) or 1):
                    raise ValueError("That draft belongs to another Page.")
                approvals.decide(
                    db, int(raw), self.user["id"], self.user["role"], decision,
                    (fields.get("comment") or [""])[0],
                )
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "approval_" + decision,
                    raw, (fields.get("comment") or [""])[0][:200], self.client_ip(),
                )
        except ValueError as error:
            self.send_html(400, page_shell("Approvals", error_page([str(error)])))
            return
        self.redirect("/approvals?notice=Decision%20saved.")

    def handle_activity(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        query = query or {}
        chosen = (query.get("action") or [""])[0]
        search = (query.get("q") or [""])[0]
        with db_session() as db:
            entries = audit_entries(db, self.user["workspace_id"], chosen, search)
            actions = audit_actions(db, self.user["workspace_id"])
        self.send_html(
            200,
            render_activity(
                entries, actions, chosen, search,
                show_ip=self.user["role"] in {"owner", "admin"},
            ),
        )

    def show_members(self, message="", status=200, notice=""):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            workspace = auth.workspace_by_id(db, self.user["workspace_id"])
            members = auth.workspace_members(db, self.user["workspace_id"])
            workspaces = auth.workspaces_for_user(db, self.user["id"])
        if workspace is None:
            self.send_html(404, page_shell("Members", "<p>That workspace does not exist.</p>"))
            return
        role = self.user["role"]
        available = ["admin", "editor", "analyst", "viewer"]
        if role == "owner":
            available = ["owner"] + available
        rows = []
        for member in members:
            options = "".join(
                f'<option value="{option}"{" selected" if option == member["role"] else ""}>{option}</option>'
                for option in available
            )
            remove = (
                '<button type="submit" class="danger">Remove</button>'
                if member["id"] != self.user["id"]
                else '<span class="hint">You</span>'
            )
            rows.append(
                "<tr><td>"
                + html.escape(member["email"])
                + "</td><td>"
                + f'<form method="post" action="/settings/members/role">'
                + f'<input type="hidden" name="user_id" value="{int(member["id"])}">'
                + f'<select name="role" aria-label="Role for {html.escape(member["email"], quote=True)}">{options}</select> '
                + '<button type="submit">Save</button></form>'
                + "</td><td>"
                + f'<form method="post" action="/settings/members/remove">'
                + f'<input type="hidden" name="user_id" value="{int(member["id"])}">'
                + remove
                + "</form></td></tr>"
            )
        switch_rows = []
        for item in workspaces:
            current = " (current)" if int(item["id"]) == int(self.user["workspace_id"]) else ""
            switch_rows.append(
                f'<option value="{int(item["id"])}"{" selected" if current else ""}>'
                + html.escape(item["name"] + current)
                + "</option>"
            )
        notes = {"added": "Member added.", "removed": "Member removed.", "role": "Role updated."}
        note_html = f'<p class="hint">{html.escape(notes.get(notice, ""))}</p>' if notes.get(notice) else ""
        error_html = f'<p class="error">{html.escape(message)}</p>' if message else ""
        body = f"""
        <section class="panel">
          <h1>Members and roles</h1>
          {error_html}{note_html}
          <p class="hint">{html.escape(workspace["name"])} · Your role: {html.escape(role)}</p>
          <table class="table"><thead><tr><th>Email</th><th>Role</th><th></th></tr></thead>
          <tbody>{''.join(rows)}</tbody></table>
        </section>
        <section class="panel">
          <h2>Add a member</h2>
          <p class="hint">The person needs an account on this app first.</p>
          <form method="post" action="/settings/members/add">
            <label class="field">Email
              <input type="email" name="email" required>
            </label>
            <label class="field">Role
              <select name="role">{''.join(f'<option value="{option}">{option}</option>' for option in available)}</select>
            </label>
            <p><button type="submit">Add member</button></p>
          </form>
        </section>
        <section class="panel">
          <h2>Workspaces</h2>
          <form method="post" action="/settings/workspaces/switch">
            <label class="field">Switch workspace
              <select name="workspace_id">{''.join(switch_rows)}</select>
            </label>
            <p><button type="submit">Switch</button></p>
          </form>
          <form method="post" action="/settings/workspaces">
            <label class="field">New workspace name
              <input type="text" name="name" required>
            </label>
            <p><button type="submit">Create workspace</button></p>
          </form>
        </section>
        """
        self.send_html(status, page_shell("Members", body))

    def handle_members(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        notice = ((query or {}).get("notice") or [""])[0]
        self.show_members(notice=notice)

    def handle_workspaces(self, query=None):
        if not auth.enabled():
            self.auth_unavailable()
            return
        with db_session() as db:
            workspaces = auth.workspaces_for_user(db, self.user["id"])
        rows = []
        for item in workspaces:
            current = int(item["id"]) == int(self.user["workspace_id"])
            rows.append(
                "<tr><td>"
                + html.escape(item["name"])
                + "</td><td>"
                + html.escape(item["role"])
                + "</td><td>"
                + ("Current" if current else
                   f'<form method="post" action="/settings/workspaces/switch">'
                   f'<input type="hidden" name="workspace_id" value="{int(item["id"])}">'
                   '<button type="submit">Switch</button></form>')
                + "</td></tr>"
            )
        body = f"""
        <section class="panel">
          <h1>Workspaces</h1>
          <table class="table"><thead><tr><th>Name</th><th>Role</th><th></th></tr></thead>
          <tbody>{''.join(rows)}</tbody></table>
        </section>
        <section class="panel">
          <h2>Create a workspace</h2>
          <form method="post" action="/settings/workspaces">
            <label class="field">Name
              <input type="text" name="name" required>
            </label>
            <p><button type="submit">Create workspace</button></p>
          </form>
        </section>
        """
        self.send_html(200, page_shell("Workspaces", body))

    def handle_workspace_create(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        name = (fields.get("name") or [""])[0]
        try:
            with db_session() as db:
                workspace_id = auth.create_workspace(db, name, self.user["id"])
                auth.set_session_workspace(db, self.session_token(), workspace_id)
                auth.audit(
                    db, workspace_id, self.user["id"], "workspace_create",
                    name, "", self.client_ip(),
                )
        except ValueError as error:
            self.send_html(400, page_shell("Workspaces", error_page([str(error)])))
            return
        self.redirect("/settings/workspace")

    def handle_workspace_switch(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = (fields.get("workspace_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Workspaces", error_page(["Choose a workspace."])))
            return
        with db_session() as db:
            if not auth.set_session_workspace(db, self.session_token(), int(raw)):
                self.send_html(403, page_shell("Workspaces", error_page(["You are not a member of that workspace."])))
                return
            auth.audit(
                db, int(raw), self.user["id"], "workspace_switch",
                str(raw), "", self.client_ip(),
            )
        self.redirect("/")

    def handle_member_add(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        email = (fields.get("email") or [""])[0]
        role = (fields.get("role") or ["viewer"])[0]
        with db_session() as db:
            user = auth.find_user_by_email(db, " ".join(email.split()).lower())
            if user is None:
                self.show_members("That email does not have an account yet.", 400)
                return
            limit = plans.limit_error(db, self.user["workspace_id"], "members")
            if limit:
                self.show_members(limit, 400)
                return
            try:
                auth.add_member(db, self.user["workspace_id"], user["id"], role, self.user["role"])
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "member_add",
                    user["email"], role, self.client_ip(),
                )
            except ValueError as error:
                self.show_members(str(error), 400)
                return
        self.redirect("/settings/members?notice=added")

    def handle_member_role(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = (fields.get("user_id") or [""])[0]
        role = (fields.get("role") or [""])[0]
        if not str(raw).isdigit():
            self.show_members("Choose a member.", 400)
            return
        with db_session() as db:
            try:
                auth.set_member_role(
                    db, self.user["workspace_id"], int(raw), role,
                    self.user["role"], self.user["id"],
                )
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "member_role",
                    str(raw), role, self.client_ip(),
                )
            except ValueError as error:
                self.show_members(str(error), 400)
                return
        self.redirect("/settings/members?notice=role")

    def handle_member_remove(self, fields):
        if not auth.enabled():
            self.auth_unavailable()
            return
        raw = (fields.get("user_id") or [""])[0]
        if not str(raw).isdigit():
            self.show_members("Choose a member.", 400)
            return
        with db_session() as db:
            try:
                auth.remove_member(
                    db, self.user["workspace_id"], int(raw),
                    self.user["role"], self.user["id"],
                )
                auth.audit(
                    db, self.user["workspace_id"], self.user["id"], "member_remove",
                    str(raw), "", self.client_ip(),
                )
            except ValueError as error:
                self.show_members(str(error), 400)
                return
        self.redirect("/settings/members?notice=removed")

    def handle_messages(self, query=None):
        query = query or {}
        selected = (query.get("c") or [""])[0]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.send_html(200, render_messages(None, [], [], ""))
                return
            remember_creator(db, creator, opened)
            account = dict(creator)
            if account.get("ig_user_id"):
                write_setting(db, "ig_message_watch", "1", account["id"])
            conversations = [dict(row) for row in ig_conversations(db, account)]
            thread = [dict(row) for row in ig_thread(db, account, selected)] if selected else []
            notice = read_setting(db, "ig_message_notice", account["id"]) or ""
        self.send_html(200, render_messages(account, conversations, thread, selected, notice))

    def handle_messages_refresh(self, fields):
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.redirect("/messages")
                return
            remember_creator(db, creator, opened)
            account = dict(creator)
        sync_ig_account(account)
        self.redirect("/messages")

    def handle_messages_send(self, fields):
        conversation_id = (fields.get("conversation_id") or [""])[0]
        body = (fields.get("body") or [""])[0]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.send_html(400, render_messages(None, [], [], "", error="Choose a Page first."))
                return
            remember_creator(db, creator, opened)
            account = dict(creator)
            conversation = load_ig_conversation(db, account, conversation_id)
            if conversation is None:
                conversations = [dict(row) for row in ig_conversations(db, account)]
                self.send_html(
                    400,
                    render_messages(
                        account, conversations, [], conversation_id,
                        error="That chat is not on this Page.",
                    ),
                )
                return
            conversation = dict(conversation)
        message_id, error = send_ig_reply(account, conversation, body)
        with db_session() as db:
            if error:
                write_setting(db, "ig_message_notice", error, account["id"])
            else:
                store_sent_message(
                    db, account, conversation_id, message_id, " ".join(str(body or "").split()),
                )
                write_setting(db, "ig_message_notice", "Sent.", account["id"])
        self.redirect("/messages?c=" + quote(conversation_id, safe=""))

    def handle_thanks(self, fields):
        enabled = (fields.get("enabled") or ["0"])[-1] == "1"
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.redirect(home_after(fields))
                return
            remember_creator(db, creator, opened)
            write_setting(db, "comment_thanks", "1" if enabled else "0", creator["id"])
            if not enabled:
                write_setting(db, "comment_notice", "", creator["id"])
        if enabled:
            start_comment_thanks()
        self.redirect(home_after(fields))

    def handle_likes(self, fields):
        enabled = (fields.get("enabled") or ["0"])[-1] == "1"
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.redirect(home_after(fields))
                return
            remember_creator(db, creator, opened)
            write_setting(db, "comment_likes", "1" if enabled else "0", creator["id"])
            if not enabled:
                write_setting(db, "comment_like_notice", "", creator["id"])
        if enabled:
            start_comment_thanks()
        self.redirect(home_after(fields))

    def handle_tone(self, fields):
        text = (fields.get("reply_tone") or [""])[0].strip()[:800]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.redirect(home_after(fields))
                return
            remember_creator(db, creator, opened)
            write_setting(db, "reply_tone", text, creator["id"])
        self.redirect(home_after(fields))

    def handle_reply_suggest(self, fields):
        comment_id = (fields.get("comment_id") or [""])[0]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.send_html(400, page_shell("Analytics", error_page(["Choose a Page first."])))
                return
            remember_creator(db, creator, opened)
            hold = db.execute(
                """
                SELECT comment_id, kind, body, author FROM comment_hold
                WHERE comment_id = ? AND account_id = ?
                """,
                (comment_id, creator["id"]),
            ).fetchone()
            if hold is None:
                self.send_html(400, page_shell("Analytics", error_page(["That waiting comment is no longer available."])))
                return
            suggestion, error = suggest_comment_reply(db, creator["id"], dict(hold))
            if error:
                self.send_html(400, page_shell("Analytics", error_page([error])))
                return
            auth.audit(
                db, int(creator["workspace_id"] or 1), self.user["id"] if getattr(self, "user", None) else None,
                "comment_reply_suggest", comment_id, "", self.client_ip(),
            )
        self.redirect(home_after(fields))

    def handle_reply_save(self, fields):
        comment_id = (fields.get("comment_id") or [""])[0]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.send_html(400, page_shell("Analytics", error_page(["Choose a Page first."])))
                return
            remember_creator(db, creator, opened)
            hold = db.execute(
                "SELECT comment_id FROM comment_hold WHERE comment_id = ? AND account_id = ?",
                (comment_id, creator["id"]),
            ).fetchone()
            if hold is None:
                self.send_html(400, page_shell("Analytics", error_page(["That waiting comment is no longer available."])))
                return
            try:
                save_comment_suggestion(
                    db, int(creator["workspace_id"] or 1), creator["id"], comment_id,
                    (fields.get("body") or [""])[0],
                    (fields.get("sentiment") or ["neutral"])[0],
                    (fields.get("sensitive") or [""])[0] == "1",
                    (fields.get("reason") or [""])[0],
                )
            except ValueError as error:
                self.send_html(400, page_shell("Analytics", error_page([str(error)])))
                return
            auth.audit(
                db, int(creator["workspace_id"] or 1), self.user["id"] if getattr(self, "user", None) else None,
                "comment_reply_edit", comment_id, "", self.client_ip(),
            )
        self.redirect(home_after(fields))

    def handle_home(self, query=None):
        query = query or {}
        view_network = query_network(query)
        try:
            range_days = int((query.get("range") or ["90"])[0])
        except ValueError:
            range_days = 30
        if range_days not in {7, 30, 90}:
            range_days = 90
        channel = None
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None and opened is None:
                row = None
            elif creator is None:
                self.send_html(200, render_external_screen(opened, "Analytics"))
                return
            elif remember_creator(db, creator, opened):
                self.redirect(adopted_location("home", query))
                return
            else:
                row = creator
                channel = creator_channel(list_accounts(db, active_only=True), row)
            if row is None:
                body = """
                <section class="panel">
                  <h1>Analytics</h1>
                  <p>Add a Facebook login on Connections. Each Page you turn on appears in the menu.</p>
                  <p><a class="create" href="/connections">Connections</a></p>
                </section>
                """
                self.send_html(200, page_shell("Connect", body))
                return
            snapshot = db.execute(
                "SELECT * FROM metric_snapshot WHERE id = ?",
                (row["id"],),
            ).fetchone()
            notice = login_notice(db, row) or None
            thanks = {
                "enabled": read_setting(db, "comment_thanks", row["id"]) == "1",
                "notice": read_setting(db, "comment_notice", row["id"]) or "",
                "likes": read_setting(db, "comment_likes", row["id"]) == "1",
                "like_notice": read_setting(db, "comment_like_notice", row["id"]) or "",
            }
            replies = {
                item["comment_id"]: {"message": item["message"], "at": item["created_at"]}
                for item in db.execute(
                    "SELECT comment_id, message, created_at FROM comment_reply WHERE workspace_id = ?",
                    (int(row["workspace_id"] or 1),),
                )
            }
            holds = [
                dict(item)
                for item in db.execute(
                    """
                    SELECT comment_id, kind, body, author FROM comment_hold
                    WHERE account_id = ? AND kind IN ('question', 'complaint')
                    ORDER BY created_at DESC
                    LIMIT 8
                    """,
                    (row["id"],),
                )
            ]
            tone = read_setting(db, "reply_tone", row["id"]) or ""
            suggestions = list_comment_suggestions(db, int(row["workspace_id"] or 1), row["id"])
            history = [
                dict(item)
                for item in db.execute(
                    """
                    SELECT fetched_at, network, followers, views, interactions, reach FROM metric_point
                    WHERE account_id = ?
                    """,
                    (row["id"],),
                )
            ]
            cutoff = datetime.now(timezone.utc) - timedelta(days=range_days)
            history = [
                item for item in history
                if (parse_iso(item.get("fetched_at")) or cutoff) >= cutoff
            ]
            if snapshot is not None:
                try:
                    payload = json.loads(snapshot["payload_json"])
                except (TypeError, json.JSONDecodeError):
                    payload = None
                if isinstance(payload, dict):
                    changed = False
                    for network in ("instagram", "facebook"):
                        block = payload.get(network)
                        if isinstance(block, dict) and not block.get("month"):
                            month = stored_month(db, row["id"], network)
                            if month:
                                block["month"] = month
                                changed = True
                    if changed:
                        snapshot = dict(snapshot)
                        snapshot["payload_json"] = json.dumps(payload)
            weeks = account_week_lines(db, row["id"] if row is not None else None)
            reel_hours = stored_reel_hours(db, row["id"])
            own_tags = own_hashtag_ranks(db, row["id"])
            account_id = int(row["id"]) if row is not None else None
            queue_groups = unique_posts(list_posts(db, account_id))
            active_rows = [row] if row is not None else []
            attention = {
                "failed": sum(1 for item in queue_groups if item["row"]["status"] == "failed"),
                "retrying": sum(1 for item in queue_groups if item["row"]["status"] == "retrying"),
                "drafts": sum(1 for item in queue_groups if item["row"]["status"] == "draft"),
                "connections": sum(1 for item in active_rows if login_note(item)),
            }
            statuses = [item["row"]["status"] for item in queue_groups]
            now = datetime.now(timezone.utc)
            upcoming = []
            for item in queue_groups:
                post_row = item["row"]
                if post_row["status"] not in {"queued", "retrying"} and not (
                    post_row["status"] == "draft" and draft_is_scheduled(post_row)
                ):
                    continue
                moment = parse_iso(post_row["publish_at"])
                if moment is None or moment < now:
                    continue
                title = clip(
                    (post_row["hook"] if "hook" in post_row.keys() else "")
                    or post_row["caption"]
                    or post_row["media_kind"]
                    or "Post",
                    70,
                )
                upcoming.append({
                    "id": int(post_row["id"]),
                    "title": title,
                    "when": format_ist(post_row["publish_at"]),
                    "status": post_row["status"],
                    "_sort": moment,
                })
            upcoming.sort(key=lambda item: item["_sort"])
            activity = []
            for entry in audit_entries(db, current_workspace_id() or 1, limit=4):
                actor = entry["actor_email"] or ("System" if entry["user_id"] is None else f"User {entry['user_id']}")
                activity.append({
                    "action": entry["action"] or "activity",
                    "when": format_ist(entry["created_at"]),
                    "actor": actor,
                })
            overview = {
                "published": statuses.count("published"),
                "scheduled": statuses.count("queued") + statuses.count("retrying"),
                "drafts": statuses.count("draft"),
                "failed": statuses.count("failed"),
                "accounts": len(active_rows),
                "upcoming": upcoming[:4],
                "activity": activity,
            }
        self.send_html(
            200,
            render_home(
                row, snapshot, notice, thanks, replies, history, holds, tone, weeks, reel_hours, own_tags,
                network=view_network, channel=channel, attention=attention, overview=overview,
                range_days=range_days, suggestions=suggestions,
            ),
        )

    def compose_extras(self, db):
        account_id = selected_account_id(db) or 1
        sets = db.execute(
            "SELECT id, name, body FROM hashtag_set WHERE account_id = ? ORDER BY name, id",
            (account_id,),
        ).fetchall()
        return [dict(item) for item in sets], list_library(db, account_id)

    def prefill_form(self, db, query, row):
        selected = ["facebook", "instagram"] if row and row["ig_user_id"] else ["facebook"]
        form = {"networks": selected, "when": "now", "publish_local": "", "caption": "", "public_image_url": "", "tags": "", "reuse_media": ""}
        media = (query.get("media") or [""])[0]
        if re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", media) and (MEDIA_DIR / media).is_file():
            form["reuse_media"] = media
        at = (query.get("at") or [""])[0]
        if re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", at or ""):
            hour, minute = (int(part) for part in at.split(":"))
            moment = datetime.now(IST).replace(hour=hour, minute=minute, second=0, microsecond=0)
            if moment <= datetime.now(IST) + timedelta(minutes=1):
                moment += timedelta(days=1)
            form["when"] = "schedule"
            form["publish_local"] = moment.strftime("%Y-%m-%dT%H:%M")
        day = (query.get("day") or [""])[0]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            slots = parse_slots(read_setting(db, "slots", selected_account_id(db)) or "")
            hour = slots[0] if slots else "18:00"
            form["when"] = "schedule"
            form["publish_local"] = f"{day}T{hour}"
        elif (query.get("slot") or [""])[0] == "next":
            slots = parse_slots(read_setting(db, "slots", selected_account_id(db)) or "")
            moment = next_slot(slots)
            if moment is not None:
                form["when"] = "schedule"
                form["publish_local"] = moment.strftime("%Y-%m-%dT%H:%M")
        return form

    def handle_studio_ideas(self, fields):
        raw = (fields.get("post_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Reel Studio", error_page(["Choose a draft."])))
            return
        action = (fields.get("action") or [""])[0]
        with db_session() as db:
            account_id = selected_account_id(db)
            if action == "suggest":
                _, error = generate_ideas(db, int(raw), account_id, (fields.get("instruction") or [""])[0])
            elif action == "apply":
                error = apply_idea(
                    db, int(raw), account_id,
                    (fields.get("kind") or [""])[0], (fields.get("text") or [""])[0],
                )
            else:
                error = "Unknown ideas action."
        if error:
            self.send_html(400, page_shell("Reel Studio", error_page([error])))
            return
        self.redirect(f"/studio?draft={int(raw)}")

    def handle_studio_repurpose(self, fields):
        raw = (fields.get("post_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Reel Studio", error_page(["Choose a draft."])))
            return
        networks = [
            network for network in ("facebook", "instagram", "youtube")
            if (fields.get(f"network_{network}") or [""])[0]
        ]
        with db_session() as db:
            account_id = selected_account_id(db)
            updated, error = repurpose_draft(
                db, int(raw), account_id,
                (fields.get("source_kind") or ["current"])[0],
                (fields.get("source_post_id") or [""])[0],
                (fields.get("brief") or [""])[0],
                networks,
            )
        if error:
            self.send_html(400, page_shell("Reel Studio", error_page([error])))
            return
        self.redirect(f"/studio?draft={int(raw)}&notice=Variants+generated+for+{'+'.join(updated)}.")

    def handle_studio_subtitles(self, fields):
        raw = (fields.get("post_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Reel Studio", error_page(["Choose a draft."])))
            return
        action = (fields.get("action") or [""])[0]
        with db_session() as db:
            account_id = selected_account_id(db)
            if action == "transcribe":
                count, error = transcribe_subtitles(db, int(raw), account_id)
            elif action == "save":
                rows = parse_srt((fields.get("srt") or [""])[0])
                if not rows:
                    error = "Could not read any SRT cues."
                else:
                    save_subtitles(db, int(raw), account_id, rows)
                    error = None
            elif action == "burn":
                stored, error = burn_subtitles(db, int(raw), account_id)
            else:
                error = "Unknown subtitle action."
        if error:
            self.send_html(400, page_shell("Reel Studio", error_page([error])))
            return
        self.redirect(f"/studio?draft={int(raw)}")

    def handle_studio_clips(self, fields):
        raw = (fields.get("post_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Reel Studio", error_page(["Choose a draft."])))
            return
        action = (fields.get("action") or [""])[0]
        with db_session() as db:
            account_id = selected_account_id(db)
            error = None
            if action == "add":
                error = add_clip(
                    db, int(raw), (fields.get("source_name") or [""])[0],
                    (fields.get("start") or ["0"])[0], (fields.get("end") or ["0"])[0],
                    account_id,
                )
            elif action == "remove":
                error = remove_clip(db, (fields.get("clip_id") or ["0"])[0], int(raw), account_id)
            elif action in {"up", "down"}:
                error = move_clip(
                    db, (fields.get("clip_id") or ["0"])[0], int(raw), account_id, action,
                )
            elif action == "render":
                stored, error = render_clips(db, int(raw), account_id)
            else:
                error = "Unknown clip action."
        if error:
            self.send_html(400, page_shell("Reel Studio", error_page([error])))
            return
        self.redirect(f"/studio?draft={int(raw)}")

    def handle_studio_export(self, fields):
        raw = (fields.get("post_id") or [""])[0]
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Reel Studio", error_page(["Choose a draft."])))
            return
        with db_session() as db:
            stored, error = export_reel(
                db, int(raw), (fields.get("preset") or [""])[0],
                selected_account_id(db),
            )
        if error:
            self.send_html(400, page_shell("Reel Studio", error_page([error])))
            return
        self.redirect("/studio?notice=" + quote("Exported " + stored))

    def handle_studio(self, query=None):
        query = query or {}
        notice = (query.get("notice") or [""])[0]
        draft_id = (query.get("draft") or [""])[0]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if opened is not None and creator is None:
                self.send_html(200, render_external_screen(opened, "Reel Studio"))
                return
            account_id = int(creator["id"]) if creator is not None else selected_account_id(db)
            if account_id is None:
                self.send_html(200, render_studio(None, [], [], [], None, [], None))
                return
            row = creator or load_connection(db)
            reel_inbox = read_setting(db, "reel_inbox", account_id) or ""
            slots = parse_slots(read_setting(db, "slots", account_id) or "")
            caption_prompt = stored_caption_prompt(db, account_id)
            caption_notice = caption_prompt_notice(db, account_id)
            prepare_status = load_prepare_status(db, account_id)
            chosen_music_mode = music_mode(db, account_id)
            chosen_music_mix = music_mix_on(db, account_id)
            chosen_checks = qc_choices(db, account_id)
            has_instagram = bool(creator and creator["ig_user_id"])
            has_youtube = creator_channel(list_accounts(db, active_only=True), creator) is not None if creator is not None else False
            prepare_networks = stored_prepare_networks(db, account_id, has_instagram, has_youtube)
            times = smart_times(db, account_id)
            rows = list_posts(db, account_id)
            drafts = [post for post in unique_posts(rows) if post["row"]["status"] == "draft"]
            workspace_id = current_workspace_id() or int(row["workspace_id"] or 1)
            library = library_assets(db, workspace_id, account_id=account_id)
            clip_draft = None
            clips = []
            clip_videos = [item["name"] for item in library if item["kind"] == "video"]
            clip_duration_ms = None
            subtitle_text = ""
            ideas = None
            repurpose_sources = []
            for item in unique_posts(rows):
                source_row = item["row"]
                if source_row["status"] == "cancelled":
                    continue
                repurpose_sources.append({
                    "id": int(source_row["id"]),
                    "label": source_row["hook"] or source_row["caption"] or source_row["media_kind"] or "Post",
                    "status": source_row["status"],
                })
                if len(repurpose_sources) >= 30:
                    break
            repurpose_networks = supported_repurpose_networks(db, account_id)
            if str(draft_id).isdigit():
                candidate = db.execute(
                    "SELECT * FROM post WHERE id = ? AND status = 'draft' AND account_id = ?",
                    (int(draft_id), account_id),
                ).fetchone()
                if candidate is not None:
                    clip_draft = dict(candidate)
                    clips = list_clips(db, candidate["id"])
                    subtitle_text = format_srt(list_subtitles(db, candidate["id"]))
                    ideas = load_ideas(db, candidate["id"])
                    if candidate["media_path"]:
                        seconds = media_seconds(MEDIA_DIR / candidate["media_path"])
                        clip_duration_ms = int(seconds * 1000) if seconds else None
                        if candidate["media_path"] not in clip_videos:
                            clip_videos.insert(0, candidate["media_path"])
        reel_files, reel_error = list_reels(reel_inbox) if reel_inbox else ([], None)
        prepare_tools = render_prepare_tools(
            caption_prompt, prepare_status, chosen_music_mode, caption_notice,
            chosen_music_mix, chosen_checks, "", prepare_networks,
            has_instagram, has_youtube,
        )
        prepare_html, _prompt_html = prepare_tools.split("<!-- tool-split -->", 1)
        self.send_html(
            200,
            render_studio(
                row, drafts, library, reel_files,
                reel_error, slots, prepare_status, has_youtube,
                notice, clip_draft, clips, clip_videos, clip_duration_ms, subtitle_text, ideas, times,
                repurpose_sources, repurpose_networks, prepare_html,
            ),
        )

    def handle_compose_form(self, query):
        with db_session() as db:
            row = load_connection(db)
            if row is not None and account_platform(row) != "facebook":
                self.send_html(200, render_external_screen(row, "Create post"))
                return
            sets, library = self.compose_extras(db) if row is not None else ([], [])
            post_id = (query.get("id") or [""])[0]
            notice = BROWSE_NOTICES.get((query.get("notice") or [""])[0], "")
            picked, pick_error = picked_file_fields(query)
            messages = [item for item in (notice, pick_error) if item]
            if not post_id or row is None:
                show = row is not None and (
                    query.get("day") or query.get("slot") or query.get("media") or query.get("file") or query.get("at")
                )
                form = self.prefill_form(db, query, row) if show else None
                if picked:
                    if form is None:
                        selected = ["facebook", "instagram"] if row and row["ig_user_id"] else ["facebook"]
                        form = {
                            "networks": selected,
                            "when": "now",
                            "publish_local": "",
                            "caption": "",
                            "hook": "",
                            "public_image_url": "",
                            "tags": "",
                            "reuse_media": "",
                        }
                    form.update(picked)
                self.send_html(200, render_compose(row, messages or None, form, sets=sets, library=library))
                return
            post = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
            variants = list_variants(db, post["id"]) if post is not None else {}
            approval = approvals.latest(db, post["id"]) if post is not None else None
            owner = row["id"]
        if post is not None and int(post["account_id"] or 1) != int(owner):
            self.redirect("/schedule")
            return
        if post is None or post["status"] not in {"queued", "draft"}:
            self.send_html(400, page_shell("Compose", error_page(["Only a draft or a queued post can be edited."])))
            return
        stored_time = parse_iso(post["publish_at"])
        keep_time = stored_time is not None and stored_time > datetime.now(timezone.utc) + timedelta(minutes=1)
        form = {
            "caption": post["caption"],
            "hook": post["hook"] if "hook" in post.keys() else "",
            "public_image_url": post["public_image_url"] or "",
            "networks": (post["networks"] or "").split(","),
            "tags": (post["tags"] or "").replace(",", ", "),
            "when": "schedule",
            "publish_local": ist_input_value(post["publish_at"]) if post["status"] == "queued" or keep_time else "",
            "reuse_media": post["media_path"] or "",
        }
        form.update(picked)
        self.send_html(200, render_compose(
            row, messages or None, form, post["id"], sets, library, variants, approval,
        ))

    def handle_updates(self):
        if database.is_postgres():
            try:
                connection = connect_db()
                try:
                    version = updates_version(connection)
                finally:
                    connection.close()
            except Exception:
                version = "empty"
            self.send_json(200, {"version": version})
            return
        if not Path(DB_PATH).exists():
            self.send_json(200, {"version": "empty"})
            return
        connection = sqlite3.connect(f"file:{Path(DB_PATH)}?mode=ro", uri=True, timeout=5)
        try:
            version = updates_version(connection)
        except sqlite3.OperationalError:
            version = "empty"
        finally:
            connection.close()
        self.send_json(200, {"version": version})

    def handle_planner_progress(self):
        if database.is_postgres():
            try:
                connection = connect_db()
                try:
                    payload = planner_progress_payload(connection)
                finally:
                    connection.close()
            except Exception:
                payload = {"running": True}
            self.send_json(200, payload)
            return
        if not Path(DB_PATH).exists():
            self.send_json(200, {"running": False})
            return
        connection = sqlite3.connect(f"file:{Path(DB_PATH)}?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            payload = planner_progress_payload(connection)
        except sqlite3.OperationalError:
            payload = {"running": True}
        finally:
            connection.close()
        self.send_json(200, payload)

    def handle_schedule(self, query=None):
        query = query or {}
        view_network = query_network(query)
        campaign_filter = (query.get("campaign") or [""])[0]
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if opened is not None and creator is None:
                self.send_html(200, render_external_screen(opened, "Planning"))
                return
            if creator is not None and remember_creator(db, creator, opened):
                self.redirect(adopted_location("schedule", query))
                return
            account_id = int(creator["id"]) if creator is not None else selected_account_id(db)
            if account_id is None and auth.enabled():
                self.send_html(
                    200,
                    page_shell(
                        "Planning",
                        '<section class="panel"><h1>Planning</h1>'
                        '<p>Add a Facebook Page on Connections before planning posts.</p>'
                        '<p><a class="create" href="/connections">Connections</a></p></section>',
                    ),
                )
                return
            rows = list_posts(db, account_id)
            campaigns = [dict(item) for item in list_campaigns(db, account_id=account_id)]
            if campaign_filter:
                rows = [item for item in rows if str(item["campaign_id"] or "") == campaign_filter]
            slots = parse_slots(read_setting(db, "slots", account_id) or "")
            if account_id is None:
                hashtags = []
            else:
                hashtags = [
                    dict(item)
                    for item in db.execute(
                        "SELECT id, name, body FROM hashtag_set WHERE account_id = ? ORDER BY name, id",
                        (account_id,),
                    ).fetchall()
                ]
            reel_inbox = read_setting(db, "reel_inbox", account_id) or ""
            music_dir = read_setting(db, "music_dir", account_id) or ""
            music_volume = stored_volume(db, "music_volume", 80, account_id)
            video_volume = stored_volume(db, "video_volume", 40, account_id)
            music_cursor = read_setting(db, "music_next", account_id) or "0"
            chosen_music_mode = music_mode(db, account_id)
            chosen_music_mix = music_mix_on(db, account_id)
            chosen_checks = qc_choices(db, account_id)
            snapshot_id = account_id or 1
            snapshot = db.execute(
                "SELECT payload_json FROM metric_snapshot WHERE id = ?",
                (snapshot_id,),
            ).fetchone()
            caption_prompt = stored_caption_prompt(db, account_id)
            caption_notice = caption_prompt_notice(db, account_id)
            prepare_status = load_prepare_status(db, account_id)
            queue_notice = read_setting(db, "planner_notice", account_id) or ""
            if queue_notice:
                write_setting(db, "planner_notice", "", account_id)
            has_instagram = bool(creator and creator["ig_user_id"])
            has_youtube = creator_channel(list_accounts(db, active_only=True), creator) is not None if creator is not None else False
            prepare_networks = stored_prepare_networks(db, account_id, has_instagram, has_youtube)
        reel_files, reel_error = list_reels(reel_inbox) if reel_inbox else ([], None)
        music_root, music_error = safe_music_root(music_dir)
        tracks = track_files(music_root) if music_root else []
        music_next = ""
        if tracks:
            try:
                cursor = int(music_cursor)
            except ValueError:
                cursor = 0
            music_next = tracks[cursor % len(tracks)].name
        good_labels, good_weekdays = [], set()
        if snapshot is not None:
            try:
                payload = json.loads(snapshot["payload_json"])
                good_labels, good_weekdays = best_time_summary((payload.get("instagram") or {}).get("posts") or [])
            except json.JSONDecodeError:
                pass
        selected = (query.get("post") or [""])[0]
        select_all = (query.get("select") or [""])[0] == "all"
        month = (query.get("view") or [""])[0] == "month"
        view_mode = (query.get("view") or [""])[0]
        day = (query.get("day") or [""])[0]
        pick = (query.get("pick") or [""])[0]
        if pick not in {"reel", "music"}:
            pick = ""
        use = (query.get("use") or [""])[0]
        if use not in {"reel", "music"}:
            use = ""
        listing = None
        reel_value = reel_inbox
        music_value = music_dir
        if pick:
            start = (query.get("at") or [""])[0] or (reel_inbox if pick == "reel" else music_dir)
            listing = browse_listing(start, pick)
        elif use:
            picked, _folder_error = folder_inside_home((query.get("path") or [""])[0])
            if picked is not None:
                if use == "reel":
                    reel_value = str(picked)
                else:
                    music_value = str(picked)
        browse_notice = BROWSE_NOTICES.get((query.get("notice") or [""])[0], "")
        finished = bool(prepare_status) and prepare_status.get("stage") == "done"
        self.send_html(
            200,
            render_schedule(
                rows,
                selected_id=selected,
                select_all=select_all,
                month=month,
                slots=slots,
                hashtags=hashtags,
                reel_inbox=reel_value,
                reel_files=reel_files,
                reel_error=reel_error,
                pick=pick,
                listing=listing,
                saved_reel=reel_inbox,
                saved_music=music_dir,
                good_labels=good_labels,
                good_weekdays=good_weekdays,
                music_dir=music_value,
                music_volume=music_volume,
                video_volume=video_volume,
                music_count=len(tracks),
                music_next=music_next,
                music_error=music_error,
                music_mode=chosen_music_mode,
                music_mix=chosen_music_mix,
                checks=chosen_checks,
                caption_prompt=caption_prompt,
                caption_notice=caption_notice,
                prepare_status=prepare_status,
                queue_notice=queue_notice,
                browse_notice=browse_notice,
                network=view_network,
                prepare_networks=prepare_networks,
                has_instagram=has_instagram,
                has_youtube=has_youtube,
                view=view_mode,
                day=day,
                campaigns=campaigns,
                campaign_filter=campaign_filter,
            ),
        )
        if finished:
            with db_session() as db:
                current_account = selected_account_id(db)
                current = load_prepare_status(db, current_account)
                if current and current.get("stage") == "done":
                    write_setting(db, "prepare_status", "", current_account)

    def handle_planner_browse(self, fields):
        target = (fields.get("target") or [""])[0]
        post = (fields.get("post") or [""])[0]
        select_all = (fields.get("select") or [""])[0] == "all"
        month = (fields.get("view") or [""])[0] == "month"
        network = posted_network(fields)
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is not None:
                remember_creator(db, creator, opened)
                account_id = int(creator["id"])
            else:
                account_id = selected_account_id(db)
            if account_id is None and auth.enabled():
                self.redirect(schedule_href(network=network))
                return
            if planner_is_limited(network, account_has_youtube(db, account_id)):
                self.redirect(schedule_href(network=network))
                return
            if target not in {"reel", "music"}:
                self.redirect(schedule_href(post, select_all, month, network=network))
                return
            key = "reel_inbox" if target == "reel" else "music_dir"
            start = read_setting(db, key, account_id) or ""
        root, _error = storage_directory(start)
        chosen, error = open_picker(True, str(root) if root else str(home_directory()))
        if error:
            self.redirect(schedule_href(post, select_all, month, notice="window", network=network))
            return
        if not chosen:
            self.redirect(schedule_href(post, select_all, month, network=network))
            return
        folder, folder_error = storage_directory(chosen)
        if folder is None:
            code = "outside" if folder_error and "home directory" in folder_error else "window"
            self.redirect(schedule_href(post, select_all, month, notice=code, network=network))
            return
        self.redirect(schedule_href(post, select_all, month, use=target, path=str(folder), network=network))

    def handle_compose_browse(self, fields):
        post_id = (fields.get("post_id") or [""])[0]
        chosen, error = open_picker(False, str(home_directory()))
        parts = {}
        if str(post_id).isdigit():
            parts["id"] = str(int(post_id))
        if error:
            parts["notice"] = "window"
        elif chosen:
            path, file_error = storage_file(chosen)
            if path is None:
                if file_error and "100 MB" in file_error:
                    parts["notice"] = "large"
                elif file_error and "jpg" in (file_error or ""):
                    parts["notice"] = "file"
                elif file_error and "home directory" in (file_error or ""):
                    parts["notice"] = "outside"
                else:
                    parts["notice"] = "missing"
            else:
                parts["file"] = str(path)
        location = "/compose" + (("?" + urlencode(parts)) if parts else "")
        self.redirect(location)

    def media_workspace_allowed(self, name, require_owner=True):
        if not auth.enabled():
            return True
        with db_session() as db:
            user = auth.session_user(db, self.session_token())
            row = db.execute(
                "SELECT workspace_id, account_id FROM media_file WHERE name = ?", (name,)
            ).fetchone()
            if user is not None:
                if row is None:
                    return not require_owner
                if int(row["workspace_id"] or 1) != int(user["workspace_id"]):
                    return False
                account_id = current_account_id()
                if account_id is not None and int(row["account_id"] or 1) != int(account_id):
                    return False
                return True
            # Instagram must fetch a public image without a session. The
            # configured public base URL is the only unauthenticated path.
            return bool(public_base())

    def handle_media(self, name):
        safe = Path(name).name
        if safe != name or not re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", safe):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        if not self.media_workspace_allowed(safe):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        path = MEDIA_DIR / safe
        if not path.is_file():
            with db_session() as db:
                row = db.execute(
                    "SELECT sha256 FROM media_file WHERE name = ?", (safe,)
                ).fetchone()
            sha = str(row["sha256"] or "") if row is not None else ""
            if sha and object_store.STORE.exists(sha):
                object_path = object_store.object_path(sha)
                types = {
                    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                    ".webp": "image/webp", ".mp4": "video/mp4",
                    ".mov": "video/quicktime", ".m4v": "video/mp4",
                }
                content_type = types.get(path.suffix.lower(), "application/octet-stream")
                if object_path is not None:
                    self.send_file(object_path, content_type, cache="private, max-age=31536000, immutable")
                else:
                    self.send_bytes(object_store.STORE.read(sha), content_type, cache="private, max-age=31536000, immutable")
                return
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        types = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".mp4": "video/mp4",
            ".mov": "video/quicktime",
            ".m4v": "video/mp4",
        }
        self.send_file(path, types.get(path.suffix.lower(), "application/octet-stream"), cache="private, max-age=31536000, immutable")

    def handle_thumbs(self, name):
        safe = Path(name).name
        if safe != name or not re.fullmatch(r"[0-9a-f]{20}\.(jpg|png|webp)", safe):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        if auth.enabled():
            with db_session() as db:
                if auth.session_user(db, self.session_token()) is None:
                    self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
                    return
        if not self.media_workspace_allowed(safe, require_owner=False):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        path = THUMB_DIR / safe
        if not path.is_file():
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        types = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
        self.send_file(path, types[path.suffix.lower()])

    def handle_fonts(self, name):
        safe = Path(name).name
        if safe != name or not re.fullmatch(r"[A-Za-z0-9._-]+\.woff2", safe):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        path = FONT_DIR / safe
        if not path.is_file():
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        self.send_file(path, "font/woff2", cache="public, max-age=31536000, immutable")

    def handle_compose_post(self, fields, upload):
        with db_session() as db:
            row = load_connection(db)
            if row is None:
                self.send_html(400, page_shell("Compose", error_page(["Add a Facebook login on Connections first."])))
                return
            if account_platform(row) != "facebook":
                label = platform_label(account_platform(row))
                self.send_html(400, page_shell("Create post", error_page([f"Publishing to {label} is not built yet."])))
                return
            caption = (fields.get("caption") or [""])[0]
            hook = " ".join((fields.get("hook") or [""])[0].split())[:180]
            public_image_url = (fields.get("public_image_url") or [""])[0].strip()
            networks = [item for item in fields.get("networks") or [] if item in {"facebook", "instagram"}]
            when = (fields.get("when") or ["now"])[0]
            intent = (fields.get("intent") or ["schedule"])[0]
            tags = ",".join(clean_tags((fields.get("tags") or [""])[0]))
            post_id_raw = (fields.get("post_id") or [""])[0]
            sets, library = self.compose_extras(db)
            existing = None
            if post_id_raw:
                existing = db.execute("SELECT * FROM post WHERE id = ?", (post_id_raw,)).fetchone()
                if existing is not None and int(existing["account_id"] or 1) != int(row["id"]):
                    self.redirect("/schedule")
                    return
                if existing is None or existing["status"] not in {"queued", "draft"}:
                    self.send_html(400, page_shell("Compose", error_page(["Only a draft or a queued post can be edited."])))
                    return
            if existing is not None and "youtube" in (existing["networks"] or "").split(","):
                # The composer has no YouTube checkbox; keep the target set in
                # Planning instead of silently dropping it on save.
                if "youtube" not in networks:
                    networks.append("youtube")
            if existing is None and intent != "generate":
                limit = plans.limit_error(db, int(row["workspace_id"] or 1), "posts_month")
                if limit:
                    self.send_html(400, page_shell("Compose", error_page([limit])))
                    return
            media_path = existing["media_path"] if existing else None
            media_kind = existing["media_kind"] if existing else None
            reuse = (fields.get("reuse_media") or [""])[0]
            if not media_path and re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", reuse) and (MEDIA_DIR / reuse).is_file():
                media_path = reuse
                media_kind = media_kind_for(reuse)
            variant_inputs = variants_from_fields(fields, networks)
            form_state = {
                "caption": caption,
                "hook": hook,
                "public_image_url": public_image_url,
                "networks": networks,
                "tags": tags.replace(",", ", "),
                "when": when,
                "publish_local": (fields.get("publish_local") or [""])[0],
                "reuse_media": media_path or "",
                "local_file": (fields.get("local_file") or [""])[0],
                "local_name": Path((fields.get("local_file") or [""])[0]).name,
                "ai_brief": (fields.get("ai_brief") or [""])[0],
            }
            if intent == "generate":
                try:
                    brief = form_state["ai_brief"] or caption
                    generated = ollama_chat(
                        caption_prompt(
                            brief or "Write a short post for this Page.",
                            liked_tags(db, row["id"]), "",
                            brand_profile_text(db, row["id"]),
                            brand_knowledge_text(
                                db, row["id"],
                                " ".join([brief, caption, form_state.get("tags") or ""]),
                            ),
                        ),
                        None,
                    )
                    if not isinstance(generated, dict):
                        raise RuntimeError("The model did not return a caption.")
                    form_state["hook"] = " ".join(str(generated.get("hook") or "").split())[:180]
                    form_state["caption"] = str(generated.get("caption") or "").strip()
                    form_state["tags"] = ", ".join(merge_tags(generated.get("tags"), liked_tags(db, row["id"])))
                    messages = ["Draft generated. Review it before scheduling."]
                    self.send_html(200, render_compose(
                        row, messages, form_state, existing["id"] if existing else None,
                        sets, library, variant_inputs,
                    ))
                except Exception as error:
                    messages = [scrub(error)]
                    self.send_html(200, render_compose(
                        row, messages, form_state, existing["id"] if existing else None,
                        sets, library, variant_inputs,
                    ))
                return
            try:
                if media_path and not media_allowed(db, media_path, row["id"]):
                    raise ValueError("That saved file belongs to another account.")
                local_file = form_state["local_file"]
                if upload is None and local_file:
                    path, file_error = storage_file(local_file)
                    if file_error:
                        raise ValueError(file_error)
                    upload = {"filename": path.name, "data": path.read_bytes(), "type": ""}
                if upload is not None:
                    media_kind = media_kind_for(upload["filename"])
                    if media_kind is None:
                        raise ValueError("Use a jpg, png, or webp image, or an mp4 or mov video.")
                    if len(upload["data"]) > MAX_UPLOAD:
                        raise ValueError("That file is larger than 100 MB.")
                saving_draft = intent == "draft"
                publish_now = intent == "publish_now"
                if publish_now:
                    if existing is not None:
                        blocked = approvals.queue_block(db, existing["id"])
                        if blocked:
                            raise ValueError(blocked)
                        if approvals.latest(db, existing["id"]) is not None:
                            raise ValueError(
                                "This draft has approval history. Approve it, then queue it from Planning."
                            )
                    publish_at = now_iso()
                elif when == "schedule" and (fields.get("publish_local") or [""])[0]:
                    publish_at = parse_ist_local((fields.get("publish_local") or [""])[0])
                elif saving_draft:
                    publish_at = now_iso()
                elif when == "schedule":
                    raise ValueError("Pick a date and time.")
                else:
                    publish_at = now_iso()
                if upload is not None:
                    media_path, media_kind = save_upload(upload, validate=True)
                    media_size = len(upload["data"])
                elif media_path:
                    try:
                        media_size = (MEDIA_DIR / media_path).stat().st_size
                    except OSError:
                        media_size = None
                else:
                    media_size = None
                media_details = media_probe(MEDIA_DIR / media_path) if media_path else None
                if saving_draft:
                    messages = validate_draft(caption, media_kind, public_image_url, hook)
                else:
                    messages = validate_compose(
                        caption,
                        networks,
                        media_kind,
                        public_image_url,
                        bool(row["ig_user_id"]),
                        publish_at,
                        hook,
                        media_size=media_size,
                        media_details=media_details,
                    )
                variant_messages = []
                for network, variant in variant_inputs.items():
                    variant_media = variant.get("media_path") or media_path
                    variant_kind = media_kind_for(variant_media) if variant_media else media_kind
                    variant_url = variant.get("public_image_url") or public_image_url
                    if variant.get("media_path") and not media_allowed(db, variant["media_path"], row["id"]):
                        variant_messages.append(f"{network.title()} variant: that saved file belongs to another account.")
                        continue
                    if variant_media and not (MEDIA_DIR / variant_media).is_file():
                        variant_messages.append(f"{network.title()} variant: the media file is missing.")
                        continue
                    try:
                        variant_size = (MEDIA_DIR / variant_media).stat().st_size if variant_media else media_size
                    except OSError:
                        variant_size = media_size
                    variant_details = media_probe(MEDIA_DIR / variant_media) if variant_media else media_details
                    if saving_draft:
                        reasons = validate_draft(variant["caption"], variant_kind, variant_url, variant["hook"])
                    else:
                        reasons = validate_compose(
                            variant["caption"], [network], variant_kind, variant_url,
                            bool(row["ig_user_id"]), publish_at, variant["hook"],
                            media_size=variant_size, media_details=variant_details,
                        )
                    variant_messages.extend(f"{network.title()} variant: {item}" for item in reasons)
                if messages or variant_messages:
                    if upload is not None:
                        delete_media(media_path)
                    raise ValueError("\n".join(messages + variant_messages))
                if upload is not None:
                    remember_media(
                        db, media_path, row["id"],
                        width=(media_details or {}).get("width"),
                        height=(media_details or {}).get("height"),
                        duration_ms=(media_details or {}).get("duration_ms"),
                    )
                    if existing and existing["media_path"] and existing["media_path"] != media_path:
                        delete_media(existing["media_path"], db, existing["id"])
                elif media_path:
                    remember_media(db, media_path, row["id"])
                status = "draft" if saving_draft else "queued"
            except ValueError as error:
                messages = [line for line in str(error).split("\n") if line]
                self.send_html(400, render_compose(row, messages, form_state, existing["id"] if existing else None, sets, library, variant_inputs))
                return
            if existing:
                update_saved_post(db, existing["id"], caption, media_path, media_kind, public_image_url, networks, publish_at, tags, status, hook=hook)
                saved_id = existing["id"]
            else:
                saved_id = insert_post(
                    db, caption, media_path, media_kind, public_image_url, networks, publish_at,
                    status=status, tags=tags, hook=hook, account_id=row["id"],
                )
            save_variants(db, saved_id, row["workspace_id"], variant_inputs)
            approvals.note_material_change(db, saved_id)
            actor = self.user["id"] if getattr(self, "user", None) is not None else None
            auth.audit(
                db, row["workspace_id"], actor,
                "post_save" if intent == "draft" else "post_queue",
                str(saved_id), ",".join(networks), self.client_ip(),
            )
        if intent != "draft":
            WAKE.set()
        self.redirect(f"/schedule?post={saved_id}")

    def handle_action(self, fields):
        action = (fields.get("action") or [""])[0]
        post_id = (fields.get("post_id") or [""])[0]
        if not str(post_id).isdigit():
            self.send_html(400, page_shell("Schedule", error_page(["Missing post."])))
            return
        saved = int(post_id)
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is not None:
                remember_creator(db, creator, opened)
                account_id = int(creator["id"])
            else:
                account_id = selected_account_id(db)
            if not post_on_account(db, saved, account_id):
                ok = False
            elif action == "cancel":
                ok = cancel_post(db, saved)
            elif action == "retry":
                chosen_network = (fields.get("delivery_network") or [""])[0]
                if chosen_network not in {"facebook", "instagram", "youtube", "instagram_story"}:
                    chosen_network = None
                ok = retry_post(db, saved, chosen_network)
            elif action == "cancel_network":
                chosen_network = (fields.get("delivery_network") or [""])[0]
                if chosen_network not in {"facebook", "instagram", "youtube", "instagram_story"}:
                    chosen_network = ""
                ok = cancel_delivery(db, saved, chosen_network)
            elif action == "duplicate":
                limit = plans.limit_error(db, int(current_workspace_id() or 1), "posts_month")
                if limit:
                    self.send_html(400, page_shell("Schedule", error_page([limit])))
                    return
                saved = duplicate_post(db, saved)
                ok = saved is not None
            else:
                ok = False
        if not ok:
            self.send_html(400, page_shell("Schedule", error_page(["That post can no longer be changed."])))
            return
        with db_session() as db:
            actor = self.user["id"] if getattr(self, "user", None) is not None else None
            auth.audit(
                db, current_workspace_id() or 1, actor, "post_" + action,
                str(saved), "", self.client_ip(),
            )
        if action == "retry":
            WAKE.set()
        if action == "cancel_network":
            self.redirect("/queue?status=active")
            return
        self.redirect(schedule_href(saved, month=(fields.get("view") or [""])[0] == "month", network=posted_network(fields)))

    def handle_refresh(self, fields=None):
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None:
                self.redirect(home_after(fields))
                return
            remember_creator(db, creator, opened)
            copied = dict(creator)
        payload = fetch_analytics(copied)
        with db_session() as db:
            attach_youtube_numbers(db, copied, payload)
            store_analytics(db, payload, copied["id"])
            try:
                refresh_delivery_counts(db, copied)
            except Exception as error:
                print("results:", scrub(error), file=sys.stderr)
        self.redirect(home_after(fields))

    def handle_planner_settings(self, fields):
        action = (fields.get("action") or [""])[0]
        chosen = posted_network(fields)
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is None and opened is not None and account_platform(opened) != "facebook":
                self.redirect("/schedule")
                return
            if creator is not None:
                remember_creator(db, creator, opened)
                account_id = int(creator["id"])
            else:
                account_id = selected_account_id(db)
            if account_id is None:
                if auth.enabled():
                    self.send_html(400, page_shell("Planning", error_page(["Connect a Page first."])))
                    return
                account_id = 1
            has_youtube = account_has_youtube(db, account_id)
            if planner_is_limited(chosen, has_youtube):
                self.redirect(schedule_href(network=chosen))
                return
            if action == "slots":
                slots = parse_slots((fields.get("slots") or [""])[0])
                write_setting(db, "slots", ",".join(slots), account_id)
            elif action == "inbox":
                raw = (fields.get("reel_inbox") or [""])[0].strip()
                if raw:
                    _root, error = safe_reel_root(raw)
                    if error:
                        self.send_html(400, page_shell("Planning", error_page([error])))
                        return
                    if folder_taken(db, raw, account_id):
                        self.send_html(400, page_shell("Planning", error_page(["Another account already uses that folder."])))
                        return
                write_setting(db, "reel_inbox", raw, account_id)
            elif action == "music":
                raw = (fields.get("music_dir") or [""])[0].strip()
                if raw:
                    _root, error = safe_music_root(raw)
                    if error:
                        self.send_html(400, page_shell("Planning", error_page([error])))
                        return
                    if folder_taken(db, raw, account_id):
                        self.send_html(400, page_shell("Planning", error_page(["Another account already uses that folder."])))
                        return
                music_volume = parse_volume((fields.get("music_volume") or ["80"])[0], 80)
                video_volume = parse_volume((fields.get("video_volume") or ["40"])[0], 40)
                if music_volume == 0 and video_volume == 0:
                    self.send_html(400, page_shell("Planning", error_page(["Set a volume above 0 for the song or the original audio."])))
                    return
                write_setting(db, "music_dir", raw, account_id)
                write_setting(db, "music_volume", str(music_volume), account_id)
                write_setting(db, "video_volume", str(video_volume), account_id)
                write_setting(db, "music_mix", "1" if (fields.get("music_mix") or [""])[0] == "1" else "0", account_id)
                chosen_mode = (fields.get("music_mode") or [""])[0]
                if chosen_mode in {"order", "random", "match"}:
                    write_setting(db, "music_mode", chosen_mode, account_id)
            elif action == "draft_reel":
                limit = plans.limit_error(db, int(current_workspace_id() or 1), "posts_month")
                if limit:
                    self.send_html(400, page_shell("Planning", error_page([limit])))
                    return
                post_id, error = make_reel_draft(db, (fields.get("filename") or [""])[0], account_id=account_id)
                if error:
                    self.send_html(400, page_shell("Planning", error_page([error])))
                    return
                if (fields.get("next") or [""])[0] == "/studio":
                    self.redirect(f"/studio?draft={int(post_id)}")
                else:
                    self.redirect(schedule_href(post_id, network=chosen))
                return
            elif action == "prepare":
                save_qc_choices(db, fields, account_id)
                chosen_networks = save_prepare_networks(
                    db, fields, account_id, account_has_instagram(db, account_id), has_youtube,
                )
                if not chosen_networks:
                    write_setting(db, "planner_notice", network_choice_message(has_youtube), account_id)
                    self.redirect(schedule_href(network=chosen))
                    return
                raw_count = (fields.get("count") or ["7"])[0]
                count = 14 if raw_count == "14" else 7
                left = plans.remaining(db, int(creator["workspace_id"] or 1) if creator is not None else int(current_workspace_id() or 1), "posts_month")
                if left <= 0:
                    write_setting(db, "planner_notice", "The plan limit for new posts this month is reached.", account_id)
                    self.redirect(schedule_href(network=chosen))
                    return
                count = min(count, left)
                if not start_prepare(count):
                    write_setting(db, "planner_notice", "A prepare is already running.", account_id)
                if (fields.get("next") or [""])[0] == "/studio":
                    self.redirect("/studio")
                else:
                    self.redirect(schedule_href(network=chosen))
                return
            elif action == "recheck":
                save_qc_choices(db, fields, account_id)
                save_prepare_networks(db, fields, account_id, account_has_instagram(db, account_id), has_youtube)
                if not start_recheck():
                    write_setting(db, "planner_notice", "A prepare is already running.", account_id)
                if (fields.get("next") or [""])[0] == "/studio":
                    self.redirect("/studio")
                else:
                    self.redirect(schedule_href(network=chosen))
                return
            elif action == "networks":
                post_id = (fields.get("post_id") or [""])[0]
                networks = networks_from_fields(
                    fields, "instagram", "facebook", account_has_instagram(db, account_id), "youtube", has_youtube,
                )
                error = set_draft_networks(db, post_id, networks, account_id)
                if error:
                    write_setting(db, "planner_notice", error, account_id)
                kept = int(post_id) if str(post_id).isdigit() else None
                self.redirect(schedule_href(
                    kept,
                    month=(fields.get("view") or [""])[0] == "month",
                    network=chosen,
                ))
                return
            elif action == "caption_prompt":
                if (fields.get("clear") or [""])[0] == "1":
                    text = ""
                else:
                    text = (fields.get("caption_prompt") or [""])[0].strip()[:800]
                write_setting(db, "caption_prompt", text, account_id)
                if (fields.get("next") or [""])[0] == "/settings/brand":
                    self.redirect("/settings/brand?notice=Prompt+saved.")
                else:
                    self.redirect(schedule_href(network=chosen))
                return
            elif action == "cover":
                post_id = (fields.get("post_id") or [""])[0]
                if account_id is not None and str(post_id).isdigit() and not post_on_account(db, post_id, account_id):
                    error = "That post can no longer be changed."
                else:
                    error = choose_frame(db, post_id, (fields.get("frame") or [""])[0])
                if error:
                    write_setting(db, "planner_notice", error, account_id)
                self.redirect(schedule_href(int(post_id) if str(post_id).isdigit() else None, network=chosen))
                return
            elif action == "queue":
                ids = fields.get("post_id") or []
                queued, skipped = queue_drafts(db, ids, account_id=account_id)
                if not ids:
                    notice = "Choose a draft first."
                elif queued and not skipped:
                    noun = "draft" if len(queued) == 1 else "drafts"
                    notice = f"Queued {len(queued)} {noun}."
                elif not queued:
                    notice = skipped[0]["error"] if skipped else "Choose a draft first."
                else:
                    noun = "draft" if len(queued) == 1 else "drafts"
                    notice = f"Queued {len(queued)} {noun}. " + " ".join(item["error"] for item in skipped)
                write_setting(db, "planner_notice", notice, account_id)
                if queued:
                    WAKE.set()
                self.redirect(schedule_href(month=(fields.get("view") or [""])[0] == "month", network=chosen))
                return
            elif action == "delete":
                ids = fields.get("post_id") or []
                deleted, skipped = delete_drafts(db, ids, account_id=account_id)
                if not ids:
                    notice = "Choose a draft first."
                elif deleted and not skipped:
                    noun = "draft" if len(deleted) == 1 else "drafts"
                    notice = f"Deleted {len(deleted)} {noun}."
                elif not deleted:
                    notice = skipped[0]["error"] if skipped else "Choose a draft first."
                else:
                    noun = "draft" if len(deleted) == 1 else "drafts"
                    notice = f"Deleted {len(deleted)} {noun}. " + " ".join(item["error"] for item in skipped)
                write_setting(db, "planner_notice", notice, account_id)
                self.redirect(schedule_href(month=(fields.get("view") or [""])[0] == "month", network=chosen))
                return
            elif action == "move":
                post_id = (fields.get("post_id") or [""])[0]
                error = move_post(db, post_id, (fields.get("day") or [""])[0], account_id)
                if error:
                    write_setting(db, "planner_notice", error, account_id)
                kept = int(post_id) if str(post_id).isdigit() else None
                self.redirect(schedule_href(kept, month=(fields.get("view") or [""])[0] == "month", network=chosen))
                return
            elif action in {"trial_keep", "trial_share", "trial_clear", "ask_on", "ask_off"}:
                ids = fields.get("post_id") or []
                marked, skipped = mark_drafts(db, ids, action, account_id=account_id)
                if not ids:
                    notice = "Choose a draft first."
                elif marked and not skipped:
                    notice = mark_sentence(len(marked), action)
                elif not marked:
                    notice = skipped[0]["error"] if skipped else "Choose a draft first."
                else:
                    notice = mark_sentence(len(marked), action) + " " + " ".join(item["error"] for item in skipped)
                write_setting(db, "planner_notice", notice, account_id)
                self.redirect(schedule_href(month=(fields.get("view") or [""])[0] == "month", network=chosen))
                return
            else:
                self.send_html(400, page_shell("Planning", error_page(["That setting is not recognised."])))
                return
        self.redirect(schedule_href(network=chosen))

    def handle_hashtags(self, fields):
        action = (fields.get("action") or [""])[0]
        chosen = posted_network(fields)
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if creator is not None:
                remember_creator(db, creator, opened)
                account_id = int(creator["id"])
            else:
                account_id = selected_account_id(db)
            if account_id is None:
                if auth.enabled():
                    self.send_html(400, page_shell("Planning", error_page(["Connect a Page first."])))
                    return
                account_id = 1
            if planner_is_limited(chosen, account_has_youtube(db, account_id)):
                self.redirect(schedule_href(network=chosen))
                return
            if action == "delete":
                set_id = (fields.get("set_id") or [""])[0]
                if str(set_id).isdigit():
                    db.execute(
                        "DELETE FROM hashtag_set WHERE id = ? AND account_id = ?",
                        (int(set_id), account_id),
                    )
                    db.commit()
            elif action == "save":
                name = " ".join((fields.get("name") or [""])[0].split())[:40]
                body = (fields.get("body") or [""])[0].strip()[:500]
                if not name or not body:
                    self.send_html(400, page_shell("Planning", error_page(["A hashtag set needs a name and some text."])))
                    return
                owner = db.execute(
                    "SELECT workspace_id FROM connection WHERE id = ?", (int(account_id),)
                ).fetchone()
                workspace_id = int(owner["workspace_id"] or 1) if owner else 1
                db.execute(
                    "INSERT INTO hashtag_set (name, body, created_at, account_id, workspace_id) VALUES (?, ?, ?, ?, ?)",
                    (name, body, now_iso(), account_id, workspace_id),
                )
                db.commit()
            else:
                self.send_html(400, page_shell("Planning", error_page(["That hashtag action is not recognised."])))
                return
        self.redirect(schedule_href(network=chosen))

    def handle_start(self):
        state = secrets.token_urlsafe(24)
        params = urlencode(
            {
                "client_id": ENV["META_APP_ID"],
                "redirect_uri": ENV["META_REDIRECT_URI"],
                "state": state,
                "response_type": "code",
                "scope": SCOPES,
            }
        )
        location = f"https://www.facebook.com/{ENV['META_GRAPH_VERSION']}/dialog/oauth?{params}"
        cookie = f"meta_state={state}; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=600"
        self.redirect(location, [("Set-Cookie", cookie)])

    def handle_callback(self, query):
        if query.get("error"):
            message = (query.get("error_description") or query.get("error") or ["Meta declined the login"])[0]
            self.send_html(400, page_shell("Connect failed", error_page([message])))
            return
        state = (query.get("state") or [""])[0]
        saved = self.cookies().get("meta_state")
        if not state or state != saved:
            self.send_html(400, page_shell("Connect failed", error_page(["The login session did not match. Start again from Connections."])))
            return
        code = (query.get("code") or [""])[0]
        if not code:
            self.send_html(400, page_shell("Connect failed", error_page(["Meta did not return a login code."])))
            return
        try:
            short = graph(
                "oauth/access_token",
                {
                    "client_id": ENV["META_APP_ID"],
                    "client_secret": ENV["META_APP_SECRET"],
                    "redirect_uri": ENV["META_REDIRECT_URI"],
                    "code": code,
                },
            )
            long_lived = graph(
                "oauth/access_token",
                {
                    "grant_type": "fb_exchange_token",
                    "client_id": ENV["META_APP_ID"],
                    "client_secret": ENV["META_APP_SECRET"],
                    "fb_exchange_token": short["access_token"],
                },
            )
            user_token = long_lived["access_token"]
            user_expiry = expiry_iso(long_lived.get("expires_in")) or meta_token_expiry(user_token)
            fb_user_id, fb_user_name = fetch_facebook_user(user_token)
            pages = fetch_pages(user_token)
        except RuntimeError as error:
            self.send_html(502, page_shell("Connect failed", error_page([str(error)])))
            return
        if not pages:
            self.send_html(
                200,
                page_shell(
                    "No Pages",
                    '<p class="error">Meta returned no Facebook Pages for this login. The account needs a Page you manage.</p><p><a href="/connections">Back</a></p>',
                ),
            )
            return
        if len(pages) == 1:
            with db_session() as db:
                rows = list_accounts(db, active_only=False)
                group = login_group({"fb_user_id": fb_user_id})
                existing = None
                for row in rows:
                    if str(row["page_id"]) == str(pages[0]["id"]):
                        existing = row
                        break
                if existing is not None and login_group(existing) not in {group, "original"}:
                    self.send_html(
                        200,
                        page_shell(
                            "Page already connected",
                            '<p class="error">This Page belongs to another Facebook login on this computer. '
                            "Use that login, or turn it off before adding this one.</p>"
                            '<p><a href="/connections">Back</a></p>',
                        ),
                    )
                    return
                keep_active = existing is not None and login_group(existing) == group
                if existing is None:
                    limit = plans.limit_error(db, int(current_workspace_id() or 1), "accounts")
                    if limit:
                        self.send_html(400, page_shell("Connect failed", error_page([limit])))
                        return
                save_connection(
                    db, pages[0], user_token, user_expiry,
                    activate=not keep_active,
                    fb_user_id=fb_user_id, fb_user_name=fb_user_name,
                )
                if keep_active:
                    db.execute("DELETE FROM pending_login")
                    db.commit()
            self.redirect("/connections")
            return
        with db_session() as db:
            rows = list_accounts(db, active_only=False)
            group = login_group({"fb_user_id": fb_user_id})
            shown = pages_for_login(rows, pages, group)
            if not shown:
                self.send_html(
                    200,
                    page_shell(
                        "No Pages",
                        '<p class="error">The Pages from this login are already connected to another Facebook login.</p><p><a href="/connections">Back</a></p>',
                    ),
                )
                return
            if not login_needs_choice(rows, shown, group):
                saved_pages = {str(row["page_id"]) for row in rows}
                new_pages = [page for page in shown if str(page["id"]) not in saved_pages]
                if new_pages:
                    limit = plans.limit_error(
                        db, int(current_workspace_id() or 1), "accounts", adding=len(new_pages)
                    )
                    if limit:
                        self.send_html(400, page_shell("Connect failed", error_page([limit])))
                        return
                for page in shown:
                    save_connection(
                        db, page, user_token, user_expiry, activate=False,
                        fb_user_id=fb_user_id, fb_user_name=fb_user_name,
                    )
                db.execute("DELETE FROM pending_login")
                db.commit()
                self.redirect("/connections")
                return
            db.execute(
                """
                INSERT INTO pending_login (
                    id, user_token, user_token_expires_at, pages_json, created_at,
                    fb_user_id, fb_user_name, workspace_id
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    user_token = excluded.user_token,
                    user_token_expires_at = excluded.user_token_expires_at,
                    pages_json = excluded.pages_json,
                    created_at = excluded.created_at,
                    fb_user_id = excluded.fb_user_id,
                    fb_user_name = excluded.fb_user_name,
                    workspace_id = excluded.workspace_id
                """,
                (
                    crypto.encrypt(user_token), user_expiry,
                    crypto.encrypt(json.dumps(pages)), now_iso(),
                    fb_user_id, fb_user_name, int(current_workspace_id() or 1),
                ),
            )
            precheck = prechecked_page_ids(rows, shown, group)
            db.commit()
        options = []
        for page in shown:
            instagram = (page.get("instagram_business_account") or {}).get("username")
            name = page.get("name") or "Page"
            detail = f"Instagram @{instagram}" if instagram else "No linked Instagram"
            checked = " checked" if str(page["id"]) in precheck else ""
            options.append(
                '<label class="account-chip choose-chip">'
                f'<span class="avatar">{connection_initial(name)}</span>'
                '<div class="chip-main"><span class="hint">Page</span>'
                f'<strong>{html.escape(name)}</strong>'
                f'<span class="hint">{html.escape(detail)}</span>'
                '<span class="choose-state"></span></div>'
                f'<input type="checkbox" name="page_id" value="{html.escape(str(page["id"]))}"{checked}>'
                "</label>"
            )
        body = (
            "<p>Choose the Pages to connect. Leave a Page unticked to hide it. Its posts stay on this computer. "
            "Pages saved for another Facebook login are not in this list.</p>"
            '<p class="hint">On keeps the Page in the menu. Off hides it.</p>'
            '<form method="post" action="/auth/meta/choose"><div class="choose-list">'
            + "".join(options)
            + '</div><p><button type="submit">Save</button></p></form>'
        )
        self.send_html(200, page_shell("Choose a Page", body))

    def handle_choose(self, page_id):
        if isinstance(page_id, str):
            chosen_ids = [page_id] if page_id else []
        else:
            chosen_ids = [item for item in (page_id or []) if item]
        with db_session() as db:
            pending = decrypt_pending_login(
                db.execute("SELECT * FROM pending_login WHERE id = 1").fetchone()
            )
            if pending is None:
                self.send_html(400, page_shell("Choose a Page", error_page(["The Page list expired. Connect again."])))
                return
            if int(pending["workspace_id"] or 1) != int(current_workspace_id() or 1):
                self.send_html(400, page_shell("Choose a Page", error_page(["That Page list belongs to another workspace. Connect again."])))
                return
            pages = json.loads(pending["pages_json"])
            by_id = {page["id"]: page for page in pages}
            rows = list_accounts(db, active_only=False)
            group = login_group(pending)
            shown = pages_for_login(rows, pages, group)
            shown_ids = {str(page["id"]) for page in shown}
            if not chosen_ids:
                self.send_html(400, page_shell("Choose a Page", error_page(["Choose at least one Page."])))
                return
            if any(str(item) not in shown_ids for item in chosen_ids):
                self.send_html(400, page_shell("Choose a Page", error_page(["That Page was not in the list."])))
                return
            saved_pages = {str(row["page_id"]) for row in rows}
            new_pages = [item for item in chosen_ids if str(item) not in saved_pages]
            if new_pages:
                limit = plans.limit_error(
                    db, int(current_workspace_id() or 1), "accounts", adding=len(new_pages)
                )
                if limit:
                    self.send_html(400, page_shell("Choose a Page", error_page([limit])))
                    return
            for item in chosen_ids:
                save_connection(
                    db, by_id[item], pending["user_token"], pending["user_token_expires_at"],
                    fb_user_id=pending["fb_user_id"], fb_user_name=pending["fb_user_name"],
                )
            chosen = {str(item) for item in chosen_ids}
            moment = now_iso()
            for row in list_accounts(db, active_only=False):
                if login_group(row) not in {group, "original"}:
                    continue
                if str(row["page_id"]) in shown_ids and str(row["page_id"]) not in chosen:
                    db.execute(
                        "UPDATE connection SET active = 0, updated_at = ? WHERE id = ?",
                        (moment, row["id"]),
                    )
            db.commit()
        self.redirect("/connections")

    def handle_search(self, query=None):
        q = " ".join(((query or {}).get("q") or [""])[0].split())[:120]
        posts = []
        media = []
        pages = []
        with db_session() as db:
            workspace_id = int(current_workspace_id() or 1)
            if q:
                like = "%" + q + "%"
                posts = [
                    dict(row) for row in db.execute(
                        """
                        SELECT post.*, connection.page_name AS page_name
                        FROM post LEFT JOIN connection ON connection.id = post.account_id
                        WHERE post.workspace_id = ?
                          AND (LOWER(post.caption) LIKE LOWER(?) OR LOWER(post.hook) LIKE LOWER(?)
                               OR LOWER(post.tags) LIKE LOWER(?))
                        ORDER BY post.publish_at DESC, post.id DESC LIMIT 20
                        """,
                        (workspace_id, like, like, like),
                    )
                ]
                media = library_assets(db, workspace_id, query=q)[:12]
                for row in list_accounts(db, active_only=False):
                    if int(row["workspace_id"] or 1) != workspace_id:
                        continue
                    name = str(row["page_name"] or "")
                    handle = str(row["ig_username"] or "")
                    if q.casefold() in name.casefold() or q.casefold() in handle.casefold():
                        pages.append(dict(row))
        post_rows = "".join(
            f'<tr><td><a href="/schedule?post={int(item["id"])}">{html.escape(clip(item["hook"] or item["caption"] or "Post", 80))}</a></td>'
            f'<td>{html.escape(str(item["page_name"] or "Page"))}</td>'
            f'<td>{html.escape(format_ist(item["publish_at"]))}</td>'
            f'<td><span class="status {html.escape(item["status"])}">{html.escape(item["status"])}</span></td></tr>'
            for item in posts
        ) or '<tr><td colspan="4" class="hint">No posts matched.</td></tr>'
        media_cards = "".join(
            f'<a class="library-card" href="/library?q={quote(q)}">{item["thumb"] or html.escape(item["name"])}</a>'
            for item in media
        ) or '<p class="hint">No media matched.</p>'
        page_rows = "".join(
            f'<li><a href="/connections">{html.escape(str(item["page_name"] or "Page"))}</a>'
            f' <span class="hint">{html.escape(str(item["ig_username"] or ""))}</span></li>'
            for item in pages
        ) or '<li class="hint">No Pages matched.</li>'
        if q:
            results_html = (
                '<section class="panel"><h2>Posts</h2><table class="table">'
                '<thead><tr><th>Post</th><th>Page</th><th>Scheduled</th><th>Status</th></tr></thead>'
                f'<tbody>{post_rows}</tbody></table></section>'
                f'<section class="panel"><h2>Media</h2><div class="library">{media_cards}</div></section>'
                f'<section class="panel"><h2>Pages</h2><ul>{page_rows}</ul></section>'
            )
        else:
            results_html = '<section class="panel"><p class="hint">Type a word above to search this workspace.</p></section>'
        body = (
            '<div class="page-head"><div><h1>Search</h1>'
            f'<p class="sub">{html.escape(q) if q else "Search posts, media, and Pages in this workspace."}</p></div></div>'
            + results_html
        )
        self.send_html(200, page_shell("Search", body, q))

    def handle_connections(self):
        with db_session() as db:
            rows = [dict(row) for row in list_accounts(db, active_only=False)]
            selected = selected_account_id(db)
            notices = {}
            for row in rows:
                if account_platform(row) != "facebook":
                    notices[f"ext:{row['id']}"] = state_get(db, external_notice_key(row)) or ""
                    continue
                group = login_group(row)
                if group not in notices:
                    notices[group] = login_notice(db, row) or ""
        self.send_html(200, page_shell("Connections", render_connections(rows, selected, notices)))

    def handle_connection_action(self, fields):
        action = (fields.get("action") or [""])[0]
        raw = (fields.get("account_id") or [""])[0]
        if action not in {"on", "off"}:
            self.send_html(400, page_shell("Connections", error_page(["That connection action is not recognised."])))
            return
        if not str(raw).isdigit():
            self.send_html(400, page_shell("Connections", error_page(["That account is not on this computer."])))
            return
        with db_session() as db:
            row = db.execute(
                "SELECT id, workspace_id FROM connection WHERE id = ?", (int(raw),)
            ).fetchone()
            scope = current_workspace_id()
            if row is None or (
                scope is not None and int(row["workspace_id"] or 1) != int(scope)
            ):
                self.send_html(400, page_shell("Connections", error_page(["That account is not on this computer."])))
                return
            db.execute(
                "UPDATE connection SET active = ?, updated_at = ? WHERE id = ?",
                (1 if action == "on" else 0, now_iso(), row["id"]),
            )
            db.commit()
            actor = self.user["id"] if getattr(self, "user", None) is not None else None
            auth.audit(
                db, row["workspace_id"], actor,
                "connection_" + action, str(row["id"]), "", self.client_ip(),
            )
        self.redirect("/connections")

    def handle_account(self, fields):
        raw = (fields.get("account_id") or [""])[0]
        nxt = (fields.get("next") or ["/"])[0]
        if nxt not in {"/", "/schedule", "/queue", "/library", "/studio", "/approvals", "/connections", "/settings/activity"}:
            nxt = "/"
        with db_session() as db:
            if str(raw).isdigit():
                row = db.execute(
                    """
                    SELECT id, workspace_id FROM connection
                    WHERE id = ? AND COALESCE(active, 1) = 1
                    """,
                    (int(raw),),
                ).fetchone()
                scope = current_workspace_id()
                if row is not None and (
                    scope is None or int(row["workspace_id"] or 1) == int(scope)
                ):
                    state_set(db, "account_id", str(row["id"]))
                    if auth.enabled():
                        auth.set_session_account(db, self.session_token(), row["id"])
        self.redirect(nxt)


def main():
    if not CERT_PATH.exists() or not KEY_PATH.exists():
        raise SystemExit(f"Missing TLS certificate at {CERT_PATH}")
    setup_logging()
    if not database.is_postgres():
        DB_PATH.touch(mode=0o600, exist_ok=True)
        os.chmod(DB_PATH, 0o600)
    MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
    THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
    clear_stale_prepare()
    setup = connect_db()
    try:
        catch_up_overdue(setup)
    finally:
        setup.close()
    server = PosterServer(("0.0.0.0", 8000), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERT_PATH, KEY_PATH)
    server.socket = context.wrap_socket(server.socket, server_side=True)

    def stop(_signum, _frame):
        LOGGER.info("stopping")
        STOP.set()
        WAKE.set()
        threading.Thread(target=server.shutdown, name="personal-poster-stop", daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    thread = threading.Thread(target=worker, name="personal-poster-queue", daemon=True)
    thread.start()
    job_thread = threading.Thread(target=jobs_worker, name="personal-poster-jobs", daemon=True)
    job_thread.start()
    print("SocReel listening on https://localhost:8000", flush=True)
    try:
        server.serve_forever()
    finally:
        STOP.set()
        WAKE.set()
        # Give an in-flight publish a chance to record its result.
        thread.join(timeout=90)
        server.server_close()
        LOGGER.info("stopped")


if __name__ == "__main__":
    main()
