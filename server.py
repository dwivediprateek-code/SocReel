#!/usr/bin/env python3
"""Personal Poster: one-user Meta connect, compose, queue, and analytics."""

import base64
import email
import hashlib
import html
import json
import os
import random
import re
import secrets
import shutil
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
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
_VENDOR = ROOT / ".vendor"
if _VENDOR.is_dir():
    _vendor_path = str(_VENDOR)
    if _vendor_path not in sys.path:
        sys.path.insert(0, _vendor_path)
ENV_PATH = ROOT / ".env"
DB_PATH = ROOT / "data.sqlite"
CERT_PATH = ROOT / "certs" / "cert.pem"
KEY_PATH = ROOT / "certs" / "key.pem"
MEDIA_DIR = ROOT / "media"
THUMB_DIR = ROOT / "thumbs"
THUMB_LOCK = threading.Lock()
MAX_THUMB = 2 * 1024 * 1024
IST = ZoneInfo("Asia/Kolkata")
MAX_UPLOAD = 100 * 1024 * 1024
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
WEEKLY_LOCK = threading.Lock()
_REPLY_FIRST = threading.local()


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
    "timed out",
    "network is unreachable",
    "connection refused",
    "connection reset",
)
TOKEN_REFRESH_WINDOW = timedelta(days=10)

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
    ]
)

WAKE = threading.Event()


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


def validate_compose(caption, networks, media_kind, public_image_url, has_instagram, publish_at, hook=""):
    errors = []
    text = combined_text(hook, caption)
    networks = list(networks or [])
    if not networks:
        errors.append("Choose Facebook, Instagram, or both.")
    if "instagram" in networks and not has_instagram:
        errors.append("Instagram is not connected. Add the Page that has the professional account from Connections.")
    if len(text) > CAPTION_LIMIT:
        errors.append(f"Caption is longer than {CAPTION_LIMIT} characters.")
    if public_image_url and not reachable_https(public_image_url):
        errors.append("The image URL has to be a public https address. localhost is not visible to Meta.")
    if media_kind == "video" and public_image_url:
        errors.append("Use a video file or an image URL, not both.")
    if not text and not media_kind and not public_image_url:
        errors.append("Write a caption or attach a photo or video.")
    if "instagram" in networks and media_kind != "video":
        image_url = instagram_image_url(
            public_image_url,
            "photo.jpg" if media_kind == "image" else None,
            media_kind,
        )
        if media_kind != "image" and not public_image_url:
            errors.append("Instagram cannot take a text-only post. Add a public photo URL or a video.")
        elif not image_url and not public_image_url:
            errors.append(
                "Instagram feed photos need a public https image URL. A file on this computer is not visible to Instagram. Paste a public URL, or upload an mp4 to publish a Reel."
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


def graph(path, params):
    query = urlencode(params)
    url = f"https://graph.facebook.com/{ENV['META_GRAPH_VERSION']}/{path}?{query}"
    return open_request(Request(url, method="GET"))


def graph_post(path, token, fields):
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
    return open_request(request)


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
    found = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if name not in found:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _pragma_field(row, key, index):
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return row[index]


def relax_single_row(connection, table):
    """Drop a CHECK (id = 1) limit without losing rows or columns added later.

    Replaying the old CREATE statement would drop columns that were added with
    ALTER TABLE. The new table is built from the columns that exist now.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise ValueError("Unexpected table name.")
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if row is None:
        return
    sql = row[0] if not isinstance(row, sqlite3.Row) else row["sql"]
    if not sql or "CHECK" not in sql.upper():
        return
    columns = list(connection.execute(f"PRAGMA table_info({table})"))
    if not columns:
        return
    pieces = []
    names = []
    for column in columns:
        name = _pragma_field(column, "name", 1)
        typedef = _pragma_field(column, "type", 2) or "TEXT"
        primary = _pragma_field(column, "pk", 5)
        required = _pragma_field(column, "notnull", 3)
        default = _pragma_field(column, "dflt_value", 4)
        piece = f'"{name}" {typedef}'
        if primary:
            piece += " PRIMARY KEY"
        elif required:
            piece += " NOT NULL"
        if default is not None:
            piece += f" DEFAULT {default}"
        pieces.append(piece)
        names.append(f'"{name}"')
    temporary = f"{table}_single_old"
    quoted = ", ".join(names)
    connection.execute(f"ALTER TABLE {table} RENAME TO {temporary}")
    connection.execute(f"CREATE TABLE {table} ({', '.join(pieces)})")
    connection.execute(f"INSERT INTO {table} ({quoted}) SELECT {quoted} FROM {temporary}")
    connection.execute(f"DROP TABLE {temporary}")


def init_schema(connection):
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS connection (
            id INTEGER PRIMARY KEY,
            page_id TEXT NOT NULL,
            page_name TEXT NOT NULL,
            page_token TEXT NOT NULL,
            ig_user_id TEXT,
            ig_username TEXT,
            user_token TEXT NOT NULL,
            user_token_expires_at TEXT,
            updated_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            fb_user_id TEXT NOT NULL DEFAULT '',
            fb_user_name TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT 'facebook',
            refresh_token TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS pending_login (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            user_token TEXT NOT NULL,
            user_token_expires_at TEXT,
            pages_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            fb_user_id TEXT NOT NULL DEFAULT '',
            fb_user_name TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS post (
            id INTEGER PRIMARY KEY,
            caption TEXT NOT NULL DEFAULT '',
            media_path TEXT,
            media_kind TEXT,
            public_image_url TEXT,
            networks TEXT NOT NULL,
            publish_at TEXT NOT NULL,
            status TEXT NOT NULL,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS delivery (
            id INTEGER PRIMARY KEY,
            post_id INTEGER NOT NULL,
            network TEXT NOT NULL,
            status TEXT NOT NULL,
            remote_id TEXT,
            container_id TEXT,
            error TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(post_id, network)
        );
        CREATE TABLE IF NOT EXISTS metric_snapshot (
            id INTEGER PRIMARY KEY,
            payload_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS media_file (
            name TEXT PRIMARY KEY,
            account_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS metric_point (
            id INTEGER PRIMARY KEY,
            fetched_at TEXT NOT NULL,
            network TEXT NOT NULL,
            followers INTEGER,
            views INTEGER,
            interactions INTEGER,
            reach INTEGER
        );
        CREATE TABLE IF NOT EXISTS post_stat (
            id INTEGER PRIMARY KEY,
            account_id INTEGER NOT NULL,
            network TEXT NOT NULL,
            remote_id TEXT NOT NULL,
            posted_at TEXT NOT NULL DEFAULT '',
            caption TEXT NOT NULL DEFAULT '',
            link TEXT NOT NULL DEFAULT '',
            views INTEGER,
            reach INTEGER,
            likes INTEGER,
            comments INTEGER,
            saves INTEGER,
            shares INTEGER,
            avg_watch_ms INTEGER,
            watch_ms INTEGER,
            skip_rate REAL,
            follows INTEGER,
            media_kind TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL,
            UNIQUE(account_id, network, remote_id)
        );
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS hashtag_set (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS comment_reply (
            id INTEGER PRIMARY KEY,
            comment_id TEXT NOT NULL UNIQUE,
            network TEXT NOT NULL,
            remote_id TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS comment_like (
            id INTEGER PRIMARY KEY,
            comment_id TEXT NOT NULL UNIQUE,
            network TEXT NOT NULL,
            remote_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS comment_hold (
            comment_id TEXT PRIMARY KEY,
            account_id INTEGER NOT NULL,
            network TEXT NOT NULL,
            remote_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            body TEXT NOT NULL,
            author TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    ensure_column(connection, "post", "tags", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "audio_label", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "source_name", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "hook", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "prepare_note", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "frame_ms", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "cover_ms", "INTEGER")
    ensure_column(connection, "post", "frame_hash", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "trial", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "comment_ask", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "ask_comment", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "delivery", "likes", "INTEGER")
    ensure_column(connection, "delivery", "comments", "INTEGER")
    ensure_column(connection, "delivery", "views", "INTEGER")
    ensure_column(connection, "connection", "active", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "connection", "fb_user_id", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "connection", "fb_user_name", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "connection", "platform", "TEXT NOT NULL DEFAULT 'facebook'")
    ensure_column(connection, "connection", "refresh_token", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "pending_login", "fb_user_id", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "pending_login", "fb_user_name", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "account_id", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "hashtag_set", "account_id", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "metric_point", "account_id", "INTEGER NOT NULL DEFAULT 1")
    relax_single_row(connection, "connection")
    relax_single_row(connection, "metric_snapshot")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS connection_page_id ON connection(page_id)")
    connection.execute(
        """
        INSERT OR IGNORE INTO media_file (name, account_id)
        SELECT media_path, account_id FROM post
        WHERE media_path IS NOT NULL AND media_path != ''
        """
    )
    existing = connection.execute("SELECT MIN(id) AS id FROM connection").fetchone()
    if existing and existing["id"] is not None:
        marker = connection.execute("SELECT value FROM app_state WHERE key = 'legacy_account'").fetchone()
        if marker is None:
            connection.execute(
                "INSERT INTO app_state (key, value) VALUES ('legacy_account', ?)",
                (str(existing["id"]),),
            )
        chosen = connection.execute("SELECT value FROM app_state WHERE key = 'account_id'").fetchone()
        if chosen is None:
            connection.execute(
                "INSERT INTO app_state (key, value) VALUES ('account_id', ?)",
                (str(existing["id"]),),
            )
    connection.commit()


def connect_db():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=5000")
    init_schema(connection)
    return connection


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
    return db.execute("SELECT * FROM connection WHERE id = ?", (account_id,)).fetchone()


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
PLATFORM_LABELS = {"facebook": "Facebook", "youtube": "YouTube", "linkedin": "LinkedIn", "x": "X"}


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
        "SELECT id, fb_user_id, fb_user_name FROM connection WHERE page_id = ?",
        (str(page["id"]),),
    ).fetchone()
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
    page_token = page.get("access_token") or ""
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
                fb_user_id = ?, fb_user_name = ?{active_sql}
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
                fb_user_id, fb_user_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(page["id"]), page_name, page_token, ig_user_id, ig_username,
                user_token, user_expiry, moment, 1 if activate else 0, stored_id, stored_name,
            ),
        )
        account_id = cursor.lastrowid
    if state_get(db, "legacy_account") is None:
        state_set(db, "legacy_account", str(account_id))
    if state_get(db, "account_id") is None:
        state_set(db, "account_id", str(account_id))
    db.commit()
    return account_id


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
    "voice_note",
    "caption_prompt",
    "prepare_status",
    "planner_notice",
    "comment_thanks",
    "comment_likes",
    "comment_notice",
    "comment_like_notice",
    "comment_scan",
    "voice_notice",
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


def list_accounts(db, active_only=True):
    if active_only:
        return db.execute(
            "SELECT * FROM connection WHERE COALESCE(active, 1) = 1 ORDER BY id"
        ).fetchall()
    return db.execute("SELECT * FROM connection ORDER BY id").fetchall()


def legacy_account_id(db):
    raw = state_get(db, "legacy_account")
    if raw and str(raw).isdigit():
        return int(raw)
    return None


def selected_account_id(db):
    raw = state_get(db, "account_id")
    if raw and str(raw).isdigit():
        row = db.execute(
            "SELECT id FROM connection WHERE id = ? AND COALESCE(active, 1) = 1",
            (int(raw),),
        ).fetchone()
        if row:
            return row["id"]
    first = db.execute(
        "SELECT id FROM connection WHERE COALESCE(active, 1) = 1 ORDER BY id LIMIT 1"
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
    return (
        '<form class="account-switch" method="post" action="/account">'
        '<select name="account_id" aria-label="Account" onchange="this.form.submit()">'
        + "".join(options)
        + "</select>"
        + f'<input type="hidden" name="next" value="{html.escape(nxt)}">'
        + "</form>"
    )


def post_on_account(db, post_id, account_id):
    if account_id is None:
        return True
    if not str(post_id).isdigit():
        return False
    row = db.execute("SELECT account_id FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if row is None:
        return False
    return int(row["account_id"] or 1) == int(account_id)


def remember_media(db, name, account_id):
    if not name or account_id is None:
        return
    safe = Path(name).name
    if not re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", safe):
        return
    db.execute(
        """
        INSERT INTO media_file (name, account_id) VALUES (?, ?)
        ON CONFLICT(name) DO NOTHING
        """,
        (safe, int(account_id)),
    )
    db.commit()


def media_allowed(db, name, account_id):
    if not name or account_id is None:
        return True
    row = db.execute(
        "SELECT account_id FROM media_file WHERE name = ?",
        (Path(name).name,),
    ).fetchone()
    if row is None:
        return True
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
    moment = now_iso()
    cursor = db.execute(
        """
        INSERT INTO post (
            caption, media_path, media_kind, public_image_url, networks,
            publish_at, status, created_at, updated_at, tags, audio_label,
            source_name, hook, prepare_note, cover_ms, frame_ms, account_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        ),
    )
    post_id = cursor.lastrowid
    if status == "queued":
        for network in networks:
            db.execute(
                """
                INSERT INTO delivery (post_id, network, status, updated_at)
                VALUES (?, ?, 'queued', ?)
                """,
                (post_id, network, moment),
            )
    db.commit()
    return post_id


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
    if status == "queued":
        for network in networks:
            db.execute(
                """
                INSERT INTO delivery (post_id, network, status, updated_at)
                VALUES (?, ?, 'queued', ?)
                ON CONFLICT(post_id, network) DO UPDATE SET
                    status = 'queued', error = NULL, updated_at = excluded.updated_at
                WHERE delivery.status != 'published'
                """,
                (post_id, network, moment),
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


def claim_due(db, moment):
    rows = db.execute(
        """
        SELECT id FROM post
        WHERE status = 'queued' AND publish_at <= ?
        ORDER BY publish_at, id
        """,
        (moment,),
    ).fetchall()
    claimed = []
    for row in rows:
        cursor = db.execute(
            """
            UPDATE post SET status = 'publishing', updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (moment, row["id"]),
        )
        if cursor.rowcount == 1:
            claimed.append(row["id"])
    db.commit()
    return claimed


def mark_delivery(db, post_id, network, status, remote_id=None, container_id=None, error=None):
    db.execute(
        """
        UPDATE delivery SET
            status = ?,
            remote_id = COALESCE(?, remote_id),
            container_id = COALESCE(?, container_id),
            error = ?,
            updated_at = ?
        WHERE post_id = ? AND network = ?
        """,
        (status, remote_id, container_id, scrub(error) if error else None, now_iso(), post_id, network),
    )
    db.commit()


def sync_post_status(db, post_id):
    rows = db.execute("SELECT network, status, error FROM delivery WHERE post_id = ?", (post_id,)).fetchall()
    # A Story is recorded beside the Reel. It does not decide whether the post went out.
    rows = [row for row in rows if row["network"] in {"facebook", "instagram", "youtube"}]
    statuses = [row["status"] for row in rows]
    errors = [row["error"] for row in rows if row["error"]]
    if statuses and all(status == "published" for status in statuses):
        overall = "published"
    elif any(status == "failed" for status in statuses):
        overall = "failed"
    elif statuses and all(status == "cancelled" for status in statuses):
        overall = "cancelled"
    elif any(status == "publishing" for status in statuses):
        overall = "publishing"
    else:
        overall = "queued"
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


def retry_post(db, post_id):
    row = db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()
    if row is None or row["status"] != "failed":
        return False
    moment = now_iso()
    db.execute(
        """
        UPDATE delivery SET status = 'queued', error = NULL, updated_at = ?
        WHERE post_id = ? AND status = 'failed'
        """,
        (moment, post_id),
    )
    db.execute(
        """
        UPDATE post SET status = 'queued', error = NULL, publish_at = ?, updated_at = ?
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
    found = []
    files = [path for path in MEDIA_DIR.iterdir() if path.is_file()]
    files.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    for path in files:
        if re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", path.name):
            found.append(path.name)
    if db is None or account_id is None:
        return found[:8]
    owned = {
        row["name"]
        for row in db.execute("SELECT name FROM media_file WHERE account_id = ?", (int(account_id),))
    }
    for row in db.execute(
        """
        SELECT media_path FROM post
        WHERE account_id = ? AND media_path IS NOT NULL AND media_path != ''
        """,
        (int(account_id),),
    ):
        owned.add(row["media_path"])
    return [name for name in found if name in owned][:8]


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


def legacy_caption_prompt(voice):
    voice = " ".join((voice or "").split())
    if not voice:
        return ""
    return (DEFAULT_CAPTION_ASK + " Write in this voice: " + voice)[:800]


def stored_caption_prompt(db, account_id):
    saved = read_setting(db, "caption_prompt", account_id)
    if saved is not None:
        return saved
    return legacy_caption_prompt(read_setting(db, "voice_note", account_id) or "")


def caption_prompt_notice(db, account_id):
    if read_setting(db, "caption_prompt", account_id) is not None:
        return ""
    if not legacy_caption_prompt(read_setting(db, "voice_note", account_id) or ""):
        return ""
    return "This is the old voice note, written as the caption prompt. Save it to keep it, or clear it."


def caption_prompt(instruction, liked, spoken=""):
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
        text = asker(caption_prompt(instruction, liked, spoken), images)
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
            "SELECT id, status, publish_at, networks, account_id FROM post WHERE id = ?",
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
        for network in networks:
            db.execute(
                """
                INSERT INTO delivery (post_id, network, status, updated_at)
                VALUES (?, ?, 'queued', ?)
                ON CONFLICT(post_id, network) DO UPDATE SET
                    status = 'queued', error = NULL, updated_at = excluded.updated_at
                WHERE delivery.status != 'published'
                """,
                (post_id, network, stamp),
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
          AND (? IS NULL OR post.account_id = ?)
        ORDER BY post.publish_at DESC
        LIMIT 8
        """,
        (account.get("id"), account.get("id")),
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
          AND (? IS NULL OR post.account_id = ?)
        ORDER BY post.publish_at DESC
        """,
        (account_id, account_id),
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
    db.execute(
        """
        INSERT OR IGNORE INTO comment_hold
            (comment_id, account_id, network, remote_id, kind, body, author, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
        ),
    )
    db.commit()


def reply_tone_text(tone):
    return " ".join((tone or "").split())[:800]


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
    with db_session() as db:
        if read_setting(db, "comment_thanks", account_id) != "1":
            return 0, False
        targets = [dict(item) for item in comment_targets(db, account_id)]
        known = {item["comment_id"] for item in db.execute("SELECT comment_id FROM comment_reply")}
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
                    INSERT OR IGNORE INTO comment_reply (comment_id, network, remote_id, message, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (comment["id"], comment["network"], comment["remote_id"], message, now_iso()),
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
    with db_session() as db:
        if read_setting(db, "comment_likes", account_id) != "1":
            return 0
        targets = [dict(item) for item in comment_targets(db, account_id)]
        known = {item["comment_id"] for item in db.execute("SELECT comment_id FROM comment_like")}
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
                    INSERT OR IGNORE INTO comment_like (comment_id, network, remote_id, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (comment["id"], comment["network"], comment["remote_id"], now_iso()),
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
            (SELECT COUNT(*) FROM comment_reply)
        """
    ).fetchone()
    return hashlib.sha256("|".join(str(value) for value in row).encode()).hexdigest()[:16]


def page_shell(title, body):
    if title in {"Home", "Analytics", "Connect", "Connected"}:
        active = "analytics"
    elif title in {"Compose", "Create post"}:
        active = "compose"
    elif title in {"Schedule", "Planning"}:
        active = "planning"
    elif title == "Connections":
        active = "connections"
    else:
        active = ""

    def nav_class(name):
        return "on" if active == name else ""

    account_menu = account_switch_html(title)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · Personal Poster</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
  :root {{
    --ink: #2c1b2e;
    --muted: #7d7584;
    --line: #ece8ef;
    --lime: #e7ff56;
    --pink: #f7d7ea;
    --fb: #1877f2;
    --ig: #e1306c;
    --card: #fff;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background:
      radial-gradient(980px 220px at 50% -80px, rgba(231, 255, 86, 0.28), transparent 62%),
      #f5f3f7;
    color: var(--ink);
    font: 15px/1.5 "Plus Jakarta Sans", "Segoe UI", sans-serif;
  }}
  a:focus-visible, button:focus-visible, input:focus-visible, textarea:focus-visible {{
    outline: 2px solid var(--ink);
    outline-offset: 2px;
  }}
  a {{ color: inherit; }}
  .topbar {{
    height: 64px;
    display: flex;
    align-items: center;
    gap: 1.4rem;
    padding: 0 1.3rem;
    background: var(--ink);
    color: #fff;
  }}
  .brand {{
    color: #fff;
    text-decoration: none;
    font-weight: 800;
    letter-spacing: -0.04em;
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
  }}
  .brand i {{
    width: 14px;
    height: 14px;
    border-radius: 5px;
    background: var(--lime);
    box-shadow: 0 0 0 4px rgba(231, 255, 86, 0.18);
    display: inline-block;
  }}
  .topbar nav {{ display: flex; gap: 1.15rem; height: 100%; align-items: center; }}
  .topbar nav a {{
    color: rgba(255,255,255,0.72);
    text-decoration: none;
    font-weight: 600;
    height: 64px;
    display: inline-flex;
    align-items: center;
    border-bottom: 2px solid transparent;
  }}
  .topbar nav a.on {{ color: #fff; border-bottom-color: var(--lime); }}
  .topbar .create {{ margin-left: auto; background: var(--lime); color: var(--ink); box-shadow: none; }}
  .account-switch {{ margin-left: auto; display: flex; gap: 0.45rem; align-items: center; }}
  .account-switch select {{
    max-width: 16rem;
    background: #3a2740;
    color: #fff;
    border: 0;
    border-radius: 10px;
    padding: 0.35rem 0.5rem;
    font: inherit;
    font-size: 0.85rem;
  }}
  .account-switch button {{ background: var(--lime); color: var(--ink); padding: 0.4rem 0.7rem; }}
  .topbar .account-switch + .create {{ margin-left: 0.6rem; }}
  .topbar a.create.on {{ box-shadow: 0 0 0 2px #fff; }}
  .create {{
    background: #1a1020;
    color: #fff;
    text-decoration: none;
    border: 0;
    border-radius: 12px;
    padding: 0.62rem 0.95rem;
    font-weight: 700;
    box-shadow: inset 0 0 0 1px rgba(255,255,255,0.14);
  }}
  a.create.on {{ box-shadow: 0 0 0 2px var(--lime); }}
  .rainbow {{ height: 3px; background: linear-gradient(90deg, #7d5cff, var(--lime), #ff8ad4, #f76a0c); }}
  main {{ width: min(1180px, calc(100% - 2.4rem)); margin: 0 auto; padding: 1.5rem 0 3.2rem; }}
  h1 {{ margin: 0; font-size: 1.65rem; letter-spacing: -0.04em; }}
  h2 {{ margin: 0; font-size: 1.05rem; }}
  h3 {{ margin: 1rem 0 0.55rem; font-size: 0.92rem; }}
  .page-head {{ display: flex; justify-content: space-between; gap: 1rem; align-items: flex-end; margin-bottom: 1rem; }}
  .head-actions {{ display: flex; gap: 0.5rem; align-items: center; }}
  .muted {{ color: var(--muted); }}
  .error, .warn {{ border-radius: 12px; padding: 0.8rem 1rem; margin: 0 0 1rem; overflow-wrap: anywhere; }}
  .error {{ background: #fff1f0; border: 1px solid #ffccc7; }}
  .warn {{ background: #fff8df; border: 1px solid #ffe58f; }}
  .progress-line, .progress-step {{ margin: 0; }}
  .progress-step {{ margin-top: 0.35rem; }}
  .progress-bar {{
    height: 8px;
    margin-top: 0.7rem;
    background: #fff;
    border-radius: 999px;
    overflow: hidden;
  }}
  .progress-bar span {{
    display: block;
    height: 100%;
    background: var(--ink);
    border-radius: 999px;
  }}
  .progress-log {{
    margin: 0.55rem 0 0;
    padding-left: 1.1rem;
    color: var(--muted);
    font-size: 0.85rem;
  }}
  .progress-log li {{ margin: 0.1rem 0; }}
  button, .create {{
    background: var(--ink);
    color: #fff;
    border: 0;
    border-radius: 12px;
    padding: 0.68rem 1rem;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }}
  button.quiet, button.pill, a.pill {{
    background: #fff;
    color: var(--ink);
    border: 1px solid #e4e0e8;
    border-radius: 999px;
    padding: 0.45rem 0.85rem;
    font-weight: 600;
    text-decoration: none;
    box-shadow: none;
  }}
  button.danger {{
    background: #fff;
    color: #9f1239;
    border: 1px solid #f3c1cb;
    border-radius: 999px;
    box-shadow: none;
  }}
  button.danger:hover {{ background: #fff5f7; }}
  .panel {{
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 18px;
    padding: 1rem 1.05rem 1.15rem;
    box-shadow: 0 10px 28px rgba(44, 27, 46, 0.05);
    margin: 0 0 1rem;
  }}
  .panel-head {{ display: flex; align-items: center; gap: 0.6rem; margin-bottom: 0.8rem; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 0.7rem; }}
  .kpi {{
    background: #fbfafc;
    border: 1px solid var(--line);
    border-radius: 14px;
    padding: 0.75rem 0.85rem 0.85rem;
    min-height: 84px;
  }}
  .kpi span {{ display: block; color: var(--muted); font-size: 0.78rem; font-weight: 600; }}
  .kpi strong {{ display: block; margin-top: 0.25rem; font-size: 1.55rem; letter-spacing: -0.04em; }}
  .kpi em {{ display: block; margin-top: 0.2rem; font-style: normal; font-size: 0.75rem; font-weight: 700; color: var(--muted); }}
  .kpi em.up {{ color: #157a3a; }}
  .kpi em.down {{ color: #b42318; }}
  .weekly {{ font-weight: 700; margin: 0 0 0.35rem; }}
  .panel.facebook {{ box-shadow: inset 3px 0 0 var(--fb), 0 10px 28px rgba(44, 27, 46, 0.05); }}
  .panel.instagram {{ box-shadow: inset 3px 0 0 var(--ig), 0 10px 28px rgba(44, 27, 46, 0.05); }}
  .badge {{
    width: 22px; height: 22px; border-radius: 50%;
    display: inline-flex; align-items: center; justify-content: center;
    color: #fff; font-size: 11px; font-weight: 800;
  }}
  .badge.facebook {{ background: var(--fb); }}
  .badge.instagram {{ background: linear-gradient(135deg, #f9ce34, #ee2a7b 55%, #6228d7); }}
  .badge.youtube {{ background: #ff0033; }}
  .badge.linkedin {{ background: #0a66c2; }}
  .badge.x {{ background: #111; }}
  .network-strip {{
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin-top: 0.85rem;
  }}
  .network-strip a {{
    display: inline-flex;
    align-items: center;
    border: 1px solid #e4e0e8;
    background: #fff;
    color: var(--ink);
    border-radius: 999px;
    padding: 0.35rem 0.8rem;
    font-weight: 700;
    font-size: 0.92rem;
    text-decoration: none;
  }}
  .network-strip a.on {{ background: var(--ink); color: #fff; border-color: var(--ink); }}
  .net-picks {{
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem 0.75rem;
    align-items: center;
    margin-top: 0.45rem;
  }}
  .net-picks label {{ display: inline-flex; gap: 0.35rem; align-items: center; }}
  .panel.youtube {{ box-shadow: inset 3px 0 0 #ff0033, 0 10px 28px rgba(44, 27, 46, 0.05); }}
  .post-list {{ display: grid; gap: 0.55rem; }}
  .post-card, .plan-card {{
    display: flex;
    gap: 0.7rem;
    align-items: flex-start;
    color: var(--ink);
    background: #fff;
    border: 1px solid var(--line);
    border-left: 4px solid var(--ink);
    border-radius: 14px;
    padding: 0.75rem 0.85rem;
    text-decoration: none;
  }}
  .post-card > div, .plan-card > div {{ flex: 1; min-width: 0; }}
  .post-card {{ flex-wrap: wrap; }}
  .post-card > .post-main {{ display: flex; gap: 0.7rem; align-items: flex-start; flex: 1 1 100%; min-width: 0; }}
  .post-main > div {{ flex: 1; min-width: 0; }}
  .post-card > .stats {{
    flex: 1 0 100%;
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(92px, 148px));
    gap: 0.4rem;
    justify-content: start;
    margin-top: 0.15rem;
  }}
  .stat {{
    background: #fbfafc;
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 0.4rem 0.55rem 0.45rem;
    min-width: 0;
  }}
  .stat span {{
    display: block;
    color: var(--muted);
    font-size: 0.68rem;
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }}
  .post-card .stat strong {{
    display: block;
    margin: 0.12rem 0 0;
    font-size: 1.15rem;
    letter-spacing: -0.04em;
    line-height: 1.1;
  }}
  .stat.views {{ background: #f4fbe3; border-color: #d7ee96; }}
  .trend svg {{ width: 100%; height: auto; display: block; }}
  .trend-legend {{ display: flex; gap: 1rem; margin: 0 0 0.4rem; font-size: 0.8rem; font-weight: 700; color: var(--muted); }}
  .swatch {{ display: inline-block; width: 0.7rem; height: 0.7rem; border-radius: 2px; margin-right: 0.3rem; vertical-align: -1px; }}
  .week-lines {{ list-style: none; padding: 0; margin: 0; display: grid; gap: 0.15rem; }}
  .week-lines li {{ display: flex; justify-content: space-between; gap: 1rem; padding: 0.4rem 0; border-bottom: 1px solid var(--line); }}
  .week-lines li.on strong::after {{ content: " · open"; font-weight: 600; color: var(--muted); }}
  .post-card.facebook, .plan-card.facebook {{ border-left-color: var(--fb); }}
  .post-card.instagram, .plan-card.instagram {{ border-left-color: var(--ig); }}
  .plan-card.both {{ border-left-color: #7d5cff; }}
  .post-top, .plan-main {{ display: flex; gap: 0.45rem; align-items: center; flex-wrap: wrap; }}
  .post-card strong, .plan-card strong {{ display: block; margin-top: 0.3rem; }}
  .status, .mini {{
    border-radius: 999px;
    padding: 0.1rem 0.5rem;
    font-size: 0.75rem;
    font-weight: 700;
    background: #f3f1f5;
    color: #5e5666;
    text-transform: capitalize;
  }}
  .status.queued {{ background: #fff4cc; color: #8a6400; }}
  .status.publishing {{ background: #e7f0ff; color: #1857b5; }}
  .status.published {{ background: #e5f8ec; color: #157a3a; }}
  .status.failed {{ background: #ffe8e6; color: #b42318; }}
  .status.cancelled {{ background: #f0eef2; color: #6d6573; }}
  .status.draft {{ background: #f3e8ff; color: #6b21a8; }}
  .plan-card {{ display: flex; justify-content: space-between; gap: 1rem; align-items: center; margin-bottom: 0.65rem; }}
  .plan-actions {{ display: flex; gap: 0.4rem; align-items: center; }}
  form.inline {{ display: inline; }}
  .week-scroll {{ overflow-x: auto; margin-bottom: 1.2rem; }}
  .week {{
    display: grid;
    grid-template-columns: repeat(7, minmax(0, 1fr));
    gap: 0.45rem;
  }}
  .month {{ display: flex; flex-direction: column; gap: 0.45rem; }}
  .month .day {{ min-height: 108px; }}
  .view-head {{ display: flex; justify-content: space-between; align-items: flex-end; gap: 0.75rem; flex-wrap: wrap; margin: 0.4rem 0 0.55rem; }}
  .view-head h2 {{ margin: 0; font-size: 1.35rem; letter-spacing: -0.04em; }}
  .drafts {{ margin-top: 1.35rem; }}
  .drafts > h2, .planner h2.section-label {{ margin: 0 0 0.65rem; }}
  .view-head .hint {{ margin: 0.15rem 0 0; }}
  .view-head .draft-tools {{ margin: 0; }}
  .day-month {{ display: block; margin-top: 0.12rem; font-size: 0.68rem; letter-spacing: 0.04em; }}
  .day {{
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 14px;
    min-height: 148px;
    padding: 0.45rem;
  }}
  .day.today {{ background: #fff0f6; box-shadow: inset 0 0 0 2px #e56aa4; }}
  .day.past {{ background: #fbfafc; }}
  .day.past .day-name b {{ color: #8d8496; }}
  .day.today.good {{ box-shadow: inset 0 0 0 2px #e56aa4, inset 0 0 0 5px #d4f08a; }}
  .today-mark {{
    display: inline-block;
    margin-left: 0.3rem;
    padding: 0.05rem 0.38rem;
    border-radius: 999px;
    background: #e56aa4;
    color: #fff;
    font-size: 0.62rem;
    letter-spacing: 0.04em;
    vertical-align: 0.15rem;
  }}
  .day-name {{ color: var(--muted); font-size: 0.72rem; font-weight: 700; letter-spacing: 0.04em; margin-bottom: 0.45rem; }}
  .day-name b {{ color: var(--ink); font-size: 1.15rem; margin-left: 0.15rem; }}
  .day.today .day-name b {{ font-size: 1.35rem; }}
  .week-card {{
    display: block;
    color: var(--ink);
    background: #fff;
    border: 1px solid var(--line);
    border-left: 3px solid var(--ink);
    border-radius: 10px;
    padding: 0.35rem 0.4rem;
    margin-bottom: 0.35rem;
    text-decoration: none;
    font-size: 0.75rem;
  }}
  .week-card.facebook {{ border-left-color: var(--fb); }}
  .week-card.instagram {{ border-left-color: var(--ig); }}
  .week-card.both {{ border-left-color: #7d5cff; }}
  .week-card span {{ color: var(--muted); display: block; }}
  .week-card strong {{ display: block; overflow-wrap: anywhere; }}
  .week-card img {{ width: 100%; height: 84px; object-fit: cover; border-radius: 8px; display: block; margin-bottom: 0.3rem; }}
  .month .week-card img {{ height: 64px; }}
  .week-card strong {{ font-size: 0.75rem; line-height: 1.3; }}
  .week-card[draggable="true"] {{ cursor: grab; }}
  .week-card.dragging {{ opacity: 0.45; }}
  .week-card.draft {{ background: #fbf7ff; }}
  .week-card.queued {{ background: #fffdf5; }}
  .week-card.publishing {{ background: #f5f9ff; }}
  .week-card.published {{ background: #f4fbf7; }}
  .week-card.failed {{ background: #fff6f5; box-shadow: inset 0 0 0 1px #f3c1cb; }}
  .week-card a.week-link {{ display: block; color: inherit; text-decoration: none; }}
  .week-card .status, .week-card .mini {{ display: inline-block; margin: 0.12rem 0.15rem 0.12rem 0; }}
  .week-card form {{ margin: 0.2rem 0 0.05rem; }}
  .week-card button {{ padding: 0.22rem 0.55rem; font-size: 0.72rem; border-radius: 999px; }}
  .day.drop {{ outline: 2px solid #7d5cff; outline-offset: -2px; }}
  .post-card img, .plan-card img {{
    width: 72px; height: 72px; object-fit: cover; border-radius: 12px; flex: none;
  }}
  .post-block {{
    border: 1px solid var(--line);
    border-left: 4px solid var(--ink);
    border-radius: 14px;
    background: #fff;
    overflow: hidden;
  }}
  .post-block.facebook {{ border-left-color: var(--fb); }}
  .post-block.instagram {{ border-left-color: var(--ig); }}
  .post-block > .post-card {{ border: 0; border-radius: 0; }}
  .thread {{
    border-top: 1px solid var(--line);
    padding: 0 0.85rem 0.15rem;
    background: #fbfafc;
  }}
  .comment {{
    display: flex;
    gap: 0.65rem;
    align-items: flex-start;
    padding: 0.65rem 0;
    border-top: 1px solid var(--line);
  }}
  .thread .comment:first-child {{ border-top: 0; }}
  .comment > div {{ min-width: 0; flex: 1; }}
  .comment p {{ margin: 0.2rem 0 0; overflow-wrap: anywhere; }}
  .avatar {{
    width: 32px;
    height: 32px;
    border-radius: 50%;
    background: #efeaf3;
    color: var(--ink);
    font-size: 0.8rem;
    font-weight: 800;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
  }}
  .reply {{
    display: flex;
    gap: 0.45rem;
    align-items: baseline;
    flex-wrap: wrap;
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 0.4rem 0.65rem;
  }}
  .day.good {{ box-shadow: inset 0 0 0 2px #c6ef6a; }}
  .heat .day {{ min-height: 0; padding: 0.55rem 0.4rem; text-align: center; }}
  .day-name a {{ color: inherit; text-decoration: none; }}
  .idea-strip {{ display: flex; gap: 0.6rem; overflow-x: auto; margin: 0 0 1rem; padding-bottom: 0.2rem; }}
  .idea-card {{
    min-width: 160px;
    max-width: 200px;
    background: #fff;
    color: var(--ink);
    border: 1px solid var(--line);
    border-radius: 14px;
    padding: 0.55rem;
    text-decoration: none;
  }}
  .idea-card img {{
    width: 100%;
    height: 120px;
    object-fit: cover;
    border-radius: 10px;
    display: block;
    margin-bottom: 0.45rem;
  }}
  .library-card {{
    display: inline-flex;
    border: 1px solid var(--line);
    border-radius: 10px;
    overflow: hidden;
    background: #fff;
  }}
  .library-card img, .reel-row img {{
    width: 64px;
    height: 64px;
    object-fit: cover;
    display: block;
  }}
  .reel-file {{ display: flex; gap: 0.55rem; align-items: center; min-width: 0; }}
  .reel-file span {{ min-width: 0; overflow-wrap: anywhere; }}
  .planner {{ display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(0, 0.75fr); gap: 1rem; align-items: start; }}
  .plan-board {{
    display: grid;
    grid-template-columns: minmax(0, 1.55fr) minmax(260px, 0.72fr);
    gap: 1rem 1.15rem;
    align-items: start;
  }}
  .plan-calendar {{ grid-column: 1 / -1; min-width: 0; }}
  .plan-posts {{ grid-column: 1; min-width: 0; }}
  .plan-rail {{ grid-column: 2; min-width: 0; }}
  .plan-rail .drafts {{ margin-top: 0.35rem; }}
  .side-panel {{ position: static; }}
  .tool-fold {{
    border: 1px solid var(--line);
    border-radius: 16px;
    background: #fff;
    margin: 0 0 0.7rem;
    padding: 0.05rem 0.85rem 0.2rem;
  }}
  .tool-fold > summary {{
    cursor: pointer;
    font-weight: 800;
    padding: 0.65rem 0;
  }}
  .tool-fold .panel {{ border: 0; box-shadow: none; padding: 0 0 0.55rem; margin: 0; background: transparent; }}
  .tool-fold .panel > h2 {{ display: none; }}
  .thumb {{ width: 100%; max-height: 320px; object-fit: cover; border-radius: 16px; background: #f6f5f8; display: block; margin-bottom: 0.7rem; box-shadow: 0 12px 28px rgba(44, 27, 46, 0.08); }}
  .reel-frame {{
    width: min(100%, calc(68vh * 9 / 16));
    aspect-ratio: 9 / 16;
    margin: 0 auto 0.7rem;
    border-radius: 16px;
    overflow: hidden;
    background: #111;
    box-shadow: 0 12px 28px rgba(44, 27, 46, 0.08);
  }}
  .reel-frame video {{
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
    background: #000;
  }}
  .mix, .tool-row {{ display: flex; gap: 0.4rem; flex-wrap: wrap; align-items: center; }}
  .library {{ margin-top: 1.8rem; }}
  .library > h2 {{ color: var(--muted); font-size: 0.75rem; letter-spacing: 0.08em; text-transform: uppercase; margin: 0 0 0.2rem; }}
  .library > .hint {{ margin: 0 0 0.8rem; }}
  .tool-grid {{ display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 0.8rem; align-items: start; }}
  .tool-grid .panel {{ margin: 0; background: #fbfafc; box-shadow: none; }}
  .tool-grid .panel.accent {{ background: #fff; box-shadow: inset 3px 0 0 var(--lime); }}
  .tool-grid h2 {{ font-size: 0.98rem; }}
  .tool-grid textarea {{ min-height: 4.6rem; }}
  .tool-grid textarea.caption-prompt {{ min-height: 9rem; }}
  .planner > *, .tool-grid > * {{ min-width: 0; }}
  .reel-row {{ display: flex; justify-content: space-between; gap: 0.6rem; align-items: center; padding: 0.35rem 0; }}
  .composer {{ display: grid; grid-template-columns: 1.3fr 0.7fr; gap: 1rem; align-items: start; }}
  .field {{ display: block; margin: 0.85rem 0; font-weight: 600; }}
  .qc-list .field {{ margin: 0.35rem 0; }}
  .thanks-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.8rem;
  }}
  .thanks-row .field {{ margin: 0; }}
  .thanks-row button {{ flex: none; }}
  textarea, input[type="url"], input[type="text"], input[type="datetime-local"], input[type="file"], input[type="number"] {{
    width: 100%;
    min-width: 0;
    margin-top: 0.35rem;
    border: 1px solid #e4e0e8;
    border-radius: 12px;
    padding: 0.7rem 0.75rem;
    font: inherit;
    font-weight: 500;
    background: #fff;
    color: var(--ink);
  }}
  textarea {{ min-height: 9rem; resize: vertical; }}
  input[type="file"] {{ padding: 0.85rem; background: #fbfafc; border-style: dashed; }}
  .path-line {{ display: flex; gap: 0.5rem; align-items: end; }}
  .path-line .field {{ flex: 1; min-width: 0; }}
  .path-line > a.pill, .path-line > button.pill, .path-line > .file-browse {{ margin-bottom: 0.85rem; flex: none; }}
  .file-browse {{ position: relative; overflow: hidden; cursor: pointer; }}
  .file-browse input[type="file"] {{
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    margin: 0;
    padding: 0;
    border: 0;
    opacity: 0;
    cursor: pointer;
  }}
  .browser {{
    border: 1px solid #e4e0e8;
    border-radius: 12px;
    padding: 0.7rem 0.8rem;
    margin: 0.2rem 0 0.8rem;
    background: #fff;
  }}
  .browser a:not(.pill) {{ display: block; padding: 0.28rem 0; overflow-wrap: anywhere; }}
  .browser-path {{ margin: 0.2rem 0 0.4rem; font-weight: 600; overflow-wrap: anywhere; }}
  .net-row, .segment {{ display: flex; flex-wrap: wrap; gap: 0.5rem; }}
  .net-toggle, .segment label {{
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    border: 1px solid #e4e0e8;
    background: #fff;
    border-radius: 999px;
    padding: 0.45rem 0.8rem;
    font-weight: 700;
  }}
  .net-toggle input, .segment input {{ position: absolute; opacity: 0; pointer-events: none; }}
  .net-toggle.facebook:has(input:checked) {{ background: #eef5ff; border-color: var(--fb); }}
  .net-toggle.instagram:has(input:checked) {{ background: #fff0f6; border-color: var(--ig); }}
  .segment label:has(input:checked) {{ background: var(--ink); color: #fff; border-color: var(--ink); }}
  .net-toggle:has(input:disabled) {{ opacity: 0.45; }}
  .hint {{ color: var(--muted); font-size: 0.86rem; }}
  .connect-grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 1.3rem 1.5rem;
    align-items: start;
  }}
  .connect-card h2 {{
    display: flex;
    align-items: center;
    gap: 0.45rem;
    margin-bottom: 0.75rem;
  }}
  .connect-card .badge {{ width: 1.35rem; height: 1.35rem; font-size: 0.72rem; }}
  a.connect-btn, button.connect-btn {{
    display: flex;
    align-items: center;
    justify-content: center;
    width: 100%;
    min-height: 46px;
    margin-top: 0.35rem;
    border: 0;
    border-radius: 8px;
    color: #fff;
    font-weight: 700;
    text-decoration: none;
    box-shadow: none;
  }}
  a.connect-btn.facebook, button.connect-btn.facebook {{ background: var(--fb); }}
  button.connect-btn.instagram {{ background: linear-gradient(90deg, #f9ce34, #ee2a7b 55%, #6228d7); }}
  a.connect-btn.youtube, button.connect-btn.youtube {{ background: #ff0033; }}
  a.connect-btn.linkedin, button.connect-btn.linkedin {{ background: #0a66c2; }}
  a.connect-btn.x, button.connect-btn.x {{ background: #111; }}
  button.connect-btn:disabled {{ opacity: 1; cursor: default; }}
  .account-chip {{
    display: flex;
    align-items: center;
    gap: 0.65rem;
    border: 1px solid #e6e2ea;
    border-radius: 12px;
    padding: 0.55rem 0.6rem;
    margin: 0 0 0.55rem;
    background: #fff;
  }}
  .account-chip.is-off {{ opacity: 0.62; }}
  .choose-list {{ display: grid; gap: 0.55rem; margin: 0.8rem 0 1rem; }}
  label.choose-chip {{ position: relative; cursor: pointer; }}
  label.choose-chip input {{
    position: absolute;
    opacity: 0;
    width: 1px;
    height: 1px;
  }}
  label.choose-chip .choose-state::before {{
    content: "Off";
    display: inline-block;
    margin-top: 0.35rem;
    border-radius: 999px;
    padding: 0.18rem 0.7rem;
    border: 1px solid #e4e0e8;
    background: #fff;
    font-weight: 700;
    font-size: 0.82rem;
  }}
  label.choose-chip:has(input:checked) .choose-state::before {{
    content: "On";
    background: var(--ink);
    color: #fff;
    border-color: var(--ink);
  }}
  label.choose-chip:not(:has(input:checked)) {{ opacity: 0.62; }}
  .avatar {{
    width: 36px;
    height: 36px;
    border-radius: 50%;
    display: grid;
    place-items: center;
    flex: none;
    font-weight: 800;
    background: #e7f0ff;
    color: var(--fb);
  }}
  .avatar.ig {{ background: #ffe4f0; color: var(--ig); }}
  .chip-main {{ min-width: 0; flex: 1; }}
  .chip-main strong, .chip-main .hint {{ display: block; overflow-wrap: anywhere; }}
  .login-actions {{ display: flex; gap: 0.35rem; align-items: center; flex: none; }}
  .login-actions form {{ margin: 0; }}
  .phone {{
    position: sticky;
    top: 0.8rem;
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 28px;
    padding: 0.7rem;
    box-shadow: 0 18px 40px rgba(44, 27, 46, 0.1);
  }}
  .phone-media {{
    height: 220px;
    border-radius: 16px;
    background: linear-gradient(160deg, #f7d7ea, #e7ff56 70%, #fff);
    display: flex;
    align-items: flex-end;
    overflow: hidden;
    font-weight: 700;
  }}
  .phone-media span {{ padding: 0.8rem; }}
  .phone-media img, .phone-media video {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }}
  .phone-meta {{ display: flex; justify-content: space-between; align-items: center; margin: 0.7rem 0 0.3rem; }}
  .tabs {{ display: flex; gap: 1rem; border-bottom: 1px solid var(--line); margin-bottom: 0.9rem; }}
  .tabs span {{ padding-bottom: 0.45rem; color: var(--muted); font-weight: 700; }}
  .tabs .on {{ color: var(--ink); border-bottom: 2px solid var(--ink); }}
  .check-row {{ display: flex; gap: 0.45rem; align-items: flex-start; }}
  .check-row input {{ margin-top: 0.55rem; flex: none; }}
  .draft-tools {{ display: flex; gap: 0.45rem; flex-wrap: wrap; align-items: center; margin: 0 0 0.7rem; }}
  .draft-actions {{ display: flex; gap: 0.5rem; flex-wrap: wrap; align-items: center; }}
  .draft-card {{ display: flex; flex-direction: column; align-items: flex-start; min-width: 0; }}
  .card-delete {{ margin-top: 0.35rem; padding: 0.28rem 0.65rem; font-size: 0.78rem; }}
  a.pill.on {{ background: var(--ink); color: #fff; border-color: var(--ink); }}
  .frame-pick {{ display: flex; flex-wrap: wrap; gap: 0.4rem; margin: 0.4rem 0 0.8rem; }}
  .frame-pick form {{ margin: 0; }}
  .frame-pick button {{ padding: 0.15rem; background: #fff; border: 1px solid #e4e0e8; border-radius: 10px; }}
  .frame-pick img {{ width: 72px; height: 96px; object-fit: cover; border-radius: 8px; display: block; }}
  @media (max-width: 860px) {{
    .topbar {{ height: auto; flex-wrap: wrap; padding: 0.7rem 1rem; }}
    .topbar nav a {{ height: 42px; }}
    .kpis, .composer, .page-head {{ grid-template-columns: 1fr; display: grid; }}
    .page-head {{ display: flex; flex-direction: column; align-items: flex-start; }}
    .week {{ width: max-content; min-width: 100%; grid-template-columns: repeat(7, 148px); }}
    .month {{ width: max-content; min-width: 100%; }}
    .week.heat {{ width: 100%; min-width: 0; grid-template-columns: repeat(7, minmax(0, 1fr)); }}
    .plan-card {{ flex-direction: column; align-items: flex-start; }}
    .planner, .tool-grid, .plan-board {{ grid-template-columns: minmax(0, 1fr); }}
    .plan-calendar, .plan-posts, .plan-rail {{ grid-column: 1; }}
    .plan-calendar {{ grid-row: 1; }}
    .plan-rail {{ grid-row: 2; }}
    .plan-posts {{ grid-row: 3; }}
    .thanks-row {{ flex-direction: column; align-items: stretch; }}
    .connect-grid {{ grid-template-columns: 1fr; }}
    .account-chip {{ align-items: flex-start; }}
    .post-card > .stats {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
    .side-panel, .phone {{ position: static; }}
  }}
</style>
</head>
<body>
<header class="topbar">
  <a class="brand" href="/"><i></i>Personal Poster</a>
  <nav>
    <a class="{nav_class("analytics")}" href="/">Analytics</a>
    <a class="{nav_class("planning")}" href="/schedule">Planning</a>
    <a class="{nav_class("connections")}" href="/connections">Connections</a>
  </nav>
  {account_menu}
  <a class="create {nav_class("compose")}" href="/compose">+ Create post</a>
</header>
<div class="rainbow"></div>
<main>
{body}
</main>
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
    expiry = row["user_token_expires_at"]
    if not expiry:
        return ""
    remaining = parse_iso(expiry) - datetime.now(timezone.utc)
    if remaining < TOKEN_REFRESH_WINDOW:
        return f'<p class="warn">Meta login expires {html.escape(format_ist(expiry))}. Open the app once and it will try to renew it.</p>'
    return f'<p class="muted">Meta login valid until {html.escape(format_ist(expiry))}.</p>'


def kpi(label, value, delta=None):
    shown = "—" if value is None else f"{int(value):,}"
    change = ""
    if isinstance(delta, int) and isinstance(value, int):
        if delta > 0:
            change = f'<em class="up">+{delta:,} vs last week</em>'
        elif delta < 0:
            change = f'<em class="down">{delta:,} vs last week</em>'
        else:
            change = "<em>0 vs last week</em>"
    return f'<article class="kpi"><span>{html.escape(label)}</span><strong>{shown}</strong>{change}</article>'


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


def weekly_sentence(block, labels):
    delta = ((block or {}).get("deltas") or {}).get("interactions")
    parts = []
    if isinstance(delta, int):
        if delta > 0:
            parts.append("Instagram interactions are up.")
        elif delta < 0:
            parts.append("Instagram interactions are down.")
        else:
            parts.append("Instagram interactions are level with last week.")
    if labels:
        parts.append(f"{labels[0]} is still a strong hour.")
    return " ".join(parts)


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
        mark = {"facebook": "f", "instagram": "ig", "youtube": "yt"}.get(network, "ig")
        thumb = thumb_img(post.get("thumb") or "")
        body = (
            f'<div class="post-main">{thumb}<div><div class="post-top"><span class="badge {network}">{mark}</span>'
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
            card = f'<div class="post-block {network}">{card}<div class="thread">{thread}</div></div>'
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
    mark = "f" if network == "facebook" else "ig"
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
        <span class="badge {network}">{mark}</span>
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


def render_holds(holds):
    rows = []
    for item in holds or []:
        kind = item.get("kind")
        if kind not in {"question", "complaint"}:
            continue
        label = "Question" if kind == "question" else "Complaint"
        author = item.get("author") or "Someone"
        rows.append(
            f'<p><span class="status queued">{html.escape(label)}</span> '
            f'<strong>{html.escape(author)}</strong> {html.escape(item.get("body") or "")}</p>'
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


def holds_panel(holds):
    inner = render_holds(holds)
    if not inner:
        return ""
    return f'<section class="panel">{inner}</section>'


def render_result_strip(payload, network="all", channel=None):
    tiles = []
    titles = []
    if network in {"all", "instagram"}:
        titles.append("Instagram")
    if network in {"all", "facebook"}:
        titles.append("Facebook")
    for title in titles:
        block = (payload or {}).get(title.lower()) or {}
        if not block:
            continue
        deltas = block.get("deltas") or {}
        view_name = str(block.get("views_label") or "views")
        action_name = str(block.get("interactions_label") or "interactions")
        tiles.append(kpi(f"{title} followers", block.get("followers"), deltas.get("followers")))
        tiles.append(kpi(f"{title} {view_name.lower()}", block.get("views"), deltas.get("views")))
        tiles.append(kpi(f"{title} {action_name.lower()}", block.get("interactions"), deltas.get("interactions")))
        if block.get("reach") is not None:
            tiles.append(kpi(f"{title} reach", block.get("reach"), deltas.get("reach")))
    if network == "all" and channel is not None:
        youtube = (payload or {}).get("youtube") if isinstance(payload, dict) else None
        if isinstance(youtube, dict) and (youtube_has_numbers(youtube) or youtube.get("errors")):
            count = youtube.get("followers")
            if isinstance(count, bool) or not isinstance(count, int):
                count = None
            deltas = youtube.get("deltas") or {}
            tiles.append(kpi("YouTube subscribers", count, deltas.get("followers")))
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


def render_trend(points, network):
    if network == "all":
        present = []
        for name in ("instagram", "facebook"):
            series = [point for point in points or [] if point.get("network") == name]
            followers, _text = sparkline(series, "followers")
            if followers:
                present.append(name)
        if len(present) <= 1:
            return render_trend(points, present[0]) if present else ""
        lines = []
        legend = []
        colors = {"instagram": "#6228d7", "facebook": "#1877f2"}
        labels = {"instagram": "Instagram", "facebook": "Facebook"}
        for name in present:
            series = [point for point in points or [] if point.get("network") == name]
            followers, follower_text = sparkline(series, "followers")
            lines.append(
                f'<polyline fill="none" stroke="{colors[name]}" stroke-width="2.5" points="{followers}" />'
            )
            legend.append(
                f'<span><i class="swatch" style="background:{colors[name]}"></i>'
                f'{labels[name]} {html.escape(follower_text)}</span>'
            )
        return (
            '<section class="panel"><h2>Last 90 days</h2>'
            '<p class="hint">Followers at each save. One line for each network with a history.</p>'
            f'<div class="trend-legend">{"".join(legend)}</div>'
            '<div class="trend"><svg viewBox="0 0 640 100" role="img" aria-label="Followers over 90 days">'
            f'{"".join(lines)}</svg></div></section>'
        )
    series = [point for point in points or [] if point.get("network") == network]
    followers, follower_text = sparkline(series, "followers")
    views, view_text = ("", "") if network == "youtube" else sparkline(series, "views")
    if not followers and not views:
        return ""
    lines = []
    legend = []
    follower_label = "Subscribers" if network == "youtube" else "Followers"
    if followers:
        lines.append(f'<polyline fill="none" stroke="#6228d7" stroke-width="2.5" points="{followers}" />')
        legend.append(
            f'<span><i class="swatch" style="background:#6228d7"></i>'
            f"{follower_label} {html.escape(follower_text)}</span>"
        )
    if views:
        lines.append(f'<polyline fill="none" stroke="#6b8f1a" stroke-width="2.5" points="{views}" />')
        legend.append(f'<span><i class="swatch" style="background:#6b8f1a"></i>Views {html.escape(view_text)}</span>')
    hint = (
        "Subscribers at each save."
        if network == "youtube"
        else "Followers at each save. Views are the 30-day total saved at the same time."
    )
    chart_label = "Subscribers over 90 days" if network == "youtube" else "Followers and views over 90 days"
    return (
        '<section class="panel"><h2>Last 90 days</h2>'
        f'<p class="hint">{hint}</p>'
        f'<div class="trend-legend">{"".join(legend)}</div>'
        f'<div class="trend"><svg viewBox="0 0 640 100" role="img" aria-label="{chart_label}">'
        f'{"".join(lines)}</svg></div></section>'
    )


def render_week_lines(lines, open_id):
    if not lines:
        return ""
    rows = []
    for line in lines:
        mark = " on" if open_id is not None and int(line.get("id") or 0) == int(open_id) else ""
        rows.append(
            f'<li class="{mark.strip()}"><strong>{html.escape(line.get("label") or "Page")}</strong>'
            f'<span>{html.escape(line.get("text") or "No week yet")}</span></li>'
        )
    return (
        '<section class="panel"><h2>This week</h2>'
        '<p class="hint">Every connected Page. Followers are the change since about a week ago. Views are the change in the 30-day total.</p>'
        f'<ul class="week-lines">{"".join(rows)}</ul></section>'
    )


LOGIN_APPS = {
    "youtube": {
        "label": "YouTube",
        "connect": "Connect a YouTube channel",
        "add": "Add a YouTube channel",
        "keys": ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "redirect_key": "GOOGLE_REDIRECT_URI",
        "redirect_default": "https://localhost:8000/auth/youtube/callback",
        "state_cookie": "yt_state",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "scope": (
            "openid email profile "
            "https://www.googleapis.com/auth/youtube.readonly "
            "https://www.googleapis.com/auth/youtube.upload "
            "https://www.googleapis.com/auth/yt-analytics.readonly"
        ),
        "extra": {"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
    },
    "linkedin": {
        "label": "LinkedIn",
        "connect": "Connect a LinkedIn account",
        "add": "Add a LinkedIn account",
        "keys": ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET"),
        "redirect_key": "LINKEDIN_REDIRECT_URI",
        "redirect_default": "https://localhost:8000/auth/linkedin/callback",
        "state_cookie": "li_state",
        "auth_url": "https://www.linkedin.com/oauth/v2/authorization",
        "token_url": "https://www.linkedin.com/oauth/v2/accessToken",
        "scope": "openid profile email",
        "extra": {},
    },
    "x": {
        "label": "X",
        "connect": "Connect an X account",
        "add": "Add an X account",
        "keys": ("X_CLIENT_ID", "X_CLIENT_SECRET"),
        "redirect_key": "X_REDIRECT_URI",
        "redirect_default": "https://localhost:8000/auth/x/callback",
        "state_cookie": "x_state",
        "verifier_cookie": "x_verifier",
        "auth_url": "https://twitter.com/i/oauth2/authorize",
        "token_url": "https://api.twitter.com/2/oauth2/token",
        "scope": "tweet.read users.read offline.access",
        "extra": {},
        "basic": True,
    },
}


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
        return '<span class="pill on">Open</span>'
    return (
        '<form method="post" action="/account">'
        f'<input type="hidden" name="account_id" value="{int(account_id)}">'
        '<input type="hidden" name="next" value="/connections">'
        '<button class="pill" type="submit">Open</button></form>'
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
            f'<span class="hint">{html.escape(detail)}</span>{note}</div>'
            f'<div class="login-actions">{toggle}{connection_open(account_id, selected_id, active)}</div></article>'
        )
    button = spec["add"] if mine else spec["connect"]
    hint = "" if mine else '<p class="hint">Not connected yet.</p>'
    badge = {"youtube": "yt", "linkedin": "in", "x": "x"}[platform]
    return (
        '<section class="connect-card">'
        f'<h2><span class="badge {platform}">{badge}</span>{html.escape(spec["label"])}</h2>'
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
                f'<span class="hint">{html.escape(instagram)}</span></div>'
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
    return (
        '<div class="page-head"><div><h1>Connections</h1>'
        '<p class="hint">One account stays open. On keeps an account in the menu. '
        'Off leaves its posts and login on this computer.</p></div></div>'
        '<div class="connect-grid">'
        '<section class="connect-card"><h2><span class="badge facebook">f</span>Facebook</h2>'
        + "".join(facebook_blocks)
        + '<a class="connect-btn facebook" href="/auth/meta/start">Add a Facebook login</a></section>'
        '<section class="connect-card"><h2><span class="badge instagram">ig</span>Instagram</h2>'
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
            '<div class="panel-head"><span class="badge youtube">yt</span><h2>YouTube</h2></div>'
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
        '<div class="panel-head"><span class="badge youtube">yt</span><h2>YouTube</h2></div>'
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


def render_home(row, snapshot, notice, thanks=None, replies=None, history=None, holds=None, tone="", weeks=None, reel_hours=None, own_tags=None, network="", channel=None):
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
        <p class="muted">{html.escape(row["page_name"])} · {html.escape(instagram)} · saved {html.escape(format_ist(row["updated_at"]))}</p>
        {network_strip(shown, "home")}
      </div>
      <div class="head-actions">
        {refresh}
      </div>
    </div>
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
    body += login_note(row)
    if notice:
        body += f'<p class="warn">{html.escape(notice)}</p>'
    waiting = holds_panel(holds)
    if snapshot is None:
        if shown == "all" and channel is not None:
            body += render_result_strip({}, "all", channel)
        body += waiting
        body += '<section class="panel"><p>Analytics have not been loaded yet. Refresh to pull the last 30 days.</p></section>'
        body += render_thanks(thanks)
        body += render_reply_tone(tone)
        return page_shell("Analytics", body)
    payload = json.loads(snapshot["payload_json"])
    apply_follower_history(payload, history or [], snapshot["fetched_at"])
    body += f'<p class="muted">Updated {html.escape(format_ist(snapshot["fetched_at"]))}. Facebook view counts often lag by a day or two.</p>'
    body += render_result_strip(payload, shown, channel)
    body += waiting
    if shown == "all":
        body += render_week_lines(weeks, row.get("id") if isinstance(row, dict) else row["id"] if "id" in row.keys() else None)
        body += render_trend(history, "all")
    elif shown in {"instagram", "facebook"}:
        body += render_trend(history, shown)
    body += render_reply_tone(tone)
    body += render_thanks(thanks)
    instagram_block = payload.get("instagram") or {}
    if shown in {"all", "instagram"} and (reel_hours and reel_hours[0]):
        labels, weekdays = reel_hours
        hour_hint = "Taken from views on reels saved over the last 30 days. A highlighted day is one of those hours."
    elif shown in {"all", "instagram"}:
        labels, weekdays = best_time_summary(instagram_block.get("posts") or [])
        hour_hint = "Taken from likes and comments on the recent posts. A highlighted day is one of those better hours."
    else:
        labels, weekdays, hour_hint = [], set(), ""
    online = (instagram_block.get("online_hours") or []) if shown in {"all", "instagram"} else []
    if online:
        hour_hint += " Followers online is the clock hours Meta reports, without a weekday."
    if shown in {"all", "instagram"} and (labels or online):
        names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        cells = []
        for index, name in enumerate(names):
            mark = " good" if index in weekdays else ""
            cells.append(f'<div class="day{mark}"><div class="day-name">{name}</div></div>')
        chips = "".join(f'<span class="mini">{html.escape(label)}</span>' for label in labels)
        sentence = weekly_sentence(payload.get("instagram"), labels)
        weekly = f'<p class="weekly">{html.escape(sentence)}</p>' if sentence else ""
        body += (
            '<section class="panel"><h2>Better recent Instagram times</h2>'
            f"{weekly}"
            f'<p class="hint">{html.escape(hour_hint)}</p>'
            f'<div class="week heat" style="margin-bottom:0.8rem">{"".join(cells)}</div>'
            f'<div class="mix">{chips}</div>'
            + (
                '<p class="hint">Followers online</p><div class="mix">'
                + "".join(f'<span class="mini">Online {html.escape(hour)}</span>' for hour in online)
                + "</div>"
                if online else ""
            )
            + "</section>"
        )
    if shown in {"all", "instagram"}:
        body += render_network("Instagram", payload.get("instagram"), replies, own_tags)
    if shown in {"all", "facebook"}:
        body += render_network("Facebook", payload.get("facebook"), replies)
    shared = payload.get("errors") or []
    if shared:
        body += error_page(shared)
    return page_shell("Analytics", body)


def render_compose(row, messages=None, form=None, post_id=None, sets=None, library=None):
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
            <p class="muted">{brand}. Times use India time. Nothing is sent until you press Schedule post.</p>
          </div>
        </div>
        <div class="composer">
          <form class="panel" method="post" action="/compose" enctype="multipart/form-data">
            {hidden}
            {hidden_reuse}
            <div class="net-row">
              <label class="net-toggle facebook"><input type="checkbox" name="networks" value="facebook" {facebook_checked}><span class="badge facebook">f</span> Facebook</label>
              <label class="net-toggle instagram"><input type="checkbox" name="networks" value="instagram" {instagram_checked} {instagram_disabled}><span class="badge instagram">ig</span> Instagram</label>
            </div>
            <label class="field">Hook
              <input type="text" name="hook" maxlength="180" value="{html.escape(hook)}">
            </label>
            <label class="field">Caption
              <textarea name="caption" maxlength="{CAPTION_LIMIT}">{html.escape(caption)}</textarea>
            </label>
            <p class="hint" id="caption-count"></p>
            {hash_row}
            <label class="field">Tags
              <input type="text" name="tags" placeholder="trend, outfit" value="{html.escape(tags)}">
            </label>
            <div class="path-line">
              <label class="field">Photo or video
                <span class="hint" id="file-name">{html.escape((form.get("local_name") or "") or "No file chosen")}</span>
              </label>
              <button class="pill" type="submit" form="file-browse">Browse</button>
            </div>
            <input type="hidden" name="local_file" value="{html.escape(form.get("local_file") or "")}">
            {saved_note}
            {library_row}
            <label class="field">Public image URL
              <input type="url" name="public_image_url" placeholder="https://example.com/photo.jpg" value="{html.escape(public_image_url)}">
            </label>
            <p class="hint">Facebook can take text, a photo from this computer, or a Reel. Instagram feed photos need a public https URL, because Meta downloads the file. Reels upload from this computer. Use an mp4, ideally vertical, 3 to 90 seconds. Save draft keeps the post off the queue.</p>
            <div class="segment">
              <label><input type="radio" name="when" value="now" {now_checked}> Next queue check</label>
              <label><input type="radio" name="when" value="schedule" {later_checked}> Schedule</label>
            </div>
            <label class="field">When, India time
              <input type="datetime-local" name="publish_local" value="{html.escape(publish_local)}">
            </label>
            <div class="head-actions">
              <button class="create" type="submit" name="intent" value="schedule">Schedule post</button>
              <button class="pill" type="submit" name="intent" value="draft">Save draft</button>
            </div>
          </form>
          <aside class="phone" aria-label="Post preview">
            <div class="phone-media" id="preview-media">{media_label}</div>
            <div class="phone-meta"><span class="mini">Preview</span><span class="muted">Draft</span></div>
            <strong id="preview-caption">{preview}</strong>
            <p class="muted" id="preview-when">Next queue check · IST</p>
          </aside>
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
            count.textContent = shown.length + " / {CAPTION_LIMIT}";
            var scheduled = document.querySelector("[name=when][value=schedule]").checked;
            when.textContent = scheduled && local.value ? local.value.replace("T", " ") + " IST" : "Next queue check · IST";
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
          document.querySelectorAll("[name=when]").forEach(function (node) {{ node.addEventListener("change", paint); }});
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


def render_draft_strip(drafts, running, select_all=False, selected_id=None, month=False, network="", has_instagram=True, has_youtube=False):
    cards = []
    delete_forms = []
    network_forms = []
    for post in drafts:
        row = post["row"]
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
        cards.append(
            '<div class="check-row">'
            f'<input type="checkbox" name="post_id" value="{post_id}"{checked}>'
            f'<div class="draft-card"><a class="idea-card" href="{schedule_href(post_id, select_all, month, network=network)}">{plan_thumb(post)}'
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
            '<button class="danger" type="submit" name="action" value="delete">Delete checked drafts</button>'
            '<button class="pill" type="submit" name="action" value="trial_keep">Trial, keep it</button>'
            '<button class="pill" type="submit" name="action" value="trial_share">Trial, share if it does well</button>'
            '<button class="pill" type="submit" name="action" value="trial_clear">Not a trial</button>'
            '<button class="pill" type="submit" name="action" value="ask_on">Ask for a comment</button>'
            '<button class="pill" type="submit" name="action" value="ask_off">Don\'t ask</button>'
            "</div>"
        )
    return f"""
    {tools}
    <form method="post" action="/planner/settings">
      {'<input type="hidden" name="view" value="month">' if month else ''}
      {hidden_network(network)}
      <div class="idea-strip">{inner}</div>
      <p class="hint">Checked drafts are queued, deleted, or marked. A trial is shown to people who do not follow you. Keep it until you share it in the app, or let Instagram share it if it does well. A trial has to be a new video. Facebook still publishes a normal Reel. An Instagram Reel also goes out as a Story when the video is 3 to 60 seconds and 100 MB or smaller. A trial Reel does not. Ask for a comment turns the Instagram caption into a prompt. Prepare writes one short question onto that caption. A past time still has to be moved forward before it can be queued.</p>
      {button}
    </form>
    {"".join(delete_forms)}
    {"".join(network_forms)}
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
    for name, mark in (("instagram", "ig"), ("facebook", "f"), ("youtube", "yt")):
        if name in names:
            bits.append(f'<span class="badge {name}">{mark}</span>')
    return "".join(bits)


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
                song_html = f'<span>{html.escape(song)}</span>' if song else ""
                safe_status = status if status in {"draft", "queued", "publishing", "published", "failed"} else "queued"
                state = f'<span class="status {safe_status}">{html.escape(safe_status)}</span>'
                label = (
                    f'{thumb}<span>{html.escape(moment.strftime("%H:%M"))}</span>{song_html}'
                    f'{state}{network_badges(post["row"])}<strong>{html.escape(title)}</strong>{audience_marks(post["row"])}'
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


def result_bits(post):
    bits = []
    for item in post["siblings"]:
        network = item["network"]
        if network == "instagram_story":
            network = "Instagram story"
        label = " ".join(part for part in (network, item["delivery_status"]) if part)
        if item["delivery_error"]:
            label += f": {item['delivery_error']}"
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


def render_side_panel(posts, selected_id, month=False, network="", has_instagram=True, has_youtube=False):
    chosen = next((post for post in posts if str(post["row"]["id"]) == str(selected_id)), None)
    if chosen is None:
        return '<aside class="panel side-panel"><h2>Post</h2><p class="hint">Select a post on the calendar. Click a day name to start a post on that day.</p></aside>'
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
      {music_line}
      {note_line}
      <p class="hint">{tags}</p>
      {picks}
      <div class="plan-actions">{post_actions(row, month, network)}</div>
      {network_form}
    </aside>
    """


def tool_fold(title, inner, opened=False):
    flag = " open" if opened else ""
    return f'<details class="tool-fold"{flag}><summary>{html.escape(title)}</summary>{inner}</details>'


def planner_is_limited(network, has_youtube=False):
    """Threads stays closed. YouTube opens only when a matching channel is on."""
    return network == "threads" or (network == "youtube" and not has_youtube)


def render_schedule(rows, selected_id=None, slots=None, hashtags=None, reel_inbox="", reel_files=None, reel_error=None, good_labels=None, good_weekdays=None, music_dir="", music_volume=80, video_volume=40, music_count=0, music_next="", music_error=None, caption_prompt="", prepare_status=None, queue_notice="", select_all=False, month=False, music_mode="order", caption_notice="", music_mix=False, pick="", listing=None, saved_reel="", saved_music="", browse_notice="", checks=None, network="", prepare_networks=None, has_instagram=True, has_youtube=False):
    shown = network if network in NETWORK_CHOICES else "all"
    link_network = network if network in NETWORK_CHOICES else ""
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
    mix_bits = "".join(f'<span class="mini">{html.escape(tag)} {count}</span>' for tag, count in sorted(mix.items()))
    empty_mix = "Tag a post to see the mix for this month." if month else "Tag a post to see the mix for this week."
    mix_row = f'<div class="mix">{mix_bits}</div>' if mix_bits else f'<p class="hint">{empty_mix}</p>'
    good_line = ""
    if good_labels and not limited:
        good_line = '<p class="hint">Recent Instagram posts did better around ' + html.escape(", ".join(good_labels)) + ".</p>"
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
            f'<form method="post" action="/planner/settings"><input type="hidden" name="action" value="draft_reel">{net}<input type="hidden" name="filename" value="{html.escape(name)}"><button class="pill" type="submit">Make draft</button></form></div>'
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
        {good_line}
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
        tool_fold("Prepare drafts", prepare_html, stage in {"fill", "prepare", "recheck"}),
        tool_fold("Caption prompt", prompt_html, bool(caption_notice)),
        tool_fold("Posting slots", slots_html, False),
        tool_fold("Hashtag sets", hash_html, False),
        tool_fold("Reel folder", reel_html, pick == "reel" or bool(reel_error)),
        tool_fold("Music", music_html, pick == "music" or bool(music_error)),
    ))
    calendar = (
        '<div class="calendar-block">'
        + render_week(posts, good_weekdays, select_all, 4 if month else 1, link_network)
        + "</div><!-- /calendar -->"
    )
    body = f"""
    <div class="page-head">
      <div>
        <h1>Planning</h1>
        <p class="muted">Click a day name to schedule then. Click a post to open it. Drag a draft or a queued post onto another day. Its clock time stays. India time. The queue checks about every 30 seconds.</p>
        {network_strip(shown, "plan", selected_id, month)}
      </div>
    </div>
    {banner}
    {render_schedule_limit(shown) if limited else ""}
    <div class="plan-board">
      <div class="plan-calendar">
        <div class="view-head">
          <div>
            <h2>{"This month" if month else "This week"}</h2>
            {f'<p class="hint">{html.escape(planner_monday().strftime("%d %b"))} – {html.escape((planner_monday() + timedelta(days=27)).strftime("%d %b"))}</p>' if month else ''}
          </div>
          <div class="draft-tools">
            <a class="{"pill" if month else "pill on"}" href="{schedule_href(selected_id, select_all, False, network=link_network)}">Week</a>
            <a class="{"pill on" if month else "pill"}" href="{schedule_href(selected_id, select_all, True, network=link_network)}">Month</a>
          </div>
        </div>
        {mix_row}
        {good_line}
        {calendar}
      </div>
      <section class="plan-posts">
        <h2 class="section-label">All posts</h2>
        {list_html}
      </section>
      <div class="plan-rail">
        {render_side_panel(posts, selected_id, month, link_network, has_instagram, has_youtube)}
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


def parse_request_body(content_type, raw):
    if "multipart/form-data" not in (content_type or ""):
        parsed = parse_qs(raw.decode(), keep_blank_values=True)
        return parsed, None
    message = email.message_from_bytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + raw,
        policy=policy.default,
    )
    if not message.is_multipart():
        raise ValueError("Could not read that form.")
    fields = {}
    upload = None
    for part in message.iter_parts():
        if "form-data" not in (part.get("Content-Disposition") or ""):
            continue
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename and payload:
            upload = {"filename": Path(filename).name, "data": payload, "type": part.get_content_type()}
        elif name:
            fields.setdefault(name, []).append(payload.decode(errors="replace"))
    return fields, upload


def save_upload(upload):
    MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
    extension = Path(upload["filename"]).suffix.lower()
    kind = media_kind_for(upload["filename"])
    if kind is None:
        raise ValueError("Use a jpg, png, or webp image, or an mp4 or mov video.")
    if len(upload["data"]) > MAX_UPLOAD:
        raise ValueError("That file is larger than 100 MB.")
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


def graph_optional(path, params):
    try:
        return graph(path, params), None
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
    moment = now_iso()
    for network in ("facebook", "instagram"):
        block = payload.get(network) or {}
        for post in (block.get("month") or block.get("posts") or []):
            remote_id = str(post.get("id") or "")
            if not remote_id:
                continue
            values = (
                int(account_id),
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
                    account_id, network, remote_id, posted_at, caption, link,
                    views, reach, likes, comments, saves, shares,
                    avg_watch_ms, watch_ms, skip_rate, follows, media_kind, fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    db.execute(
        """
        INSERT INTO metric_snapshot (id, payload_json, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            payload_json = excluded.payload_json,
            fetched_at = excluded.fetched_at
        """,
        (int(account_id), json.dumps(payload), now_iso()),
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
    for network in ("facebook", "instagram", "youtube"):
        block = payload.get(network) or {}
        if not block:
            continue
        values = [block.get(key) for key in ("followers", "views", "interactions", "reach")]
        if not any(isinstance(value, int) for value in values):
            continue
        db.execute(
            """
            INSERT INTO metric_point (fetched_at, network, followers, views, interactions, reach, account_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (moment, network, *[value if isinstance(value, int) else None for value in values], int(account_id)),
        )


def signed_change(latest, prior, label):
    if not isinstance(latest, int) or isinstance(latest, bool):
        return ""
    if not isinstance(prior, int) or isinstance(prior, bool):
        return ""
    return f"{latest - prior:+,} {label}"


def account_week_lines(db):
    lines = []
    for account in list_accounts(db):
        if account_platform(account) != "facebook":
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
        "SELECT id, refresh_token FROM connection WHERE page_id = ?",
        (page_id,),
    ).fetchone()
    kept_refresh = str(refresh_token or "").strip()
    if not kept_refresh and existing is not None:
        kept_refresh = existing["refresh_token"] or ""
    if existing:
        account_id = existing["id"]
        db.execute(
            """
            UPDATE connection SET
                page_name = ?, page_token = ?, ig_user_id = NULL, ig_username = ?,
                user_token = ?, user_token_expires_at = ?, updated_at = ?,
                fb_user_id = ?, fb_user_name = ?, platform = ?, refresh_token = ?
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
                fb_user_id, fb_user_name, platform, refresh_token
            ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                page_id, stored_name, access_token, stored_handle,
                access_token, expiry, moment, person, person_label, platform, kept_refresh,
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
    raw = state_get(db, PENDING_YOUTUBE)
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
    state_set(db, PENDING_YOUTUBE, json.dumps({
        "access_token": token,
        "expiry": expiry,
        "refresh_token": refresh,
        "person_id": person_id,
        "person_name": person_name,
        "channels": shown,
    }))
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


def maybe_refresh_external(db, row):
    """Renew a YouTube, LinkedIn, or X login from its own refresh token. Meta is not called."""
    platform = account_platform(row)
    if platform == "facebook":
        return None
    expiry = parse_iso(row_value(row, "user_token_expires_at"))
    if expiry is None or expiry - datetime.now(timezone.utc) > EXTERNAL_REFRESH_WINDOW:
        return None
    group = external_rows_for(db, row)
    hour = datetime.now(IST).strftime("%Y-%m-%dT%H")
    checked = "token_checked_on:" + str(row_value(row, "page_id", "") or "")
    stored = state_get(db, external_notice_key(row)) or ""
    if state_get(db, checked) == hour and not transient_message(stored):
        return stored or None
    label = platform_label(platform)
    refresh = str(row_value(row, "refresh_token", "") or "")
    when = format_ist(row_value(row, "user_token_expires_at"))
    if not refresh:
        notice = f"This {label} login cannot be renewed from here."
        if when:
            notice = f"{notice} It expires {when}."
        state_set(db, checked, hour)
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
        state_set(db, checked, hour)
        set_external_notice(db, group, "")
        return None
    except RuntimeError as error:
        notice = f"Could not renew the {label} login: {finish_sentence(error)}"
        if when:
            notice = f"{notice} It expires {when}."
        set_external_notice(db, group, notice)
        if not transient_message(notice):
            state_set(db, checked, hour)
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


def maybe_refresh_token(db, row):
    if account_platform(row) != "facebook":
        return None
    expiry = parse_iso(row_value(row, "user_token_expires_at"))
    if expiry is None or expiry - datetime.now(timezone.utc) > TOKEN_REFRESH_WINDOW:
        return None
    adopt_legacy_token_check(db)
    group = login_group(row)
    today = datetime.now(IST).date().isoformat()
    if state_get(db, token_checked_key(group)) == today:
        return login_notice(db, row) or None
    state_set(db, token_checked_key(group), today)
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
        fresh_expiry = expiry_iso(renewed.get("expires_in"))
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
        set_login_notice(db, group, "")
        return None
    except RuntimeError as error:
        notice = f"Could not renew the Meta login: {error}"
        when = format_ist(row_value(row, "user_token_expires_at"))
        if when:
            notice = f"{notice} It expires {when}."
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


def publish_facebook(post, token, page_id):
    caption = outgoing_caption(post)
    if post["media_kind"] == "video":
        started = graph_post(f"{page_id}/video_reels", token, {"upload_phase": "start"})
        video_id = started["video_id"]
        upload_url = started.get("upload_url") or f"https://rupload.facebook.com/video-upload/{ENV['META_GRAPH_VERSION']}/{video_id}"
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
    db.execute(
        """
        INSERT INTO delivery (post_id, network, status, remote_id, error, updated_at)
        VALUES (?, 'instagram_story', ?, ?, ?, ?)
        ON CONFLICT(post_id, network) DO UPDATE SET
            status = excluded.status,
            remote_id = COALESCE(excluded.remote_id, delivery.remote_id),
            error = excluded.error,
            updated_at = excluded.updated_at
        """,
        (int(post_id), status, remote_id, scrub(error) if error else None, now_iso()),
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
        reason = story_skip_reason(post)
        if reason:
            save_story_delivery(db, raw, "skipped", error=reason)
            return
        if not ig_id:
            save_story_delivery(db, raw, "failed", error="Instagram is not connected.")
            return
        remote = publish_story_container(token, ig_id, MEDIA_DIR / post_field(post, "media_path", ""))
        save_story_delivery(db, raw, "published", remote_id=remote)
    except Exception as error:
        message = scrub(error)
        print("instagram:", message, file=sys.stderr)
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
            UPDATE post SET status = 'queued', updated_at = ?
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
            mark_delivery(db, post_id, delivery["network"], "failed", error=message)
        sync_post_status(db, post_id)
        return
    deliveries = [dict(item) for item in db.execute("SELECT * FROM delivery WHERE post_id = ?", (post_id,))]
    db.commit()
    for delivery in deliveries:
        if delivery["status"] == "published":
            continue
        container_id = delivery["container_id"]

        def remember(new_container_id, saved=container_id):
            nonlocal container_id
            container_id = new_container_id or saved
            mark_delivery(db, post_id, "instagram", "publishing", container_id=container_id)

        try:
            if delivery["network"] == "facebook":
                remote_id = publish_facebook(post, account["page_token"], account["page_id"])
                mark_delivery(db, post_id, "facebook", "published", remote_id=remote_id)
            elif delivery["network"] == "instagram_story":
                publish_instagram_story(post, account["page_token"], account["ig_user_id"], db)
            elif delivery["network"] == "instagram":
                remote_id, container_id = publish_instagram(
                    post,
                    account["page_token"],
                    account["ig_user_id"],
                    container_id,
                    on_container=remember,
                    db=db,
                )
                mark_delivery(db, post_id, "instagram", "published", remote_id=remote_id, container_id=container_id)
            elif delivery["network"] == "youtube":
                saved_id = str(delivery.get("remote_id") or "").strip()
                if saved_id:
                    mark_delivery(db, post_id, "youtube", "published", remote_id=saved_id)
                else:
                    remote_id = upload_youtube_video(db, account, post)
                    mark_delivery(db, post_id, "youtube", "published", remote_id=remote_id)
            else:
                mark_delivery(db, post_id, delivery["network"], "failed", error="Unknown network")
        except Exception as error:
            mark_delivery(db, post_id, delivery["network"], "failed", container_id=container_id, error=scrub(error))
    sync_post_status(db, post_id)


def reclaim_stuck(db):
    # The queue publishes one post at a time. A row still marked publishing was left by a crash.
    cursor = db.execute(
        "UPDATE post SET status = 'queued', updated_at = ? WHERE status = 'publishing'",
        (now_iso(),),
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
    copied = []
    thanks_on = False
    with db_session() as db:
        run_due(db)
        saved = [dict(row) for row in list_accounts(db, active_only=False)]
        if not saved:
            return
        refresh_due_logins(db)
        for row in list_accounts(db, active_only=True):
            account = dict(row)
            if account_platform(account) != "facebook":
                continue
            if analytics_stale(db, account["id"]):
                copied.append(account)
            if read_setting(db, "comment_thanks", account["id"]) == "1" or read_setting(db, "comment_likes", account["id"]) == "1":
                thanks_on = True
        db.commit()
    if thanks_on:
        start_comment_thanks()
    for account in copied:
        try:
            payload = fetch_analytics(account)
        except Exception as error:
            print("analytics:", scrub(error), file=sys.stderr)
            continue
        with db_session() as db:
            attach_youtube_numbers(db, account, payload)
            store_analytics(db, payload, account["id"])
            try:
                refresh_delivery_counts(db, account)
            except Exception as error:
                print("results:", scrub(error), file=sys.stderr)


def worker():
    while True:
        try:
            maintenance_cycle()
        except Exception as error:
            print("queue:", scrub(error), file=sys.stderr)
        WAKE.wait(QUEUE_PAUSE_SECONDS)
        WAKE.clear()


def list_posts(db, account_id=None):
    if account_id is None:
        return db.execute(
            """
            SELECT post.*, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error,
                   delivery.likes, delivery.comments, delivery.remote_id
            FROM post
            LEFT JOIN delivery ON delivery.post_id = post.id
            ORDER BY post.publish_at DESC, post.id DESC, delivery.network
            """
        ).fetchall()
    return db.execute(
        """
        SELECT post.*, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error,
               delivery.likes, delivery.comments, delivery.remote_id
        FROM post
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


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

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
        self.wfile.write(encoded)

    def send_json(self, status, payload):
        encoded = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def send_file(self, path, content_type):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location, headers=None):
        self.send_response(302)
        self.send_header("Location", location)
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

    def do_GET(self):
        parsed = urlparse(self.path)
        bind_request_accounts()
        try:
            if parsed.path == "/":
                self.handle_home(parse_qs(parsed.query))
            elif parsed.path == "/compose":
                self.handle_compose_form(parse_qs(parsed.query))
            elif parsed.path == "/schedule":
                self.handle_schedule(parse_qs(parsed.query))
            elif parsed.path == "/connections":
                self.handle_connections()
            elif parsed.path == "/updates":
                self.handle_updates()
            elif parsed.path == "/planner/progress":
                self.handle_planner_progress()
            elif parsed.path.startswith("/media/"):
                self.handle_media(parsed.path[len("/media/"):])
            elif parsed.path.startswith("/thumbs/"):
                self.handle_thumbs(parsed.path[len("/thumbs/"):])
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

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            raw = self.read_body()
            fields, upload = parse_request_body(self.headers.get("Content-Type"), raw)
        except ValueError as error:
            self.send_html(400, page_shell("Error", error_page([str(error)])))
            return
        except Exception as error:
            if client_disconnected(error):
                return
            raise
        bind_request_accounts()
        try:
            if parsed.path == "/auth/meta/choose":
                self.handle_choose(fields.get("page_id") or [])
            elif parsed.path == "/auth/youtube/choose":
                complete_youtube_choice(self, fields.get("channel_id") or [])
            elif parsed.path == "/connections":
                self.handle_connection_action(fields)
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
            elif parsed.path == "/planner/settings":
                self.handle_planner_settings(fields)
            elif parsed.path == "/planner/browse":
                self.handle_planner_browse(fields)
            elif parsed.path == "/compose/browse":
                self.handle_compose_browse(fields)
            elif parsed.path == "/hashtags":
                self.handle_hashtags(fields)
            else:
                self.send_html(404, page_shell("Not found", "<p>That page does not exist.</p>"))
        except Exception as error:
            self.send_error_page(error)
        finally:
            clear_account_bar()

    def send_error_page(self, error):
        if client_disconnected(error):
            return
        try:
            self.send_html(500, page_shell("Error", error_page([scrub(error)])))
        except Exception as second:
            if not client_disconnected(second):
                raise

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

    def handle_home(self, query=None):
        query = query or {}
        view_network = query_network(query)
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
                for item in db.execute("SELECT comment_id, message, created_at FROM comment_reply")
            }
            holds = [
                dict(item)
                for item in db.execute(
                    """
                    SELECT kind, body, author FROM comment_hold
                    WHERE account_id = ? AND kind IN ('question', 'complaint')
                    ORDER BY created_at DESC
                    LIMIT 8
                    """,
                    (row["id"],),
                )
            ]
            tone = read_setting(db, "reply_tone", row["id"]) or ""
            history = [
                dict(item)
                for item in db.execute(
                    """
                    SELECT fetched_at, network, followers, views FROM metric_point
                    WHERE account_id = ?
                    """,
                    (row["id"],),
                )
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
            weeks = account_week_lines(db)
            reel_hours = stored_reel_hours(db, row["id"])
            own_tags = own_hashtag_ranks(db, row["id"])
        self.send_html(
            200,
            render_home(
                row, snapshot, notice, thanks, replies, history, holds, tone, weeks, reel_hours, own_tags,
                network=view_network, channel=channel,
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
                    query.get("day") or query.get("slot") or query.get("media") or query.get("file")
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
        self.send_html(200, render_compose(row, messages or None, form, post["id"], sets, library))

    def handle_updates(self):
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
        with db_session() as db:
            creator, opened = resolve_creator(db)
            if opened is not None and creator is None:
                self.send_html(200, render_external_screen(opened, "Planning"))
                return
            if creator is not None and remember_creator(db, creator, opened):
                self.redirect(adopted_location("schedule", query))
                return
            account_id = int(creator["id"]) if creator is not None else selected_account_id(db)
            rows = list_posts(db, account_id)
            slots = parse_slots(read_setting(db, "slots", account_id) or "")
            if account_id is None:
                hashtags = [dict(item) for item in db.execute("SELECT id, name, body FROM hashtag_set ORDER BY name, id").fetchall()]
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

    def handle_media(self, name):
        safe = Path(name).name
        if safe != name or not re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", safe):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        path = MEDIA_DIR / safe
        if not path.is_file():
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
        self.send_file(path, types.get(path.suffix.lower(), "application/octet-stream"))

    def handle_thumbs(self, name):
        safe = Path(name).name
        if safe != name or not re.fullmatch(r"[0-9a-f]{20}\.(jpg|png|webp)", safe):
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        path = THUMB_DIR / safe
        if not path.is_file():
            self.send_html(404, page_shell("Not found", "<p>That file does not exist.</p>"))
            return
        types = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
        self.send_file(path, types[path.suffix.lower()])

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
            media_path = existing["media_path"] if existing else None
            media_kind = existing["media_kind"] if existing else None
            reuse = (fields.get("reuse_media") or [""])[0]
            if not media_path and re.fullmatch(r"[0-9a-f]{16}\.[A-Za-z0-9]+", reuse) and (MEDIA_DIR / reuse).is_file():
                media_path = reuse
                media_kind = media_kind_for(reuse)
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
            }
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
                if when == "schedule" and (fields.get("publish_local") or [""])[0]:
                    publish_at = parse_ist_local((fields.get("publish_local") or [""])[0])
                elif saving_draft:
                    publish_at = now_iso()
                elif when == "schedule":
                    raise ValueError("Pick a date and time.")
                else:
                    publish_at = now_iso()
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
                    )
                if messages:
                    raise ValueError("\n".join(messages))
                if upload is not None:
                    media_path, media_kind = save_upload(upload)
                    remember_media(db, media_path, row["id"])
                    if existing and existing["media_path"] and existing["media_path"] != media_path:
                        delete_media(existing["media_path"], db, existing["id"])
                elif media_path:
                    remember_media(db, media_path, row["id"])
                status = "draft" if saving_draft else "queued"
            except ValueError as error:
                messages = [line for line in str(error).split("\n") if line]
                self.send_html(400, render_compose(row, messages, form_state, existing["id"] if existing else None, sets, library))
                return
            if existing:
                update_saved_post(db, existing["id"], caption, media_path, media_kind, public_image_url, networks, publish_at, tags, status, hook=hook)
                saved_id = existing["id"]
            else:
                saved_id = insert_post(
                    db, caption, media_path, media_kind, public_image_url, networks, publish_at,
                    status=status, tags=tags, hook=hook, account_id=row["id"],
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
            if account_id is not None and not post_on_account(db, saved, account_id):
                ok = False
            elif action == "cancel":
                ok = cancel_post(db, saved)
            elif action == "retry":
                ok = retry_post(db, saved)
            elif action == "duplicate":
                saved = duplicate_post(db, saved)
                ok = saved is not None
            else:
                ok = False
        if not ok:
            self.send_html(400, page_shell("Schedule", error_page(["That post can no longer be changed."])))
            return
        if action == "retry":
            WAKE.set()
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
                post_id, error = make_reel_draft(db, (fields.get("filename") or [""])[0], account_id=account_id)
                if error:
                    self.send_html(400, page_shell("Planning", error_page([error])))
                    return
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
                if not start_prepare(count):
                    write_setting(db, "planner_notice", "A prepare is already running.", account_id)
                self.redirect(schedule_href(network=chosen))
                return
            elif action == "recheck":
                save_qc_choices(db, fields, account_id)
                save_prepare_networks(db, fields, account_id, account_has_instagram(db, account_id), has_youtube)
                if not start_recheck():
                    write_setting(db, "planner_notice", "A prepare is already running.", account_id)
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
                write_setting(db, "voice_note", "", account_id)
                write_setting(db, "voice_notice", "", account_id)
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
                account_id = selected_account_id(db) or 1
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
                db.execute(
                    "INSERT INTO hashtag_set (name, body, created_at, account_id) VALUES (?, ?, ?, ?)",
                    (name, body, now_iso(), account_id),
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
            user_expiry = expiry_iso(long_lived.get("expires_in"))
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
                keep_active = existing is not None and login_group(existing) == group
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
                    id, user_token, user_token_expires_at, pages_json, created_at, fb_user_id, fb_user_name
                ) VALUES (1, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    user_token = excluded.user_token,
                    user_token_expires_at = excluded.user_token_expires_at,
                    pages_json = excluded.pages_json,
                    created_at = excluded.created_at,
                    fb_user_id = excluded.fb_user_id,
                    fb_user_name = excluded.fb_user_name
                """,
                (user_token, user_expiry, json.dumps(pages), now_iso(), fb_user_id, fb_user_name),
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
            pending = db.execute("SELECT * FROM pending_login WHERE id = 1").fetchone()
            if pending is None:
                self.send_html(400, page_shell("Choose a Page", error_page(["The Page list expired. Connect again."])))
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
            row = db.execute("SELECT id FROM connection WHERE id = ?", (int(raw),)).fetchone()
            if row is None:
                self.send_html(400, page_shell("Connections", error_page(["That account is not on this computer."])))
                return
            db.execute(
                "UPDATE connection SET active = ?, updated_at = ? WHERE id = ?",
                (1 if action == "on" else 0, now_iso(), row["id"]),
            )
            db.commit()
        self.redirect("/connections")

    def handle_account(self, fields):
        raw = (fields.get("account_id") or [""])[0]
        nxt = (fields.get("next") or ["/"])[0]
        if nxt not in {"/", "/schedule", "/connections"}:
            nxt = "/"
        with db_session() as db:
            if str(raw).isdigit():
                row = db.execute(
                    "SELECT id FROM connection WHERE id = ? AND COALESCE(active, 1) = 1",
                    (int(raw),),
                ).fetchone()
                if row is not None:
                    state_set(db, "account_id", str(row["id"]))
        self.redirect(nxt)


def main():
    if not CERT_PATH.exists() or not KEY_PATH.exists():
        raise SystemExit(f"Missing TLS certificate at {CERT_PATH}")
    DB_PATH.touch(mode=0o600, exist_ok=True)
    os.chmod(DB_PATH, 0o600)
    MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
    THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
    clear_stale_prepare()
    thread = threading.Thread(target=worker, name="personal-poster-queue", daemon=True)
    thread.start()
    server = ThreadingHTTPServer(("0.0.0.0", 8000), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERT_PATH, KEY_PATH)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    print("Personal Poster listening on https://localhost:8000", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
