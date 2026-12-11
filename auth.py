"""Application authentication: users, password hashes, verification, sessions.

This module is independent of the HTTP layer. The server owns cookies,
redirects, and HTML; this module owns credential and session state.

AUTH_ENABLED is off by default so deploying this code cannot lock the current
local single-user install out of its existing pages. Set SOCREEL_AUTH=1 on a
new install (and create the first account) to require a session.
"""

import base64
import sys
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

SESSION_COOKIE = "socreeel_session"
SESSION_DAYS = 14
VERIFY_HOURS = 24
RESET_HOURS = 1
ROLES = ("owner", "admin", "editor", "analyst", "viewer")
ROLE_RANK = {"owner": 5, "admin": 4, "editor": 3, "analyst": 2, "viewer": 1}
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_LEN = 32

AUTH_ENABLED = os.environ.get("SOCREEL_AUTH", "").strip().lower() in {
    "1", "true", "on", "yes",
}
_verify_link_setting = os.environ.get("SOCREEL_VERIFY_LINK", "").strip().lower()
if _verify_link_setting:
    SHOW_VERIFY_LINK = _verify_link_setting in {"1", "true", "on", "yes"}
else:
    # Local bootstrap: no mail provider exists in this repository yet. Set
    # SOCREEL_VERIFY_LINK=0 in a deployment that has a real mailer.
    SHOW_VERIFY_LINK = AUTH_ENABLED

PUBLIC_PATHS = frozenset({
    "/login", "/register", "/verify", "/reset", "/reset/confirm", "/healthz", "/health",
})
PUBLIC_PREFIXES = ("/fonts/", "/assets/", "/media/", "/thumbs/")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def configure(values):
    """Apply .env values after the server reads its configuration file.

    A real process environment value wins over .env. This lets the documented
    .env keys work without changing how systemd starts the app.
    """
    global AUTH_ENABLED, SHOW_VERIFY_LINK
    values = values or {}
    raw = os.environ.get("SOCREEL_AUTH", values.get("SOCREEL_AUTH", ""))
    AUTH_ENABLED = str(raw or "").strip().lower() in {"1", "true", "on", "yes"}
    verify = os.environ.get("SOCREEL_VERIFY_LINK", values.get("SOCREEL_VERIFY_LINK", ""))
    verify = str(verify or "").strip().lower()
    if verify:
        SHOW_VERIFY_LINK = verify in {"1", "true", "on", "yes"}
    else:
        SHOW_VERIFY_LINK = AUTH_ENABLED


def enabled():
    return AUTH_ENABLED


def login_required(path):
    if path in PUBLIC_PATHS:
        return False
    return not any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _now_iso():
    return _now().isoformat()


def _parse_iso(value):
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def normalize_email(value):
    email = " ".join(str(value or "").split()).lower()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        raise ValueError("Enter a valid email address.")
    return email


def password_problem(password):
    text = str(password or "")
    if len(text) < 10:
        return "Use at least 10 characters for the password."
    if len(text) > 200:
        return "That password is too long."
    return ""


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password):
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
        dklen=SCRYPT_LEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password, stored):
    try:
        scheme, n, r, p, salt, digest = str(stored or "").split("$")
        if scheme != "scrypt":
            return False
        expected = hashlib.scrypt(
            str(password or "").encode(), salt=_unb64(salt), n=int(n), r=int(r),
            p=int(p), dklen=len(_unb64(digest)),
        )
        return hmac.compare_digest(expected, _unb64(digest))
    except (ValueError, TypeError, MemoryError):
        return False


def _token_hash(token):
    return hashlib.sha256(str(token or "").encode()).hexdigest()


def find_user_by_email(db, email):
    return db.execute("SELECT * FROM user WHERE email = ?", (email,)).fetchone()


def find_user_by_id(db, user_id):
    return db.execute("SELECT * FROM user WHERE id = ?", (int(user_id),)).fetchone()


def workspace_by_id(db, workspace_id):
    return db.execute("SELECT * FROM workspace WHERE id = ?", (int(workspace_id),)).fetchone()


def workspaces_for_user(db, user_id):
    return db.execute(
        """
        SELECT workspace.*, workspace_member.role
        FROM workspace_member
        JOIN workspace ON workspace.id = workspace_member.workspace_id
        WHERE workspace_member.user_id = ?
        ORDER BY workspace.id
        """,
        (int(user_id),),
    ).fetchall()


def workspace_for_user(db, user_id):
    return db.execute(
        """
        SELECT workspace.*, workspace_member.role
        FROM workspace_member
        JOIN workspace ON workspace.id = workspace_member.workspace_id
        WHERE workspace_member.user_id = ?
        ORDER BY workspace_member.id
        LIMIT 1
        """,
        (int(user_id),),
    ).fetchone()


def membership(db, workspace_id, user_id):
    return db.execute(
        "SELECT * FROM workspace_member WHERE workspace_id = ? AND user_id = ?",
        (int(workspace_id), int(user_id)),
    ).fetchone()


def workspace_members(db, workspace_id):
    return db.execute(
        """
        SELECT workspace_member.id AS membership_id, workspace_member.role,
               workspace_member.created_at AS joined_at, user.*
        FROM workspace_member
        JOIN user ON user.id = workspace_member.user_id
        WHERE workspace_member.workspace_id = ?
        ORDER BY workspace_member.id
        """,
        (int(workspace_id),),
    ).fetchall()


def create_workspace(db, name, user_id, timezone="Asia/Kolkata", language="en"):
    moment = _now_iso()
    clean = " ".join(str(name or "").split())[:80] or "Workspace"
    cursor = db.execute(
        """
        INSERT INTO workspace (name, timezone, language, settings_json, created_by, created_at, updated_at)
        VALUES (?, ?, ?, '{}', ?, ?, ?)
        """,
        (clean, str(timezone or "Asia/Kolkata")[:60], str(language or "en")[:12], int(user_id), moment, moment),
    )
    workspace_id = cursor.lastrowid
    db.execute(
        """
        INSERT INTO workspace_member (workspace_id, user_id, role, created_at, updated_at)
        VALUES (?, ?, 'owner', ?, ?)
        """,
        (workspace_id, int(user_id), moment, moment),
    )
    db.commit()
    return workspace_id


def _personal_workspace_name(email):
    local = str(email or "").split("@", 1)[0].strip() or "My"
    return (local[:60] + " workspace")[:80]


def _attach_new_user(db, user_id, email):
    boot = db.execute(
        "SELECT COUNT(*) FROM workspace_member WHERE workspace_id = 1"
    ).fetchone()[0]
    if not boot:
        now = _now_iso()
        db.execute(
            """
            INSERT OR IGNORE INTO workspace_member
                (workspace_id, user_id, role, created_at, updated_at)
            VALUES (1, ?, 'owner', ?, ?)
            """,
            (int(user_id), now, now),
        )
        db.commit()
        return 1
    return create_workspace(db, _personal_workspace_name(email), user_id)


def update_workspace(db, workspace_id, name, logo_url, timezone, language, settings_json="{}"):
    clean = " ".join(str(name or "").split())[:80]
    if not clean:
        raise ValueError("Give the workspace a name.")
    db.execute(
        """
        UPDATE workspace SET name = ?, logo_url = ?, timezone = ?, language = ?,
            settings_json = ?, updated_at = ? WHERE id = ?
        """,
        (
            clean, str(logo_url or "")[:500], str(timezone or "Asia/Kolkata")[:60],
            str(language or "en")[:12], str(settings_json or "{}")[:4000],
            _now_iso(), int(workspace_id),
        ),
    )
    db.commit()


def add_member(db, workspace_id, user_id, role, actor_role):
    role = str(role or "").strip().lower()
    if role not in ROLES:
        raise ValueError("Choose a valid role.")
    if actor_role not in {"owner", "admin"}:
        raise ValueError("Only an owner or admin can add members.")
    if role == "owner" and actor_role != "owner":
        raise ValueError("Only an owner can add another owner.")
    existing = membership(db, workspace_id, user_id)
    if existing is not None:
        raise ValueError("That person is already a member.")
    moment = _now_iso()
    db.execute(
        """
        INSERT INTO workspace_member (workspace_id, user_id, role, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (int(workspace_id), int(user_id), role, moment, moment),
    )
    db.commit()


def set_member_role(db, workspace_id, user_id, role, actor_role, actor_id=None):
    role = str(role or "").strip().lower()
    if role not in ROLES:
        raise ValueError("Choose a valid role.")
    if actor_role not in {"owner", "admin"}:
        raise ValueError("Only an owner or admin can change roles.")
    if role == "owner" and actor_role != "owner":
        raise ValueError("Only an owner can make another owner.")
    target = membership(db, workspace_id, user_id)
    if target is None:
        raise ValueError("That person is not a member.")
    if target["role"] == "owner" and actor_role != "owner":
        raise ValueError("Only an owner can change an owner.")
    if actor_id is not None and int(actor_id) == int(user_id) and role != "owner":
        if _owner_count(db, workspace_id) <= 1:
            raise ValueError("A workspace needs at least one owner.")
    if target["role"] == "owner" and role != "owner" and _owner_count(db, workspace_id) <= 1:
        raise ValueError("A workspace needs at least one owner.")
    db.execute(
        "UPDATE workspace_member SET role = ?, updated_at = ? WHERE id = ?",
        (role, _now_iso(), target["id"]),
    )
    db.commit()


def remove_member(db, workspace_id, user_id, actor_role, actor_id=None):
    if actor_role not in {"owner", "admin"}:
        raise ValueError("Only an owner or admin can remove members.")
    target = membership(db, workspace_id, user_id)
    if target is None:
        raise ValueError("That person is not a member.")
    if target["role"] == "owner" and actor_role != "owner":
        raise ValueError("Only an owner can remove an owner.")
    if target["role"] == "owner" and _owner_count(db, workspace_id) <= 1:
        raise ValueError("A workspace needs at least one owner.")
    if actor_id is not None and int(actor_id) == int(user_id) and _owner_count(db, workspace_id) <= 1:
        raise ValueError("A workspace needs at least one owner.")
    moment = _now_iso()
    db.execute("DELETE FROM workspace_member WHERE id = ?", (target["id"],))
    db.execute(
        """
        UPDATE session SET revoked_at = ?
        WHERE user_id = ? AND workspace_id = ? AND revoked_at IS NULL
        """,
        (moment, int(user_id), int(workspace_id)),
    )
    db.commit()


def _owner_count(db, workspace_id):
    return db.execute(
        "SELECT COUNT(*) FROM workspace_member WHERE workspace_id = ? AND role = 'owner'",
        (int(workspace_id),),
    ).fetchone()[0]


def required_action(path, method):
    if path == "/settings/workspaces" or path.startswith("/settings/workspaces/"):
        return "read"
    if method == "GET":
        if path == "/settings/workspace" or path.startswith("/settings/members"):
            return "manage"
        return "read"
    if path in {"/account", "/logout", "/settings/account/password",
                "/settings/account/email", "/settings/account/sessions",
                "/settings/account/delete", "/analytics/refresh"}:
        return "read"
    if path == "/approvals/decide":
        return "manage"
    if path == "/settings/workspace" or path.startswith("/settings/members"):
        return "manage"
    if path.startswith("/auth/"):
        return "manage"
    if path == "/connections":
        return "manage"
    return "content"


def role_allows(role, action):
    rank = ROLE_RANK.get(str(role or ""), 0)
    if action == "read":
        return rank >= 1
    if action in {"content", "publish"}:
        return rank >= 3
    if action == "manage":
        return rank >= 4
    if action == "owner":
        return rank >= 5
    return False


def create_user(db, email, password):
    """Create an unverified user and one verification token.

    Returns (user_id, raw_token). The caller decides how to deliver the token.
    """
    clean = normalize_email(email)
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    moment = _now_iso()
    try:
        cursor = db.execute(
            """
            INSERT INTO user (email, password_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (clean, hash_password(password), moment, moment),
        )
    except Exception as error:
        if "UNIQUE" in str(error).upper():
            raise ValueError("An account with that email already exists.") from None
        raise
    user_id = cursor.lastrowid
    _attach_new_user(db, user_id, clean)
    token = create_verification(db, user_id)
    db.commit()
    return user_id, token


def create_verification(db, user_id):
    token = secrets.token_urlsafe(32)
    moment = _now()
    db.execute(
        "UPDATE email_verification SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
        (moment.isoformat(), int(user_id)),
    )
    db.execute(
        """
        INSERT INTO email_verification (user_id, token_hash, expires_at, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            int(user_id), _token_hash(token),
            (moment + timedelta(hours=VERIFY_HOURS)).isoformat(),
            moment.isoformat(),
        ),
    )
    db.commit()
    return token


def verify_email(db, token):
    """Consume a verification token once. Returns the user row or None."""
    if not token:
        return None
    hashed = _token_hash(token)
    row = db.execute(
        """
        SELECT email_verification.id AS verification_id, user.*
        FROM email_verification
        JOIN user ON user.id = email_verification.user_id
        WHERE email_verification.token_hash = ?
          AND email_verification.used_at IS NULL
          AND email_verification.expires_at > ?
          AND user.disabled_at IS NULL
        """,
        (hashed, _now_iso()),
    ).fetchone()
    if row is None:
        return None
    moment = _now_iso()
    db.execute(
        "UPDATE email_verification SET used_at = ? WHERE id = ?",
        (moment, row["verification_id"]),
    )
    db.execute(
        "UPDATE user SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ? WHERE id = ?",
        (moment, moment, row["id"]),
    )
    db.commit()
    return find_user_by_id(db, row["id"])


def create_password_reset(db, email):
    """Create one reset token when the account exists.

    Always return None for an unknown/disabled account; the caller shows the
    same generic response so the endpoint does not disclose accounts.
    """
    try:
        clean = normalize_email(email)
    except ValueError:
        return None
    user = find_user_by_email(db, clean)
    if user is None or user["disabled_at"]:
        return None
    token = secrets.token_urlsafe(32)
    moment = _now()
    db.execute(
        "UPDATE password_reset SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
        (moment.isoformat(), user["id"]),
    )
    db.execute(
        """
        INSERT INTO password_reset (user_id, token_hash, expires_at, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            user["id"], _token_hash(token),
            (moment + timedelta(hours=RESET_HOURS)).isoformat(),
            moment.isoformat(),
        ),
    )
    db.commit()
    return token


def reset_password(db, token, new_password):
    """Consume a reset token, set a new password, and revoke every session."""
    if not token:
        return None
    problem = password_problem(new_password)
    if problem:
        raise ValueError(problem)
    row = db.execute(
        """
        SELECT password_reset.id AS reset_id, user.*
        FROM password_reset
        JOIN user ON user.id = password_reset.user_id
        WHERE password_reset.token_hash = ?
          AND password_reset.used_at IS NULL
          AND password_reset.expires_at > ?
          AND user.disabled_at IS NULL
        """,
        (_token_hash(token), _now_iso()),
    ).fetchone()
    if row is None:
        return None
    moment = _now_iso()
    db.execute(
        "UPDATE password_reset SET used_at = ? WHERE id = ?",
        (moment, row["reset_id"]),
    )
    db.execute(
        "UPDATE user SET password_hash = ?, updated_at = ? WHERE id = ?",
        (hash_password(new_password), moment, row["id"]),
    )
    db.execute(
        "UPDATE session SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (moment, row["id"]),
    )
    db.commit()
    return find_user_by_id(db, row["id"])


def authenticate(db, email, password):
    """Return (user, reason). reason is None, invalid, unverified, or disabled."""
    try:
        clean = normalize_email(email)
    except ValueError:
        return None, "invalid"
    user = find_user_by_email(db, clean)
    if user is None or not verify_password(password, user["password_hash"]):
        return None, "invalid"
    if user["disabled_at"]:
        return None, "disabled"
    if not user["email_verified_at"]:
        return None, "unverified"
    return user, None


def create_session(db, user_id, ip="", user_agent=""):
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    moment = _now()
    workspace = workspace_for_user(db, user_id)
    if workspace is None:
        user = find_user_by_id(db, user_id)
        workspace_id = create_workspace(
            db, _personal_workspace_name(user["email"] if user else ""), user_id
        )
    else:
        workspace_id = workspace["id"]
    account = db.execute(
        "SELECT id FROM connection WHERE workspace_id = ? AND COALESCE(active, 1) = 1 ORDER BY id LIMIT 1",
        (int(workspace_id),),
    ).fetchone()
    account_id = account["id"] if account else None
    db.execute(
        """
        INSERT INTO session (
            user_id, workspace_id, account_id, token_hash, csrf_token,
            created_at, expires_at, last_seen_at, ip, user_agent
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(user_id), int(workspace_id), account_id, _token_hash(token), csrf,
            moment.isoformat(), (moment + timedelta(days=SESSION_DAYS)).isoformat(),
            moment.isoformat(), str(ip or "")[:80], str(user_agent or "")[:240],
        ),
    )
    db.commit()
    return token, csrf


def session_user(db, token):
    if not token:
        return None
    hashed = _token_hash(token)
    query = """
        SELECT session.id AS session_id, session.csrf_token, session.expires_at,
               session.workspace_id, session.account_id, workspace_member.role,
               user.*
        FROM session
        JOIN user ON user.id = session.user_id
        JOIN workspace_member
          ON workspace_member.workspace_id = session.workspace_id
         AND workspace_member.user_id = user.id
        WHERE session.token_hash = ?
          AND session.revoked_at IS NULL
          AND session.expires_at > ?
          AND user.disabled_at IS NULL
          AND user.email_verified_at IS NOT NULL
    """
    row = db.execute(query, (hashed, _now_iso())).fetchone()
    if row is None:
        # A session created before workspaces existed gets its first membership.
        old = db.execute(
            """
            SELECT session.id AS session_id, session.user_id
            FROM session
            WHERE session.token_hash = ? AND session.revoked_at IS NULL
              AND session.expires_at > ?
            """,
            (hashed, _now_iso()),
        ).fetchone()
        if old is None:
            return None
        workspace = workspace_for_user(db, old["user_id"])
        if workspace is None:
            return None
        db.execute(
            "UPDATE session SET workspace_id = ? WHERE id = ?",
            (int(workspace["id"]), old["session_id"]),
        )
        db.commit()
        row = db.execute(query, (hashed, _now_iso())).fetchone()
        if row is None:
            return None
    db.execute(
        "UPDATE session SET last_seen_at = ? WHERE id = ?",
        (_now_iso(), row["session_id"]),
    )
    db.commit()
    return row


def set_session_workspace(db, token, workspace_id):
    if not token:
        return False
    hashed = _token_hash(token)
    session = db.execute(
        "SELECT id, user_id FROM session WHERE token_hash = ? AND revoked_at IS NULL",
        (hashed,),
    ).fetchone()
    if session is None or membership(db, workspace_id, session["user_id"]) is None:
        return False
    account = db.execute(
        "SELECT id FROM connection WHERE workspace_id = ? AND COALESCE(active, 1) = 1 ORDER BY id LIMIT 1",
        (int(workspace_id),),
    ).fetchone()
    db.execute(
        "UPDATE session SET workspace_id = ?, account_id = ?, last_seen_at = ? WHERE id = ?",
        (int(workspace_id), account["id"] if account else None, _now_iso(), session["id"]),
    )
    db.commit()
    return True


def set_session_account(db, token, account_id):
    if not token:
        return False
    db.execute(
        "UPDATE session SET account_id = ?, last_seen_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
        (int(account_id) if account_id is not None else None, _now_iso(), _token_hash(token)),
    )
    db.commit()
    return True


def revoke_session(db, token):
    if not token:
        return
    db.execute(
        "UPDATE session SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
        (_now_iso(), _token_hash(token)),
    )
    db.commit()


def revoke_all_sessions(db, user_id):
    db.execute(
        "UPDATE session SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (_now_iso(), int(user_id)),
    )
    db.commit()


def sessions_for_user(db, user_id):
    return db.execute(
        """
        SELECT id, created_at, expires_at, last_seen_at, revoked_at, ip, user_agent
        FROM session WHERE user_id = ? ORDER BY created_at DESC, id DESC
        """,
        (int(user_id),),
    ).fetchall()


def revoke_other_sessions(db, user_id, current_token):
    db.execute(
        """
        UPDATE session SET revoked_at = ?
        WHERE user_id = ? AND token_hash != ? AND revoked_at IS NULL
        """,
        (_now_iso(), int(user_id), _token_hash(current_token)),
    )
    db.commit()


def change_password(db, user_id, current_password, new_password):
    user = find_user_by_id(db, user_id)
    if user is None or not verify_password(current_password, user["password_hash"]):
        raise ValueError("Current password is wrong.")
    problem = password_problem(new_password)
    if problem:
        raise ValueError(problem)
    moment = _now_iso()
    db.execute(
        "UPDATE user SET password_hash = ?, updated_at = ? WHERE id = ?",
        (hash_password(new_password), moment, user["id"]),
    )
    db.execute(
        "UPDATE session SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (moment, user["id"]),
    )
    db.commit()
    return True


def change_email(db, user_id, current_password, new_email):
    user = find_user_by_id(db, user_id)
    if user is None or not verify_password(current_password, user["password_hash"]):
        raise ValueError("Current password is wrong.")
    clean = normalize_email(new_email)
    if clean == user["email"]:
        raise ValueError("That is already the account email.")
    other = find_user_by_email(db, clean)
    if other is not None and int(other["id"]) != int(user["id"]):
        raise ValueError("An account with that email already exists.")
    moment = _now_iso()
    db.execute(
        """
        UPDATE user
        SET email = ?, email_verified_at = NULL, updated_at = ?
        WHERE id = ?
        """,
        (clean, moment, user["id"]),
    )
    db.commit()
    token = create_verification(db, user["id"])
    revoke_all_sessions(db, user["id"])
    return token


def request_deletion(db, user_id, ip="", workspace_id=None):
    user = find_user_by_id(db, user_id)
    if user is None:
        return False
    if workspace_id is None:
        workspace = workspace_for_user(db, user_id)
        workspace_id = workspace["id"] if workspace else 1
    moment = _now_iso()
    if user["deletion_requested_at"] is None:
        db.execute(
            "UPDATE user SET deletion_requested_at = ?, updated_at = ? WHERE id = ?",
            (moment, moment, user["id"]),
        )
    db.execute(
        """
        INSERT INTO account_event (user_id, workspace_id, kind, detail, created_at, ip)
        VALUES (?, ?, 'deletion_requested', '', ?, ?)
        """,
        (user["id"], int(workspace_id), moment, str(ip or "")[:80]),
    )
    db.execute(
        "UPDATE session SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (moment, user["id"]),
    )
    db.commit()
    return True


def session_cookie(token, max_age=SESSION_DAYS * 24 * 60 * 60):
    return (
        f"{SESSION_COOKIE}={token}; HttpOnly; Secure; SameSite=Lax; "
        f"Path=/; Max-Age={int(max_age)}"
    )


def clear_session_cookie():
    return (
        f"{SESSION_COOKIE}=; HttpOnly; Secure; SameSite=Lax; "
        "Path=/; Max-Age=0"
    )


def safe_next(value):
    text = str(value or "").strip()
    if not text.startswith("/") or text.startswith("//"):
        return "/"
    parsed = urlparse(text)
    if parsed.scheme or parsed.netloc:
        return "/"
    return text


def login_url(next_path="/"):
    target = safe_next(next_path)
    return "/login?next=" + quote(target, safe="/?=&")


def _host_port(value):
    try:
        parsed = urlparse("//" + str(value or "").strip())
        return (parsed.hostname or "").casefold(), parsed.port
    except ValueError:
        return "", None


def origin_ok(origin, referer, host, sec_fetch_site=""):
    """A state-changing browser request should come from this same origin.

    Sec-Fetch-Site is the strongest signal when the browser sends it. Otherwise
    Origin/Referer must name the same host. A missing port is tolerated because
    a local reverse proxy or HTTPS upgrade can rewrite Host without changing the
    public origin; different explicit ports are still refused.
    """
    fetch_site = str(sec_fetch_site or "").strip().lower()
    if fetch_site in {"same-origin", "none"}:
        return True
    if fetch_site == "cross-site" and not (origin or referer):
        return False
    candidate = str(origin or referer or "").strip()
    if not candidate:
        return True
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"}:
        return False
    origin_host, origin_port = _host_port(parsed.netloc)
    host_name, host_port = _host_port(host)
    if not origin_host or not host_name or origin_host != host_name:
        return False
    if origin_port is not None and host_port is not None and origin_port != host_port:
        return False
    return True


def verification_url(base_url, token):
    return str(base_url or "").rstrip("/") + "/verify?token=" + quote(str(token or ""), safe="")


def reset_url(base_url, token):
    return str(base_url or "").rstrip("/") + "/reset/confirm?token=" + quote(str(token or ""), safe="")


class Throttle:
    """Small in-process limiter. It resets when the process restarts."""

    def __init__(self):
        self._lock = threading.Lock()
        self._hits = {}

    def allow(self, key, limit, window_seconds):
        now = time.monotonic()
        cutoff = now - float(window_seconds)
        with self._lock:
            hits = [moment for moment in self._hits.get(key, []) if moment > cutoff]
            if len(hits) >= int(limit):
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True

    def reset(self):
        with self._lock:
            self._hits.clear()


THROTTLE = Throttle()


def audit(db, workspace_id, user_id, action, target="", detail="", ip=""):
    """Best-effort sensitive-action record. Never break the action on audit."""
    try:
        db.execute(
            """
            INSERT INTO audit_log
                (workspace_id, user_id, action, target, detail, ip, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(workspace_id) if workspace_id is not None else None,
                int(user_id) if user_id is not None else None,
                str(action or "")[:80],
                str(target or "")[:200],
                str(detail or "")[:400],
                str(ip or "")[:80],
                _now_iso(),
            ),
        )
        db.commit()
    except Exception as error:
        print("audit:", error, file=sys.stderr)
