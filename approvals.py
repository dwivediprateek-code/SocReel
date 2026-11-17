"""Draft approval workflow.

Approval is optional until a draft is submitted. Existing queued posts and
unsubmitted drafts keep the old queue path. A pending, rejected, or
changes-requested draft cannot be queued. A material edit clears an in-flight
or approved decision and requires a new submission.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
CHANGES = "changes_requested"
INVALIDATED = "invalidated"
DECISIONS = {APPROVED, REJECTED, CHANGES}
BLOCKING = {PENDING, REJECTED, CHANGES, INVALIDATED}


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _text(value):
    return "" if value is None else str(value)


def fingerprint(db, post_id):
    """Stable hash of the content an approver is accepting."""
    row = db.execute(
        """
        SELECT caption, hook, media_path, media_kind, public_image_url,
               networks, cover_ms, tags
        FROM post WHERE id = ?
        """,
        (int(post_id),),
    ).fetchone()
    if row is None:
        return ""
    variants = []
    for item in db.execute(
        """
        SELECT network, caption, hook, media_path, media_kind, public_image_url
        FROM post_variant WHERE post_id = ? ORDER BY network
        """,
        (int(post_id),),
    ):
        variants.append({
            "network": _text(item["network"]),
            "caption": _text(item["caption"]),
            "hook": _text(item["hook"]),
            "media_path": _text(item["media_path"]),
            "media_kind": _text(item["media_kind"]),
            "public_image_url": _text(item["public_image_url"]),
        })
    payload = {
        "caption": _text(row["caption"]),
        "hook": _text(row["hook"]),
        "media_path": _text(row["media_path"]),
        "media_kind": _text(row["media_kind"]),
        "public_image_url": _text(row["public_image_url"]),
        "networks": _text(row["networks"]),
        "cover_ms": _text(row["cover_ms"]),
        "tags": _text(row["tags"]),
        "variants": variants,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def latest(db, post_id):
    return db.execute(
        "SELECT * FROM post_approval WHERE post_id = ? ORDER BY id DESC LIMIT 1",
        (int(post_id),),
    ).fetchone()


def history(db, post_id, limit=30):
    return db.execute(
        """
        SELECT * FROM post_approval
        WHERE post_id = ? ORDER BY id DESC LIMIT ?
        """,
        (int(post_id), max(1, int(limit or 30))),
    ).fetchall()


def workspace_queue(db, workspace_id, status=PENDING, limit=100, account_id=None):
    sql = """
        SELECT post_approval.*, post.caption, post.hook, post.status AS post_status,
               post.publish_at, post.account_id
        FROM post_approval
        JOIN post ON post.id = post_approval.post_id
        WHERE post_approval.workspace_id = ?
    """
    values = [int(workspace_id)]
    if account_id is not None:
        sql += " AND post.account_id = ?"
        values.append(int(account_id))
    sql += """
          AND post_approval.id = (
              SELECT MAX(newer.id) FROM post_approval newer
              WHERE newer.post_id = post_approval.post_id
          )
          AND (? = '' OR post_approval.status = ?)
        ORDER BY post_approval.id DESC
        LIMIT ?
    """
    values.extend([status or "", status or "", max(1, int(limit or 100))])
    return db.execute(sql, tuple(values)).fetchall()


def queue_block(db, post_id):
    """Why this draft cannot be queued, or None when the old path still applies."""
    row = latest(db, post_id)
    if row is None:
        return None
    status = row["status"]
    if status == APPROVED:
        if row["fingerprint"] != fingerprint(db, post_id):
            return "The approved version was edited. Submit it for approval again."
        return None
    if status == PENDING:
        return "This draft is waiting for approval."
    if status == REJECTED:
        return "Approval was rejected. Submit a new version before queueing."
    if status == CHANGES:
        return "Changes were requested. Submit a new version before queueing."
    if status == INVALIDATED:
        return "An edit cleared the approval. Submit it again before queueing."
    return None


def _insert(db, post, status, comment, actor_id, version, digest):
    moment = _now()
    cursor = db.execute(
        """
        INSERT INTO post_approval (
            workspace_id, account_id, post_id, version, status, comment, fingerprint,
            actor_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(post["workspace_id"] or 1), int(post["account_id"] or 1),
            int(post["id"]), int(version), status, str(comment or "")[:500], digest,
            int(actor_id) if actor_id else None, moment,
        ),
    )
    db.commit()
    return cursor.lastrowid


def submit(db, post_id, actor_id, comment=""):
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft":
        raise ValueError("Only a draft can be submitted for approval.")
    current = latest(db, post_id)
    if current is not None and current["status"] == PENDING:
        raise ValueError("This draft is already waiting for approval.")
    digest = fingerprint(db, post_id)
    if current is not None and current["status"] == APPROVED and current["fingerprint"] == digest:
        raise ValueError("This version is already approved.")
    version = int(current["version"] or 0) + 1 if current is not None else 1
    return _insert(db, post, PENDING, comment, actor_id, version, digest)


def decide(db, post_id, actor_id, actor_role, decision, comment=""):
    if actor_role not in {"owner", "admin"}:
        raise ValueError("Only an owner or admin can decide an approval.")
    decision = {"approve": APPROVED, "reject": REJECTED, "changes": CHANGES}.get(decision)
    if decision is None:
        raise ValueError("Choose approve, reject, or request changes.")
    if decision in {REJECTED, CHANGES} and not str(comment or "").strip():
        raise ValueError("Add a comment when rejecting or requesting changes.")
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None or post["status"] != "draft":
        raise ValueError("Only a draft can be approved.")
    current = latest(db, post_id)
    if current is None or current["status"] != PENDING:
        raise ValueError("There is no approval waiting for a decision.")
    if current["fingerprint"] != fingerprint(db, post_id):
        note_material_change(db, post_id, actor_id)
        raise ValueError("The draft changed while it was waiting. Submit it again.")
    return _insert(
        db, post, decision, comment, actor_id,
        int(current["version"] or 1), current["fingerprint"],
    )


def note_material_change(db, post_id, actor_id=None):
    """Clear a pending or approved decision when the accepted content changes."""
    current = latest(db, post_id)
    if current is None or current["status"] not in {PENDING, APPROVED}:
        return False
    digest = fingerprint(db, post_id)
    if not digest or digest == current["fingerprint"]:
        return False
    post = db.execute("SELECT * FROM post WHERE id = ?", (int(post_id),)).fetchone()
    if post is None:
        return False
    _insert(
        db, post, INVALIDATED, "A material edit cleared this approval.",
        actor_id, int(current["version"] or 1), digest,
    )
    return True
