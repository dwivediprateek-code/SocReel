"""SQLite connection, schema migrations, and low-level data helpers.

This module is intentionally independent of the HTTP/application layer. The
server passes its current database path so tests can continue to redirect
DB_PATH without importing this module's state.
"""

import json
import os
import queue
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

SCHEMA_VERSION = 23
_DB_LOCK = threading.Lock()
_SCHEMA_READY = set()
_POSTGRES_URL = ""
IDENTITY_TABLES = {
    "user", "workspace", "workspace_member", "connection", "post", "delivery",
    "metric_point", "post_stat", "hashtag_set", "comment_reply", "comment_like",
    "email_verification", "session", "password_reset", "account_event", "audit_log",
    "job", "delivery_attempt", "post_approval", "campaign", "post_clip", "post_subtitle", "brand_profile", "brand_source", "comment_suggestion",
}


def configure(values=None):
    global _POSTGRES_URL
    values = values or {}
    # An explicitly set empty environment value disables PostgreSQL even when
    # .env contains a URL. The test suite relies on that.
    if "SOCREEL_DATABASE_URL" in os.environ:
        _POSTGRES_URL = str(os.environ.get("SOCREEL_DATABASE_URL") or "").strip()
    else:
        _POSTGRES_URL = str(values.get("SOCREEL_DATABASE_URL", "") or "").strip()


def is_postgres():
    return bool(_POSTGRES_URL)


def _pg_value(value):
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


class PgRow:
    __slots__ = ("_keys", "_values")

    def __init__(self, keys, values):
        self._keys = tuple(keys)
        self._values = tuple(_pg_value(value) for value in values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._keys.index(key)]

    def keys(self):
        return list(self._keys)

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return repr(dict(zip(self._keys, self._values)))


class PgCursor:
    def __init__(self, connection):
        self._connection = connection
        self._cursor = connection.cursor()
        self._synthetic = None
        self._lastrowid = None

    def execute(self, sql, params=()):
        text = str(sql)
        if re.match(r"\s*PRAGMA\s+integrity_check", text, re.I):
            self._synthetic = [PgRow(("integrity_check",), ("ok",))]
            return self
        if re.match(r"\s*PRAGMA\b", text, re.I):
            self._synthetic = []
            return self
        insert = re.match(
            r'\s*INSERT\s+(OR\s+IGNORE\s+)?INTO\s+"?([A-Za-z_][A-Za-z0-9_]*)"?',
            text, re.I,
        )
        table = insert.group(2).lower() if insert else ""
        ignored = bool(insert.group(1)) if insert else False
        text = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", text, flags=re.I)
        # "user" is reserved in PostgreSQL but not in SQLite.
        text = re.sub(r'(?<!["\w])user(?!["\w])', '"user"', text, flags=re.I)
        text = text.replace("?", "%s")
        if ignored and not re.search(r"\bON\s+CONFLICT\b", text, re.I):
            text = text.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        returning = table in IDENTITY_TABLES and not re.search(r"\bRETURNING\b", text, re.I)
        if returning:
            text = text.rstrip().rstrip(";") + " RETURNING id"
        self._cursor.execute(text, tuple(params or ()))
        self._synthetic = None
        if returning:
            row = self._cursor.fetchone()
            self._lastrowid = row[0] if row else None
        return self

    def fetchone(self):
        if self._synthetic is not None:
            return self._synthetic.pop(0) if self._synthetic else None
        row = self._cursor.fetchone()
        if row is None:
            return None
        keys = [item[0] for item in (self._cursor.description or [])]
        return PgRow(keys, row)

    def fetchall(self):
        if self._synthetic is not None:
            rows = self._synthetic
            self._synthetic = []
            return rows
        rows = self._cursor.fetchall() or []
        keys = [item[0] for item in (self._cursor.description or [])]
        return [PgRow(keys, row) for row in rows]

    def __iter__(self):
        return iter(self.fetchall())

    @property
    def rowcount(self):
        if self._synthetic is not None:
            return len(self._synthetic)
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return self._lastrowid

    def close(self):
        try:
            self._cursor.close()
        except Exception:
            pass


class PgConnection:
    def __init__(self, connection):
        self._connection = connection
        self.row_factory = None
        self.closed = False

    def execute(self, sql, params=()):
        return PgCursor(self._connection).execute(sql, params)

    def cursor(self):
        return PgCursor(self._connection)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._connection.close()

    def executescript(self, _script):
        raise RuntimeError("Use postgres_schema.sql for PostgreSQL schema changes.")


_PG_POOL = queue.LifoQueue(maxsize=5)
_PG_READY = False
_PG_LOCK = threading.Lock()


class PgPooledConnection(PgConnection):
    """A connection returned to the pool instead of closed.

    pg8000 connections are not thread-safe; the pool hands one connection to
    one thread at a time.
    """

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self._connection.rollback()
        except Exception:
            try:
                self._connection.close()
            except Exception:
                pass
            return
        try:
            _PG_POOL.put_nowait(self)
        except queue.Full:
            try:
                self._connection.close()
            except Exception:
                pass


def _new_postgres(url):
    parsed = urlparse(url)
    try:
        import pg8000
    except ImportError as error:
        raise RuntimeError(
            "PostgreSQL driver pg8000 is not available in .vendor. "
            "See INF-001-POSTGRES-MIGRATION.md."
        ) from error
    connection = pg8000.connect(
        user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""),
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 5432,
        database=(parsed.path or "/").lstrip("/") or "postgres",
    )
    wrapped = PgPooledConnection(connection)
    try:
        wrapped.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    except Exception as error:
        wrapped.closed = True
        wrapped._connection.close()
        raise RuntimeError(
            "The PostgreSQL schema is not installed. Apply postgres_schema_compat.sql first."
        ) from error
    global _PG_READY
    if not _PG_READY:
        with _PG_LOCK:
            if not _PG_READY:
                ensure_postgres_columns(wrapped)
                _PG_READY = True
    return wrapped


def ensure_postgres_columns(connection):
    """Idempotent column and table upgrades for a live PostgreSQL database."""
    statements = (
        "ALTER TABLE post ADD COLUMN IF NOT EXISTS qc_state TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE post ADD COLUMN IF NOT EXISTS source_media TEXT NOT NULL DEFAULT ''",
        """
        CREATE TABLE IF NOT EXISTS qc_report (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            workspace_id BIGINT NOT NULL REFERENCES workspace(id) ON DELETE RESTRICT,
            account_id BIGINT NOT NULL REFERENCES connection(id) ON DELETE CASCADE,
            post_id BIGINT NOT NULL REFERENCES post(id) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            model TEXT NOT NULL DEFAULT '',
            prompt_version TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS qc_report_post_idx ON qc_report(post_id, id)",
        "ALTER TABLE post_stat ADD COLUMN IF NOT EXISTS duration_ms INTEGER",
        "ALTER TABLE post_stat ADD COLUMN IF NOT EXISTS plays INTEGER",
        "ALTER TABLE post_stat ADD COLUMN IF NOT EXISTS replays INTEGER",
        "INSERT INTO schema_migrations (version, applied_at) VALUES (23, '2026-12-07T00:00:00+00:00') ON CONFLICT (version) DO NOTHING",
    )
    for statement in statements:
        try:
            connection.execute(statement)
        except Exception as error:
            connection._connection.rollback()
            raise RuntimeError(f"PostgreSQL upgrade failed: {error}") from error
    connection.commit()


def connect_postgres(url):
    while True:
        try:
            wrapped = _PG_POOL.get_nowait()
        except queue.Empty:
            return _new_postgres(url)
        try:
            wrapped.closed = False
            wrapped.execute("SELECT 1").fetchone()
            return wrapped
        except Exception:
            wrapped.closed = True
            try:
                wrapped._connection.close()
            except Exception:
                pass


def _now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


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


def _apply_schema_v1(connection):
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
            refresh_token TEXT NOT NULL DEFAULT '',
            next_refresh_at TEXT,
            refresh_attempts INTEGER NOT NULL DEFAULT 0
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
            updated_at TEXT NOT NULL,
            account_id INTEGER NOT NULL DEFAULT 1,
            lease_owner TEXT NOT NULL DEFAULT '',
            lease_until TEXT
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
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT,
            error_kind TEXT NOT NULL DEFAULT '',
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
    ensure_column(connection, "connection", "next_refresh_at", "TEXT")
    ensure_column(connection, "connection", "refresh_attempts", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "pending_login", "fb_user_id", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "pending_login", "fb_user_name", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "account_id", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "post", "lease_owner", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "lease_until", "TEXT")
    ensure_column(connection, "delivery", "attempts", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "delivery", "next_attempt_at", "TEXT")
    ensure_column(connection, "delivery", "error_kind", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "hashtag_set", "account_id", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "metric_point", "account_id", "INTEGER NOT NULL DEFAULT 1")
    relax_single_row(connection, "connection")
    relax_single_row(connection, "metric_snapshot")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS connection_page_id ON connection(page_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS post_status_publish ON post(status, publish_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS post_account_publish ON post(account_id, publish_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS delivery_status_next ON delivery(status, next_attempt_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS metric_point_account_network ON metric_point(account_id, network, fetched_at)")
    connection.execute(
        """
        INSERT OR IGNORE INTO media_file (name, account_id)
        SELECT media_path, account_id FROM post
        WHERE media_path IS NOT NULL AND media_path != ''
        """
    )
    existing = connection.execute("SELECT MIN(id) AS id FROM connection").fetchone()
    if existing and existing[0] is not None:
        marker = connection.execute("SELECT value FROM app_state WHERE key = 'legacy_account'").fetchone()
        if marker is None:
            connection.execute(
                "INSERT INTO app_state (key, value) VALUES ('legacy_account', ?)",
                (str(existing[0]),),
            )
        chosen = connection.execute("SELECT value FROM app_state WHERE key = 'account_id'").fetchone()
        if chosen is None:
            connection.execute(
                "INSERT INTO app_state (key, value) VALUES ('account_id', ?)",
                (str(existing[0]),),
            )
    connection.commit()




def _apply_schema_v2(connection):
    """Auth foundation: users, email verification tokens, and sessions."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS user (
            id INTEGER PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            email_verified_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            disabled_at TEXT
        );
        CREATE TABLE IF NOT EXISTS email_verification (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS session (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            csrf_token TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            last_seen_at TEXT,
            revoked_at TEXT,
            ip TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS email_verification_user ON email_verification(user_id, expires_at);
        CREATE INDEX IF NOT EXISTS session_user ON session(user_id, expires_at);
        CREATE INDEX IF NOT EXISTS session_token ON session(token_hash);
        """
    )
    connection.commit()


def _apply_schema_v3(connection):
    """Password reset tokens."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS password_reset (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS password_reset_user ON password_reset(user_id, expires_at);
        """
    )
    connection.commit()


def _apply_schema_v4(connection):
    """Account settings events and the deletion-request marker."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS account_event (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            ip TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS account_event_user ON account_event(user_id, created_at)"
    )
    ensure_column(connection, "user", "deletion_requested_at", "TEXT")
    connection.commit()


def _apply_schema_v5(connection):
    """Workspace ownership, membership, and workspace columns on owned rows."""
    moment = _now_iso()
    connection.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS workspace (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            logo_url TEXT NOT NULL DEFAULT '',
            timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
            language TEXT NOT NULL DEFAULT 'en',
            settings_json TEXT NOT NULL DEFAULT '{{}}',
            created_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS workspace_member (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'editor', 'analyst', 'viewer')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(workspace_id, user_id)
        );
        INSERT OR IGNORE INTO workspace (
            id, name, logo_url, timezone, language, settings_json, created_by, created_at, updated_at
        ) VALUES (1, 'Personal', '', 'Asia/Kolkata', 'en', '{{}}', NULL, '{moment}', '{moment}');
        """
    )
    owned = (
        "connection", "post", "delivery", "media_file", "metric_snapshot",
        "metric_point", "post_stat", "hashtag_set", "comment_reply",
        "comment_like", "comment_hold", "account_event",
    )
    for table in owned:
        ensure_column(connection, table, "workspace_id", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "session", "workspace_id", "INTEGER")
    ensure_column(connection, "session", "account_id", "INTEGER")
    ensure_column(connection, "pending_login", "workspace_id", "INTEGER NOT NULL DEFAULT 1")
    connection.executescript(
        """
        CREATE INDEX IF NOT EXISTS connection_workspace_active ON connection(workspace_id, active, id);
        CREATE INDEX IF NOT EXISTS post_workspace_publish ON post(workspace_id, publish_at);
        CREATE INDEX IF NOT EXISTS media_file_workspace ON media_file(workspace_id, name);
        CREATE INDEX IF NOT EXISTS comment_reply_workspace ON comment_reply(workspace_id, comment_id);
        CREATE INDEX IF NOT EXISTS comment_like_workspace ON comment_like(workspace_id, comment_id);
        CREATE INDEX IF NOT EXISTS workspace_member_user ON workspace_member(user_id, workspace_id);
        CREATE INDEX IF NOT EXISTS workspace_member_workspace ON workspace_member(workspace_id, role);
        """
    )
    # Existing users keep access; the first existing user owns the bootstrap
    # workspace and the rest become viewers until an owner changes the role.
    users = list(connection.execute("SELECT id FROM user ORDER BY id"))
    for index, row in enumerate(users):
        user_id = row[0] if not isinstance(row, sqlite3.Row) else row["id"]
        role = "owner" if index == 0 else "viewer"
        connection.execute(
            """
            INSERT OR IGNORE INTO workspace_member
                (workspace_id, user_id, role, created_at, updated_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            (user_id, role, moment, moment),
        )
    connection.commit()


def _apply_schema_v6(connection):
    """Sensitive-action audit log."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER,
            user_id INTEGER,
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS audit_log_workspace ON audit_log(workspace_id, created_at);
        CREATE INDEX IF NOT EXISTS audit_log_user ON audit_log(user_id, created_at);
        """
    )
    connection.commit()


def _apply_schema_v7(connection):
    """Durable background jobs with leases and deduplication."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS job (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            kind TEXT NOT NULL,
            dedupe_key TEXT UNIQUE,
            payload_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'queued',
            run_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            lease_owner TEXT NOT NULL DEFAULT '',
            lease_until TEXT,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS job_status_run ON job(status, run_at);
        CREATE INDEX IF NOT EXISTS job_workspace ON job(workspace_id, status);
        """
    )
    connection.commit()


def _apply_schema_v8(connection):
    """Publishing attempt ledger for idempotency and crash recovery."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS delivery_attempt (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            post_id INTEGER NOT NULL,
            network TEXT NOT NULL,
            phase TEXT NOT NULL,
            remote_id TEXT,
            container_id TEXT,
            error TEXT,
            error_kind TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS delivery_attempt_lookup
            ON delivery_attempt(post_id, network, id);
        CREATE INDEX IF NOT EXISTS delivery_attempt_workspace
            ON delivery_attempt(workspace_id, created_at);
        """
    )
    connection.commit()


def _apply_schema_v9(connection):
    """Media library metadata and search indexes."""
    ensure_column(connection, "media_file", "kind", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "media_file", "size", "INTEGER")
    ensure_column(connection, "media_file", "sha256", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "media_file", "tags", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "media_file", "created_at", "TEXT NOT NULL DEFAULT ''")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS media_file_workspace_created "
        "ON media_file(workspace_id, created_at, name)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS media_file_workspace_sha "
        "ON media_file(workspace_id, sha256)"
    )
    connection.commit()


def _apply_schema_v10(connection):
    """Media dimensions and duration for bulk import review."""
    ensure_column(connection, "media_file", "width", "INTEGER")
    ensure_column(connection, "media_file", "height", "INTEGER")
    ensure_column(connection, "media_file", "duration_ms", "INTEGER")
    connection.commit()


def _apply_schema_v11(connection):
    """Per-destination content variants."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS post_variant (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            post_id INTEGER NOT NULL,
            network TEXT NOT NULL,
            caption TEXT,
            hook TEXT,
            media_path TEXT,
            media_kind TEXT,
            public_image_url TEXT,
            settings_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(post_id, network)
        );
        CREATE INDEX IF NOT EXISTS post_variant_post ON post_variant(post_id, network);
        CREATE INDEX IF NOT EXISTS post_variant_workspace ON post_variant(workspace_id, updated_at);
        """
    )
    connection.commit()


def _apply_schema_v12(connection):
    """Draft approval history."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS post_approval (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            post_id INTEGER NOT NULL,
            version INTEGER NOT NULL,
            status TEXT NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            fingerprint TEXT NOT NULL DEFAULT '',
            actor_id INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS post_approval_post ON post_approval(post_id, id);
        CREATE INDEX IF NOT EXISTS post_approval_workspace
            ON post_approval(workspace_id, status, id);
        """
    )
    connection.commit()


def _apply_schema_v13(connection):
    """Workspace campaigns and post labels."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS campaign (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '#7C6CF0',
            start_date TEXT NOT NULL DEFAULT '',
            end_date TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS campaign_workspace ON campaign(workspace_id, name);
        """
    )
    ensure_column(connection, "post", "campaign_id", "INTEGER")
    connection.execute("CREATE INDEX IF NOT EXISTS post_campaign ON post(campaign_id, publish_at)")
    connection.commit()


def _apply_schema_v14(connection):
    """Account scope for campaigns and approval rows."""
    ensure_column(connection, "campaign", "account_id", "INTEGER")
    ensure_column(connection, "post_approval", "account_id", "INTEGER")
    connection.execute("CREATE INDEX IF NOT EXISTS campaign_account ON campaign(account_id, name)")
    connection.execute("CREATE INDEX IF NOT EXISTS post_approval_account ON post_approval(account_id, id)")
    connection.commit()


def _apply_schema_v15(connection):
    """Ordered clip segments for a draft."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS post_clip (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            account_id INTEGER NOT NULL DEFAULT 1,
            post_id INTEGER NOT NULL,
            source_name TEXT NOT NULL,
            start_ms INTEGER NOT NULL DEFAULT 0,
            end_ms INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS post_clip_post ON post_clip(post_id, position, id);
        CREATE INDEX IF NOT EXISTS post_clip_account ON post_clip(account_id, created_at);
        """
    )
    connection.commit()


def _apply_schema_v16(connection):
    """Timed subtitle rows for a draft."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS post_subtitle (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            account_id INTEGER NOT NULL DEFAULT 1,
            post_id INTEGER NOT NULL,
            start_ms INTEGER NOT NULL DEFAULT 0,
            end_ms INTEGER NOT NULL DEFAULT 0,
            text TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS post_subtitle_post ON post_subtitle(post_id, position, id);
        CREATE INDEX IF NOT EXISTS post_subtitle_account ON post_subtitle(account_id, created_at);
        """
    )
    connection.commit()


def _apply_schema_v17(connection):
    """Per-Page brand profile and voice."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS brand_profile (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            account_id INTEGER NOT NULL DEFAULT 1,
            brand_name TEXT NOT NULL DEFAULT '',
            industry TEXT NOT NULL DEFAULT '',
            audience TEXT NOT NULL DEFAULT '',
            personality TEXT NOT NULL DEFAULT '',
            tone TEXT NOT NULL DEFAULT '',
            languages TEXT NOT NULL DEFAULT '',
            avoid_words TEXT NOT NULL DEFAULT '',
            cta TEXT NOT NULL DEFAULT '',
            hashtags TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(workspace_id, account_id)
        );
        """
    )
    connection.commit()


def _apply_schema_v18(connection):
    """Per-Page brand knowledge sources."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS brand_source (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            account_id INTEGER NOT NULL DEFAULT 1,
            title TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'note',
            filename TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            chars INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS brand_source_scope ON brand_source(workspace_id, account_id, updated_at);
        """
    )
    connection.commit()


def _apply_schema_v19(connection):
    """Link a repurposed draft back to its source."""
    ensure_column(connection, "post", "repurpose_kind", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "repurpose_post_id", "INTEGER")
    ensure_column(connection, "post", "repurpose_label", "TEXT NOT NULL DEFAULT ''")
    connection.commit()


def _apply_schema_v20(connection):
    """Workspace subscription plan. Existing content is never removed."""
    ensure_column(connection, "workspace", "plan", "TEXT NOT NULL DEFAULT 'free'")
    # Existing workspaces are grandfathered so a plan upgrade never blocks work
    # that was already inside the app. New workspaces start on Free.
    connection.execute("UPDATE workspace SET plan = 'agency' WHERE plan = 'free'")
    connection.commit()


def _apply_schema_v21(connection):
    """Human-reviewed AI reply suggestions for held comments."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS comment_suggestion (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            account_id INTEGER NOT NULL DEFAULT 1,
            comment_id TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            sentiment TEXT NOT NULL DEFAULT 'neutral',
            sensitive INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(workspace_id, account_id, comment_id)
        );
        CREATE INDEX IF NOT EXISTS comment_suggestion_scope ON comment_suggestion(workspace_id, account_id, updated_at);
        """
    )
    connection.commit()


def _apply_schema_v23(connection):
    """Analytics depth: reel length, plays and replays on stored post stats."""
    ensure_column(connection, "post_stat", "duration_ms", "INTEGER")
    ensure_column(connection, "post_stat", "plays", "INTEGER")
    ensure_column(connection, "post_stat", "replays", "INTEGER")
    connection.commit()


def _apply_schema_v22(connection):
    """Quality-check verdicts and their reports. Reels that fail QC are held."""
    ensure_column(connection, "post", "qc_state", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "post", "source_media", "TEXT NOT NULL DEFAULT ''")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS qc_report (
            id INTEGER PRIMARY KEY,
            workspace_id INTEGER NOT NULL DEFAULT 1,
            account_id INTEGER NOT NULL DEFAULT 1,
            post_id INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            model TEXT NOT NULL DEFAULT '',
            prompt_version TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS qc_report_post ON qc_report(post_id, created_at);
        """
    )
    connection.commit()


def schema_version(connection):
    """Highest applied migration, or 0 for an uninitialised database."""
    row = connection.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
    ).fetchone()
    return int(row[0] or 0) if row else 0


def migrate_schema(connection):
    """Apply the ordered schema migrations once and record the version.

    Version 1 is the existing schema, kept idempotent so a database created by
    an older copy of the app can be adopted in place. It also includes the
    existing media ownership backfill for posts that have a media path but no
    media_file row. Later tickets add new numbered migrations here instead of
    extending the CREATE TABLE block.
    """
    if connection.row_factory is None:
        connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    current = schema_version(connection)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"The database schema is version {current}; this app supports {SCHEMA_VERSION}."
        )
    if current < 1:
        _apply_schema_v1(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (1, ?)",
            (_now_iso(),),
        )
        current = 1
    if current < 2:
        _apply_schema_v2(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (2, ?)",
            (_now_iso(),),
        )
        current = 2
    if current < 3:
        _apply_schema_v3(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (3, ?)",
            (_now_iso(),),
        )
        current = 3
    if current < 4:
        _apply_schema_v4(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (4, ?)",
            (_now_iso(),),
        )
        current = 4
    if current < 5:
        _apply_schema_v5(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (5, ?)",
            (_now_iso(),),
        )
        current = 5
    if current < 6:
        _apply_schema_v6(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (6, ?)",
            (_now_iso(),),
        )
        current = 6
    if current < 7:
        _apply_schema_v7(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (7, ?)",
            (_now_iso(),),
        )
        current = 7
    if current < 8:
        _apply_schema_v8(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (8, ?)",
            (_now_iso(),),
        )
        current = 8
    if current < 9:
        _apply_schema_v9(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (9, ?)",
            (_now_iso(),),
        )
        current = 9
    if current < 10:
        _apply_schema_v10(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (10, ?)",
            (_now_iso(),),
        )
        current = 10
    if current < 11:
        _apply_schema_v11(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (11, ?)",
            (_now_iso(),),
        )
        current = 11
    if current < 12:
        _apply_schema_v12(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (12, ?)",
            (_now_iso(),),
        )
        current = 12
    if current < 13:
        _apply_schema_v13(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (13, ?)",
            (_now_iso(),),
        )
        current = 13
    if current < 14:
        _apply_schema_v14(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (14, ?)",
            (_now_iso(),),
        )
        current = 14
    if current < 15:
        _apply_schema_v15(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (15, ?)",
            (_now_iso(),),
        )
        current = 15
    if current < 16:
        _apply_schema_v16(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (16, ?)",
            (_now_iso(),),
        )
        current = 16
    if current < 17:
        _apply_schema_v17(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (17, ?)",
            (_now_iso(),),
        )
        current = 17
    if current < 18:
        _apply_schema_v18(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (18, ?)",
            (_now_iso(),),
        )
        current = 18
    if current < 19:
        _apply_schema_v19(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (19, ?)",
            (_now_iso(),),
        )
        current = 19
    if current < 20:
        _apply_schema_v20(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (20, ?)",
            (_now_iso(),),
        )
        current = 20
    if current < 21:
        _apply_schema_v21(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (21, ?)",
            (_now_iso(),),
        )
        current = 21
    if current < 22:
        _apply_schema_v22(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (22, ?)",
            (_now_iso(),),
        )
        current = 22
    if current < 23:
        _apply_schema_v23(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (23, ?)",
            (_now_iso(),),
        )
        current = 23
    connection.execute(f"PRAGMA user_version = {int(current)}")
    connection.commit()
    return current


def _connect_sqlite(path):
    """Open a WAL SQLite connection and migrate it when needed."""
    target = str(path)
    connection = sqlite3.connect(target, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=5000")
    if target == ":memory:":
        migrate_schema(connection)
        return connection
    key = str(Path(target).resolve())
    try:
        empty = Path(target).stat().st_size == 0
    except OSError:
        empty = True
    if empty or key not in _SCHEMA_READY:
        with _DB_LOCK:
            try:
                empty = Path(target).stat().st_size == 0
            except OSError:
                empty = True
            if empty or key not in _SCHEMA_READY:
                migrate_schema(connection)
                _SCHEMA_READY.add(key)
    return connection


def connect(path):
    """Open the configured backend. Tests and the live app default to SQLite."""
    if is_postgres():
        return connect_postgres(_POSTGRES_URL)
    return _connect_sqlite(path)
