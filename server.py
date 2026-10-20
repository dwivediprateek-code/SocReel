#!/usr/bin/env python3
"""Personal Poster: one-user Meta connect, compose, queue, and analytics."""

import email
import html
import json
import os
import re
import secrets
import sqlite3
import ssl
import sys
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
ENV_PATH = ROOT / ".env"
DB_PATH = ROOT / "data.sqlite"
CERT_PATH = ROOT / "certs" / "cert.pem"
KEY_PATH = ROOT / "certs" / "key.pem"
MEDIA_DIR = ROOT / "media"
IST = ZoneInfo("Asia/Kolkata")
MAX_UPLOAD = 100 * 1024 * 1024
CAPTION_LIMIT = 2200
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}
QUEUE_PAUSE_SECONDS = 30
ANALYTICS_MAX_AGE = timedelta(hours=12)
TOKEN_REFRESH_WINDOW = timedelta(days=10)

SCOPES = ",".join(
    [
        "business_management",
        "pages_show_list",
        "pages_read_engagement",
        "pages_manage_posts",
        "instagram_basic",
        "instagram_content_publish",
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
    cleaned = re.sub(r"\bEAA[A-Za-z0-9]+", "[redacted]", cleaned)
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


def validate_compose(caption, networks, media_kind, public_image_url, has_instagram, publish_at):
    errors = []
    caption = caption or ""
    networks = list(networks or [])
    if not networks:
        errors.append("Choose Facebook, Instagram, or both.")
    if "instagram" in networks and not has_instagram:
        errors.append("Instagram is not connected. Reconnect and pick the Page that has the professional account.")
    if len(caption) > CAPTION_LIMIT:
        errors.append(f"Caption is longer than {CAPTION_LIMIT} characters.")
    if public_image_url and not reachable_https(public_image_url):
        errors.append("The image URL has to be a public https address. localhost is not visible to Meta.")
    if media_kind == "video" and public_image_url:
        errors.append("Use a video file or an image URL, not both.")
    if not caption.strip() and not media_kind and not public_image_url:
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
    if publish_at is not None and parse_iso(publish_at) < datetime.now(timezone.utc) - timedelta(minutes=1):
        errors.append("That time is already in the past.")
    return errors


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


def init_schema(connection):
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS connection (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            page_id TEXT NOT NULL,
            page_name TEXT NOT NULL,
            page_token TEXT NOT NULL,
            ig_user_id TEXT,
            ig_username TEXT,
            user_token TEXT NOT NULL,
            user_token_expires_at TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_login (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            user_token TEXT NOT NULL,
            user_token_expires_at TEXT,
            pages_json TEXT NOT NULL,
            created_at TEXT NOT NULL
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
            id INTEGER PRIMARY KEY CHECK (id = 1),
            payload_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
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


def load_connection(db):
    return db.execute("SELECT * FROM connection WHERE id = 1").fetchone()


def save_connection(db, page, user_token, user_expiry):
    instagram = page.get("instagram_business_account") or {}
    db.execute("DELETE FROM pending_login")
    db.execute(
        """
        INSERT INTO connection (
            id, page_id, page_name, page_token, ig_user_id, ig_username,
            user_token, user_token_expires_at, updated_at
        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            page_id = excluded.page_id,
            page_name = excluded.page_name,
            page_token = excluded.page_token,
            ig_user_id = excluded.ig_user_id,
            ig_username = excluded.ig_username,
            user_token = excluded.user_token,
            user_token_expires_at = excluded.user_token_expires_at,
            updated_at = excluded.updated_at
        """,
        (
            page["id"],
            page["name"],
            page["access_token"],
            instagram.get("id"),
            instagram.get("username"),
            user_token,
            user_expiry,
            now_iso(),
        ),
    )
    db.commit()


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


def insert_post(db, caption, media_path, media_kind, public_image_url, networks, publish_at):
    moment = now_iso()
    cursor = db.execute(
        """
        INSERT INTO post (
            caption, media_path, media_kind, public_image_url, networks,
            publish_at, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
        """,
        (
            caption,
            media_path,
            media_kind,
            public_image_url or None,
            ",".join(networks),
            publish_at,
            moment,
            moment,
        ),
    )
    post_id = cursor.lastrowid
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


def update_queued_post(db, post_id, caption, media_path, media_kind, public_image_url, networks, publish_at):
    moment = now_iso()
    cursor = db.execute(
        """
        UPDATE post SET
            caption = ?, media_path = ?, media_kind = ?, public_image_url = ?,
            networks = ?, publish_at = ?, updated_at = ?
        WHERE id = ? AND status = 'queued'
        """,
        (
            caption,
            media_path,
            media_kind,
            public_image_url or None,
            ",".join(networks),
            publish_at,
            moment,
            post_id,
        ),
    )
    if cursor.rowcount != 1:
        return False
    db.execute("DELETE FROM delivery WHERE post_id = ? AND status != 'published'", (post_id,))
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
    rows = db.execute("SELECT status, error FROM delivery WHERE post_id = ?", (post_id,)).fetchall()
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
        "UPDATE post SET status = 'cancelled', updated_at = ? WHERE id = ? AND status = 'queued'",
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


def page_shell(title, body):
    if title in {"Home", "Analytics", "Connect", "Connected"}:
        active = "analytics"
    elif title in {"Compose", "Create post"}:
        active = "compose"
    elif title in {"Schedule", "Planning"}:
        active = "planning"
    else:
        active = ""

    def nav_class(name):
        return "on" if active == name else ""

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · Personal Poster</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&display=swap" rel="stylesheet">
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
    background: #f6f5f8;
    color: var(--ink);
    font: 15px/1.45 "Plus Jakarta Sans", "Segoe UI", sans-serif;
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
    width: 12px;
    height: 12px;
    border-radius: 4px;
    background: var(--lime);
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
  .topbar .create {{ margin-left: auto; }}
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
  main {{ width: min(1120px, calc(100% - 2rem)); margin: 0 auto; padding: 1.4rem 0 3rem; }}
  h1 {{ margin: 0; font-size: 1.65rem; letter-spacing: -0.04em; }}
  h2 {{ margin: 0; font-size: 1.05rem; }}
  h3 {{ margin: 1rem 0 0.55rem; font-size: 0.92rem; }}
  .page-head {{ display: flex; justify-content: space-between; gap: 1rem; align-items: flex-end; margin-bottom: 1rem; }}
  .head-actions {{ display: flex; gap: 0.5rem; align-items: center; }}
  .muted {{ color: var(--muted); }}
  .error, .warn {{ border-radius: 12px; padding: 0.8rem 1rem; margin: 0 0 1rem; }}
  .error {{ background: #fff1f0; border: 1px solid #ffccc7; }}
  .warn {{ background: #fff8df; border: 1px solid #ffe58f; }}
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
  .panel.facebook {{ box-shadow: inset 3px 0 0 var(--fb), 0 10px 28px rgba(44, 27, 46, 0.05); }}
  .panel.instagram {{ box-shadow: inset 3px 0 0 var(--ig), 0 10px 28px rgba(44, 27, 46, 0.05); }}
  .badge {{
    width: 22px; height: 22px; border-radius: 50%;
    display: inline-flex; align-items: center; justify-content: center;
    color: #fff; font-size: 11px; font-weight: 800;
  }}
  .badge.facebook {{ background: var(--fb); }}
  .badge.instagram {{ background: linear-gradient(135deg, #f9ce34, #ee2a7b 55%, #6228d7); }}
  .post-list {{ display: grid; gap: 0.55rem; }}
  .post-card, .plan-card {{
    display: block;
    background: #fff;
    border: 1px solid var(--line);
    border-left: 4px solid var(--ink);
    border-radius: 14px;
    padding: 0.75rem 0.85rem;
    text-decoration: none;
  }}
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
  .plan-card {{ display: flex; justify-content: space-between; gap: 1rem; align-items: center; margin-bottom: 0.65rem; }}
  .plan-actions {{ display: flex; gap: 0.4rem; align-items: center; }}
  form.inline {{ display: inline; }}
  .week-scroll {{ overflow-x: auto; margin-bottom: 1.2rem; }}
  .week {{
    display: grid;
    grid-template-columns: repeat(7, minmax(0, 1fr));
    gap: 0.45rem;
  }}
  .day {{
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 14px;
    min-height: 148px;
    padding: 0.45rem;
  }}
  .day.today {{ background: #fff4fa; box-shadow: inset 0 0 0 1px #f3b7d8; }}
  .day-name {{ color: var(--muted); font-size: 0.72rem; font-weight: 700; letter-spacing: 0.04em; margin-bottom: 0.4rem; }}
  .day-name b {{ color: var(--ink); font-size: 0.95rem; margin-left: 0.15rem; }}
  .week-card {{
    display: block;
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
  .composer {{ display: grid; grid-template-columns: 1.3fr 0.7fr; gap: 1rem; align-items: start; }}
  .field {{ display: block; margin: 0.85rem 0; font-weight: 700; }}
  textarea, input[type="url"], input[type="datetime-local"], input[type="file"] {{
    width: 100%;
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
  .phone {{
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 22px;
    padding: 0.8rem;
    box-shadow: 0 16px 40px rgba(44, 27, 46, 0.08);
  }}
  .phone-media {{
    height: 180px;
    border-radius: 16px;
    background: linear-gradient(160deg, #f7d7ea, #e7ff56 70%, #fff);
    display: flex;
    align-items: flex-end;
    padding: 0.8rem;
    font-weight: 700;
  }}
  .phone-meta {{ display: flex; justify-content: space-between; align-items: center; margin: 0.7rem 0 0.3rem; }}
  .tabs {{ display: flex; gap: 1rem; border-bottom: 1px solid var(--line); margin-bottom: 0.9rem; }}
  .tabs span {{ padding-bottom: 0.45rem; color: var(--muted); font-weight: 700; }}
  .tabs .on {{ color: var(--ink); border-bottom: 2px solid var(--ink); }}
  @media (max-width: 860px) {{
    .topbar {{ height: auto; flex-wrap: wrap; padding: 0.7rem 1rem; }}
    .topbar nav a {{ height: 42px; }}
    .kpis, .composer, .page-head {{ grid-template-columns: 1fr; display: grid; }}
    .page-head {{ display: flex; flex-direction: column; align-items: flex-start; }}
    .week {{ width: max-content; min-width: 100%; grid-template-columns: repeat(7, 148px); }}
    .plan-card {{ flex-direction: column; align-items: flex-start; }}
  }}
</style>
</head>
<body>
<header class="topbar">
  <a class="brand" href="/"><i></i>Personal Poster</a>
  <nav>
    <a class="{nav_class("analytics")}" href="/">Analytics</a>
    <a class="{nav_class("planning")}" href="/schedule">Planning</a>
  </nav>
  <a class="create {nav_class("compose")}" href="/compose">+ Create post</a>
</header>
<div class="rainbow"></div>
<main>
{body}
</main>
</body>
</html>
"""


def error_page(messages):
    items = "".join(f"<li>{html.escape(message)}</li>" for message in messages)
    return f'<div class="error"><ul>{items}</ul></div>'


def login_note(row):
    expiry = row["user_token_expires_at"]
    if not expiry:
        return ""
    remaining = parse_iso(expiry) - datetime.now(timezone.utc)
    if remaining < TOKEN_REFRESH_WINDOW:
        return f'<p class="warn">Meta login expires {html.escape(format_ist(expiry))}. Open the app once and it will try to renew it.</p>'
    return f'<p class="muted">Meta login valid until {html.escape(format_ist(expiry))}.</p>'


def kpi(label, value):
    shown = "—" if value is None else f"{int(value):,}"
    return f'<article class="kpi"><span>{html.escape(label)}</span><strong>{shown}</strong></article>'


def clip(text, limit):
    cleaned = (text or "").strip().replace("\n", " ")
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def render_posts(posts, network):
    if not posts:
        return "<p class='muted'>No recent posts returned.</p>"
    items = []
    for post in posts:
        caption = clip(post.get("caption"), 140) or "(no caption)"
        when = post.get("when") or ""
        counts = []
        if post.get("likes") is not None:
            counts.append(f"{int(post['likes'])} likes")
        if post.get("comments") is not None:
            counts.append(f"{int(post['comments'])} comments")
        detail = " · ".join(counts)
        mark = "f" if network == "facebook" else "ig"
        body = (
            f'<div class="post-top"><span class="badge {network}">{mark}</span>'
            f'<span class="muted">{html.escape(when)}</span></div>'
            f"<strong>{html.escape(caption)}</strong>"
            f'<p class="muted">{html.escape(detail)}</p>'
        )
        if post.get("link"):
            items.append(f'<a class="post-card {network}" href="{html.escape(post["link"])}">{body}</a>')
        else:
            items.append(f'<article class="post-card {network}">{body}</article>')
    return '<div class="post-list">' + "".join(items) + "</div>"


def render_network(title, block):
    network = title.lower()
    if not block:
        return f'<section class="panel"><h2>{html.escape(title)}</h2><p class="muted">Not connected.</p></section>'
    tiles = [
        kpi("Followers", block.get("followers")),
        kpi(block.get("views_label") or "Views", block.get("views")),
        kpi(block.get("interactions_label") or "Interactions", block.get("interactions")),
    ]
    if block.get("reach") is not None:
        tiles.append(kpi("Reach", block.get("reach")))
    note = f'<p class="muted">{html.escape(block["note"])}</p>' if block.get("note") else ""
    errors = "".join(f'<p class="error">{html.escape(item)}</p>' for item in block.get("errors") or [])
    mark = "f" if network == "facebook" else "ig"
    return f"""
    <section class="panel {network}">
      <div class="panel-head">
        <span class="badge {network}">{mark}</span>
        <h2>{html.escape(title)}</h2>
        <span class="mini">Last 30 days</span>
      </div>
      <div class="kpis">{''.join(tiles)}</div>
      {note}
      <h3>Recent posts</h3>
      {render_posts(block.get("posts") or [], network)}
      {errors}
    </section>
    """


def render_home(row, snapshot, notice):
    instagram = f"@{row['ig_username']}" if row["ig_username"] else "No linked Instagram"
    body = f"""
    <div class="page-head">
      <div>
        <h1>Analytics</h1>
        <p class="muted">{html.escape(row["page_name"])} · {html.escape(instagram)} · saved {html.escape(format_ist(row["updated_at"]))}</p>
      </div>
      <div class="head-actions">
        <form method="post" action="/analytics/refresh"><button class="pill" type="submit">Refresh</button></form>
        <a class="pill" href="/auth/meta/start">Reconnect</a>
      </div>
    </div>
    """
    body += login_note(row)
    if notice:
        body += f'<p class="warn">{html.escape(notice)}</p>'
    if snapshot is None:
        body += '<section class="panel"><p>Analytics have not been loaded yet. Refresh to pull the last 30 days.</p></section>'
        return page_shell("Analytics", body)
    payload = json.loads(snapshot["payload_json"])
    body += f'<p class="muted">Updated {html.escape(format_ist(snapshot["fetched_at"]))}. Facebook view counts often lag by a day or two.</p>'
    body += render_network("Facebook", payload.get("facebook"))
    body += render_network("Instagram", payload.get("instagram"))
    shared = payload.get("errors") or []
    if shared:
        body += error_page(shared)
    return page_shell("Analytics", body)


def render_compose(row, messages=None, form=None, post_id=None):
    if row is None:
        return page_shell(
            "Create post",
            '<section class="panel"><p>Connect Meta before composing.</p><p><a class="create" href="/auth/meta/start">Connect Meta</a></p></section>',
        )
    if form is None:
        form = {}
        selected = {"facebook", "instagram"} if row["ig_user_id"] else {"facebook"}
    else:
        selected = set(form.get("networks") or [])
    caption = form.get("caption") or ""
    public_image_url = form.get("public_image_url") or ""
    when = form.get("when") or "now"
    publish_local = form.get("publish_local") or ""
    facebook_checked = "checked" if "facebook" in selected else ""
    instagram_checked = "checked" if "instagram" in selected else ""
    instagram_disabled = "" if row["ig_user_id"] else "disabled"
    now_checked = "checked" if when != "schedule" else ""
    later_checked = "checked" if when == "schedule" else ""
    hidden = f'<input type="hidden" name="post_id" value="{int(post_id)}">' if post_id else ""
    errors = error_page(messages) if messages else ""
    brand = html.escape(row["page_name"])
    if row["ig_username"]:
        brand += " and @" + html.escape(row["ig_username"])
    preview = html.escape(clip(caption, 180) or "Your caption will show here")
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
            <div class="net-row">
              <label class="net-toggle facebook"><input type="checkbox" name="networks" value="facebook" {facebook_checked}><span class="badge facebook">f</span> Facebook</label>
              <label class="net-toggle instagram"><input type="checkbox" name="networks" value="instagram" {instagram_checked} {instagram_disabled}><span class="badge instagram">ig</span> Instagram</label>
            </div>
            <label class="field">Caption
              <textarea name="caption" maxlength="{CAPTION_LIMIT}">{html.escape(caption)}</textarea>
            </label>
            <label class="field">Photo or video
              <input type="file" name="media" accept=".jpg,.jpeg,.png,.webp,.mp4,.mov,.m4v">
            </label>
            <label class="field">Public image URL
              <input type="url" name="public_image_url" placeholder="https://example.com/photo.jpg" value="{html.escape(public_image_url)}">
            </label>
            <p class="hint">Facebook can take text, a photo from this computer, or a Reel. Instagram feed photos need a public https URL, because Meta downloads the file. Reels upload from this computer. Use an mp4, ideally vertical, 3 to 90 seconds.</p>
            <div class="segment">
              <label><input type="radio" name="when" value="now" {now_checked}> Next queue check</label>
              <label><input type="radio" name="when" value="schedule" {later_checked}> Schedule</label>
            </div>
            <label class="field">When, India time
              <input type="datetime-local" name="publish_local" value="{html.escape(publish_local)}">
            </label>
            <p><button class="create" type="submit">Schedule post</button></p>
          </form>
          <aside class="phone" aria-label="Post preview">
            <div class="phone-media" id="preview-media">Photo or Reel</div>
            <div class="phone-meta"><span class="mini">Preview</span><span class="muted">Draft</span></div>
            <strong id="preview-caption">{preview}</strong>
            <p class="muted" id="preview-when">Next queue check · IST</p>
          </aside>
        </div>
        <script>
        (function () {{
          var caption = document.querySelector("[name=caption]");
          var preview = document.getElementById("preview-caption");
          var when = document.getElementById("preview-when");
          var file = document.querySelector("[name=media]");
          var media = document.getElementById("preview-media");
          var url = document.querySelector("[name=public_image_url]");
          var local = document.querySelector("[name=publish_local]");
          function paint() {{
            var text = (caption.value || "").trim();
            preview.textContent = text || "Your caption will show here";
            var scheduled = document.querySelector("[name=when][value=schedule]").checked;
            when.textContent = scheduled && local.value ? local.value.replace("T", " ") + " IST" : "Next queue check · IST";
            var name = file.files && file.files[0] ? file.files[0].name : (url.value || "Photo or Reel");
            media.textContent = name;
          }}
          caption.addEventListener("input", paint);
          local.addEventListener("input", paint);
          url.addEventListener("input", paint);
          file.addEventListener("change", paint);
          document.querySelectorAll("[name=when]").forEach(function (node) {{ node.addEventListener("change", paint); }});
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
        networks = [item["network"] for item in siblings if item["network"]]
        if networks == ["facebook"]:
            accent = "facebook"
        elif networks == ["instagram"]:
            accent = "instagram"
        else:
            accent = "both" if "facebook" in networks and "instagram" in networks else (networks[0] if networks else "both")
        posts.append({"row": row, "siblings": siblings, "accent": accent})
    return posts


def render_week(posts):
    now = datetime.now(IST)
    start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    columns = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        today = " today" if day.date() == now.date() else ""
        cards = []
        for post in posts:
            moment = parse_iso(post["row"]["publish_at"]).astimezone(IST)
            if moment.date() != day.date():
                continue
            caption = clip(post["row"]["caption"], 42) or post["row"]["media_kind"] or "Post"
            label = f'<span>{html.escape(moment.strftime("%H:%M"))}</span><strong>{html.escape(caption)}</strong>'
            if post["row"]["status"] == "queued":
                cards.append(f'<a class="week-card {post["accent"]}" href="/compose?id={post["row"]["id"]}">{label}</a>')
            else:
                cards.append(f'<div class="week-card {post["accent"]}">{label}</div>')
        columns.append(
            f'<div class="day{today}"><div class="day-name">{day.strftime("%a").upper()} <b>{day.strftime("%d")}</b></div>{"".join(cards)}</div>'
        )
    return '<div class="week-scroll"><div class="week">' + "".join(columns) + "</div></div>"


def render_schedule(rows):
    posts = unique_posts(rows)
    head = """
    <div class="page-head">
      <div>
        <h1>Planning</h1>
        <p class="muted">This week and the full list. India time. The queue checks about every 30 seconds.</p>
      </div>
    </div>
    <h2 style="margin:0 0 0.6rem">This week</h2>
    """
    if not posts:
        body = head + render_week([]) + '<section class="panel"><p>No posts yet.</p><p class="muted">Cancel or edit only works while a post is queued. Retry sends failed networks again.</p></section>'
        return page_shell("Planning", body)
    cards = []
    for post in posts:
        row = post["row"]
        bits = []
        for item in post["siblings"]:
            label = " ".join(part for part in (item["network"], item["delivery_status"]) if part)
            if item["delivery_error"]:
                label += f": {item['delivery_error']}"
            bits.append(f'<span class="mini">{html.escape(label)}</span>')
        caption = clip(row["caption"], 120) or row["media_kind"] or "Attachment"
        actions = []
        if row["status"] == "queued":
            actions.append(f'<a class="pill" href="/compose?id={row["id"]}">Edit</a>')
            actions.append(
                f'<form class="inline" method="post" action="/posts/action"><input type="hidden" name="post_id" value="{row["id"]}"><input type="hidden" name="action" value="cancel"><button class="quiet" type="submit">Cancel</button></form>'
            )
        if row["status"] == "failed":
            actions.append(
                f'<form class="inline" method="post" action="/posts/action"><input type="hidden" name="post_id" value="{row["id"]}"><input type="hidden" name="action" value="retry"><button type="submit">Retry</button></form>'
            )
        cards.append(
            f"""
            <article class="plan-card {post["accent"]}">
              <div>
                <div class="plan-main">
                  <span class="status {html.escape(row["status"])}">{html.escape(row["status"])}</span>
                  <span class="muted">{html.escape(format_ist(row["publish_at"]))}</span>
                  {''.join(bits)}
                </div>
                <strong>{html.escape(caption)}</strong>
              </div>
              <div class="plan-actions">{''.join(actions)}</div>
            </article>
            """
        )
    note = '<h2 style="margin:0.4rem 0 0.7rem">All posts</h2><p class="hint">Edit and cancel stay available while a post is queued. Retry sends only the networks that failed.</p>'
    return page_shell("Planning", head + render_week(posts) + note + "".join(cards))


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


def delete_media(stored_name):
    if not stored_name:
        return
    path = MEDIA_DIR / Path(stored_name).name
    if path.is_file():
        path.unlink()


def insight_number(metric):
    total = metric.get("total_value")
    if isinstance(total, dict) and isinstance(total.get("value"), (int, float)):
        return int(total["value"])
    values = metric.get("values") or []
    amount = 0
    seen = False
    for item in values:
        value = item.get("value")
        if isinstance(value, (int, float)):
            amount += int(value)
            seen = True
    return amount if seen else None


def graph_optional(path, params):
    try:
        return graph(path, params), None
    except RuntimeError as error:
        return None, str(error)


def recent_facebook_posts(page_id, token):
    fields = "message,created_time,permalink_url"
    payload, error = graph_optional(
        f"{page_id}/published_posts",
        {"fields": fields + ",reactions.summary(true),comments.summary(true)", "limit": "6", "access_token": token},
    )
    if payload is None:
        payload, error = graph_optional(
            f"{page_id}/published_posts",
            {"fields": fields, "limit": "6", "access_token": token},
        )
    if payload is None:
        return [], error
    posts = []
    for item in payload.get("data") or []:
        reactions = ((item.get("reactions") or {}).get("summary") or {}).get("total_count")
        comments = ((item.get("comments") or {}).get("summary") or {}).get("total_count")
        posts.append(
            {
                "caption": item.get("message") or "",
                "when": format_ist(item.get("created_time")),
                "link": item.get("permalink_url"),
                "likes": reactions,
                "comments": comments,
            }
        )
    return posts, None


def recent_instagram_posts(ig_id, token):
    payload, error = graph_optional(
        f"{ig_id}/media",
        {
            "fields": "caption,media_type,timestamp,like_count,comments_count,permalink",
            "limit": "6",
            "access_token": token,
        },
    )
    if payload is None:
        return [], error
    posts = []
    for item in payload.get("data") or []:
        posts.append(
            {
                "caption": item.get("caption") or item.get("media_type") or "",
                "when": format_ist(item.get("timestamp")),
                "link": item.get("permalink"),
                "likes": item.get("like_count"),
                "comments": item.get("comments_count"),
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


def fetch_analytics(row):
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
    posts, error = recent_facebook_posts(row["page_id"], row["page_token"])
    facebook["posts"] = posts
    if error:
        facebook["errors"].append(error)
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
        posts, error = recent_instagram_posts(row["ig_user_id"], row["page_token"])
        instagram["posts"] = posts
        if error:
            instagram["errors"].append(error)
    return {"facebook": facebook, "instagram": instagram, "errors": []}


def store_analytics(db, payload):
    db.execute(
        """
        INSERT INTO metric_snapshot (id, payload_json, fetched_at)
        VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            payload_json = excluded.payload_json,
            fetched_at = excluded.fetched_at
        """,
        (json.dumps(payload), now_iso()),
    )
    db.commit()


def analytics_stale(db):
    row = db.execute("SELECT fetched_at FROM metric_snapshot WHERE id = 1").fetchone()
    if row is None:
        return True
    fetched = parse_iso(row["fetched_at"])
    return datetime.now(timezone.utc) - fetched > ANALYTICS_MAX_AGE


def maybe_refresh_token(db, row):
    expiry = parse_iso(row["user_token_expires_at"])
    if expiry is None or expiry - datetime.now(timezone.utc) > TOKEN_REFRESH_WINDOW:
        return None
    today = datetime.now(IST).date().isoformat()
    if state_get(db, "token_checked_on") == today:
        return state_get(db, "token_notice")
    state_set(db, "token_checked_on", today)
    try:
        renewed = graph(
            "oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": ENV["META_APP_ID"],
                "client_secret": ENV["META_APP_SECRET"],
                "fb_exchange_token": row["user_token"],
            },
        )
        pages = fetch_pages(renewed["access_token"])
        chosen = next((page for page in pages if page["id"] == row["page_id"]), None)
        if chosen is None:
            raise RuntimeError("The saved Page was not in the renewed login.")
        save_connection(db, chosen, renewed["access_token"], expiry_iso(renewed.get("expires_in")))
        state_set(db, "token_notice", "")
        return None
    except RuntimeError as error:
        notice = f"Could not renew the Meta login: {error}"
        state_set(db, "token_notice", notice)
        return notice


def wait_until(predicate, attempts, pause, timeout_message):
    last = None
    for _ in range(attempts):
        done, last = predicate()
        if done:
            return last
        time.sleep(pause)
    raise RuntimeError(last or timeout_message)


def wait_ig_ready(container_id, token):
    def check():
        body = graph(container_id, {"fields": "status_code,status", "access_token": token})
        code = body.get("status_code")
        if code in {"FINISHED", "PUBLISHED"}:
            return True, code
        if code in {"ERROR", "EXPIRED"}:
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
    caption = post["caption"] or ""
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


def publish_instagram(post, token, ig_id, container_id=None, on_container=None):
    if not ig_id:
        raise RuntimeError("Instagram is not connected.")
    caption = post["caption"] or ""
    if post["media_kind"] == "video":
        needs_upload = True
        if container_id:
            body = graph(container_id, {"fields": "status_code", "access_token": token})
            code = body.get("status_code")
            if code in {"ERROR", "EXPIRED", None}:
                container_id = None
            elif code in {"FINISHED", "PUBLISHED"}:
                needs_upload = False
        if not container_id:
            created = graph_post(
                f"{ig_id}/media",
                token,
                {"media_type": "REELS", "upload_type": "resumable", "caption": caption},
            )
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
        return published.get("id") or container_id, container_id
    image_url = instagram_image_url(post["public_image_url"], post["media_path"], post["media_kind"])
    if not image_url:
        raise RuntimeError("Instagram feed photos need a public https image URL.")
    if not container_id:
        created = graph_post(f"{ig_id}/media", token, {"image_url": image_url, "caption": caption})
        container_id = created["id"]
        if on_container:
            on_container(container_id)
    wait_ig_ready(container_id, token)
    published = graph_post(f"{ig_id}/media_publish", token, {"creation_id": container_id})
    return published.get("id") or container_id, container_id


def publish_claimed(db, post_id):
    post_row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
    connection_row = load_connection(db)
    if post_row is None or connection_row is None:
        return
    post = dict(post_row)
    account = dict(connection_row)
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
            elif delivery["network"] == "instagram":
                remote_id, container_id = publish_instagram(
                    post,
                    account["page_token"],
                    account["ig_user_id"],
                    container_id,
                    on_container=remember,
                )
                mark_delivery(db, post_id, "instagram", "published", remote_id=remote_id, container_id=container_id)
            else:
                mark_delivery(db, post_id, delivery["network"], "failed", error="Unknown network")
        except Exception as error:
            mark_delivery(db, post_id, delivery["network"], "failed", container_id=container_id, error=scrub(error))
    sync_post_status(db, post_id)


def run_due(db, publisher=publish_claimed):
    for post_id in claim_due(db, now_iso()):
        publisher(db, post_id)


def maintenance_cycle():
    copied = None
    with db_session() as db:
        run_due(db)
        row = load_connection(db)
        if row is None:
            return
        maybe_refresh_token(db, row)
        row = load_connection(db)
        if analytics_stale(db):
            copied = dict(row)
        db.commit()
    if copied is None:
        return
    try:
        payload = fetch_analytics(copied)
    except Exception as error:
        print("analytics:", scrub(error), file=sys.stderr)
        return
    with db_session() as db:
        store_analytics(db, payload)


def worker():
    while True:
        try:
            maintenance_cycle()
        except Exception as error:
            print("queue:", scrub(error), file=sys.stderr)
        WAKE.wait(QUEUE_PAUSE_SECONDS)
        WAKE.clear()


def list_posts(db):
    return db.execute(
        """
        SELECT post.*, delivery.network, delivery.status AS delivery_status, delivery.error AS delivery_error
        FROM post
        LEFT JOIN delivery ON delivery.post_id = post.id
        ORDER BY post.publish_at DESC, post.id DESC, delivery.network
        """
    ).fetchall()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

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
        try:
            if parsed.path == "/":
                self.handle_home()
            elif parsed.path == "/compose":
                self.handle_compose_form(parse_qs(parsed.query))
            elif parsed.path == "/schedule":
                self.handle_schedule()
            elif parsed.path.startswith("/media/"):
                self.handle_media(parsed.path[len("/media/"):])
            elif parsed.path == "/auth/meta/start":
                self.handle_start()
            elif parsed.path == "/auth/meta/callback":
                self.handle_callback(parse_qs(parsed.query))
            else:
                self.send_html(404, page_shell("Not found", "<p>That page does not exist.</p>"))
        except Exception as error:
            self.send_html(500, page_shell("Error", error_page([scrub(error)])))

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            raw = self.read_body()
            fields, upload = parse_request_body(self.headers.get("Content-Type"), raw)
        except ValueError as error:
            self.send_html(400, page_shell("Error", error_page([str(error)])))
            return
        try:
            if parsed.path == "/auth/meta/choose":
                self.handle_choose((fields.get("page_id") or [""])[0])
            elif parsed.path == "/compose":
                self.handle_compose_post(fields, upload)
            elif parsed.path == "/posts/action":
                self.handle_action(fields)
            elif parsed.path == "/analytics/refresh":
                self.handle_refresh()
            else:
                self.send_html(404, page_shell("Not found", "<p>That page does not exist.</p>"))
        except Exception as error:
            self.send_html(500, page_shell("Error", error_page([scrub(error)])))

    def handle_home(self):
        with db_session() as db:
            row = load_connection(db)
            if row is None:
                body = """
                <section class="panel">
                  <h1>Analytics</h1>
                  <p>Connect the Facebook Page and the Instagram professional account linked to it.</p>
                  <p><a class="create" href="/auth/meta/start">Connect Meta</a></p>
                </section>
                """
                self.send_html(200, page_shell("Connect", body))
                return
            snapshot = db.execute("SELECT * FROM metric_snapshot WHERE id = 1").fetchone()
            notice = state_get(db, "token_notice")
        self.send_html(200, render_home(row, snapshot, notice))

    def handle_compose_form(self, query):
        with db_session() as db:
            row = load_connection(db)
            post_id = (query.get("id") or [""])[0]
            if not post_id or row is None:
                self.send_html(200, render_compose(row))
                return
            post = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
        if post is None or post["status"] != "queued":
            self.send_html(400, page_shell("Compose", error_page(["Only a queued post can be edited."])))
            return
        form = {
            "caption": post["caption"],
            "public_image_url": post["public_image_url"] or "",
            "networks": (post["networks"] or "").split(","),
            "when": "schedule",
            "publish_local": ist_input_value(post["publish_at"]),
        }
        self.send_html(200, render_compose(row, form=form, post_id=post["id"]))

    def handle_schedule(self):
        with db_session() as db:
            rows = list_posts(db)
        self.send_html(200, render_schedule(rows))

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

    def handle_compose_post(self, fields, upload):
        with db_session() as db:
            row = load_connection(db)
            if row is None:
                self.send_html(400, page_shell("Compose", error_page(["Connect Meta first."])))
                return
            caption = (fields.get("caption") or [""])[0]
            public_image_url = (fields.get("public_image_url") or [""])[0].strip()
            networks = [item for item in fields.get("networks") or [] if item in {"facebook", "instagram"}]
            when = (fields.get("when") or ["now"])[0]
            post_id_raw = (fields.get("post_id") or [""])[0]
            existing = None
            if post_id_raw:
                existing = db.execute("SELECT * FROM post WHERE id = ?", (post_id_raw,)).fetchone()
                if existing is None or existing["status"] != "queued":
                    self.send_html(400, page_shell("Compose", error_page(["Only a queued post can be edited."])))
                    return
            media_path = existing["media_path"] if existing else None
            media_kind = existing["media_kind"] if existing else None
            form_state = {
                "caption": caption,
                "public_image_url": public_image_url,
                "networks": networks,
                "when": when,
                "publish_local": (fields.get("publish_local") or [""])[0],
            }
            try:
                if upload is not None:
                    media_kind = media_kind_for(upload["filename"])
                    if media_kind is None:
                        raise ValueError("Use a jpg, png, or webp image, or an mp4 or mov video.")
                    if len(upload["data"]) > MAX_UPLOAD:
                        raise ValueError("That file is larger than 100 MB.")
                if when == "schedule":
                    raw_when = (fields.get("publish_local") or [""])[0]
                    if not raw_when:
                        raise ValueError("Pick a date and time.")
                    publish_at = parse_ist_local(raw_when)
                else:
                    publish_at = now_iso()
                messages = validate_compose(
                    caption,
                    networks,
                    media_kind,
                    public_image_url,
                    bool(row["ig_user_id"]),
                    publish_at,
                )
                if messages:
                    raise ValueError("\n".join(messages))
                if upload is not None:
                    media_path, media_kind = save_upload(upload)
                    if existing and existing["media_path"] and existing["media_path"] != media_path:
                        delete_media(existing["media_path"])
            except ValueError as error:
                messages = [line for line in str(error).split("\n") if line]
                self.send_html(400, render_compose(row, messages, form_state, existing["id"] if existing else None))
                return
            if existing:
                update_queued_post(db, existing["id"], caption, media_path, media_kind, public_image_url, networks, publish_at)
            else:
                insert_post(db, caption, media_path, media_kind, public_image_url, networks, publish_at)
        WAKE.set()
        self.redirect("/schedule")

    def handle_action(self, fields):
        action = (fields.get("action") or [""])[0]
        post_id = (fields.get("post_id") or [""])[0]
        if not str(post_id).isdigit():
            self.send_html(400, page_shell("Schedule", error_page(["Missing post."])))
            return
        with db_session() as db:
            if action == "cancel":
                ok = cancel_post(db, int(post_id))
            elif action == "retry":
                ok = retry_post(db, int(post_id))
            else:
                ok = False
        if not ok:
            self.send_html(400, page_shell("Schedule", error_page(["That post can no longer be changed."])))
            return
        if action == "retry":
            WAKE.set()
        self.redirect("/schedule")

    def handle_refresh(self):
        with db_session() as db:
            row = load_connection(db)
            copied = dict(row) if row is not None else None
            db.commit()
        if copied is None:
            self.redirect("/")
            return
        payload = fetch_analytics(copied)
        with db_session() as db:
            store_analytics(db, payload)
        self.redirect("/")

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
            self.send_html(400, page_shell("Connect failed", error_page(["The login session did not match. Start again from the home page."])))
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
            pages = fetch_pages(user_token)
        except RuntimeError as error:
            self.send_html(502, page_shell("Connect failed", error_page([str(error)])))
            return
        if not pages:
            self.send_html(
                200,
                page_shell(
                    "No Pages",
                    '<p class="error">Meta returned no Facebook Pages for this login. The account needs a Page you manage.</p><p><a href="/">Back</a></p>',
                ),
            )
            return
        if len(pages) == 1:
            with db_session() as db:
                save_connection(db, pages[0], user_token, user_expiry)
            self.redirect("/")
            return
        with db_session() as db:
            db.execute(
                """
                INSERT INTO pending_login (id, user_token, user_token_expires_at, pages_json, created_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    user_token = excluded.user_token,
                    user_token_expires_at = excluded.user_token_expires_at,
                    pages_json = excluded.pages_json,
                    created_at = excluded.created_at
                """,
                (user_token, user_expiry, json.dumps(pages), now_iso()),
            )
            db.commit()
        options = []
        for page in pages:
            instagram = (page.get("instagram_business_account") or {}).get("username")
            label = page["name"] + (f" · Instagram @{instagram}" if instagram else " · no linked Instagram")
            options.append(
                f'<label><input type="radio" name="page_id" value="{html.escape(page["id"])}" required> {html.escape(label)}</label><br>'
            )
        body = "<p>Choose the Page to connect.</p><form method=\"post\" action=\"/auth/meta/choose\">" + "".join(options) + '<p><button type="submit">Save</button></p></form>'
        self.send_html(200, page_shell("Choose a Page", body))

    def handle_choose(self, page_id):
        with db_session() as db:
            pending = db.execute("SELECT * FROM pending_login WHERE id = 1").fetchone()
            if pending is None:
                self.send_html(400, page_shell("Choose a Page", error_page(["The Page list expired. Connect again."])))
                return
            pages = json.loads(pending["pages_json"])
            chosen = next((page for page in pages if page["id"] == page_id), None)
            if chosen is None:
                self.send_html(400, page_shell("Choose a Page", error_page(["That Page was not in the list."])))
                return
            save_connection(db, chosen, pending["user_token"], pending["user_token_expires_at"])
        self.redirect("/")


def main():
    if not CERT_PATH.exists() or not KEY_PATH.exists():
        raise SystemExit(f"Missing TLS certificate at {CERT_PATH}")
    DB_PATH.touch(mode=0o600, exist_ok=True)
    os.chmod(DB_PATH, 0o600)
    MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
    thread = threading.Thread(target=worker, name="personal-poster-queue", daemon=True)
    thread.start()
    server = ThreadingHTTPServer(("127.0.0.1", 8000), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERT_PATH, KEY_PATH)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    print("Personal Poster listening on https://localhost:8000", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
