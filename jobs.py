"""Small durable job queue with leases, retries, and deduplication.

The existing post/delivery queue remains the publishing queue. This module is
for background work that must survive a process restart: analytics refreshes,
and later prepare/recheck/comment passes.
"""

import json
import secrets
import time
from datetime import datetime, timedelta, timezone

QUEUED = "queued"
RUNNING = "running"
FAILED = "failed"
DONE = "done"
CANCELLED = "cancelled"
ACTIVE = (QUEUED, RUNNING)
LEASE_SECONDS = 600
RETRY_DELAYS = (10, 30, 120, 300)
OWNER = secrets.token_hex(8)


def _now(value=None):
    if value is not None:
        return value
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(value):
    return value.replace(microsecond=0).isoformat()


def _payload(text):
    try:
        value = json.loads(text or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def enqueue(db, workspace_id, kind, payload=None, dedupe_key=None, run_at=None, max_attempts=3):
    moment = _iso(_now(run_at))
    now = _iso(_now())
    key = str(dedupe_key).strip() if dedupe_key else None
    if key:
        existing = db.execute("SELECT id FROM job WHERE dedupe_key = ?", (key,)).fetchone()
        if existing is not None:
            return existing["id"]
    cursor = db.execute(
        """
        INSERT INTO job (
            workspace_id, kind, dedupe_key, payload_json, status, run_at,
            attempts, max_attempts, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'queued', ?, 0, ?, ?, ?)
        """,
        (
            int(workspace_id or 1), str(kind or ""), key,
            json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")),
            moment, max(1, int(max_attempts or 1)), now, now,
        ),
    )
    db.commit()
    return cursor.lastrowid


def claim(db, owner=None, limit=1, now=None):
    owner = owner or OWNER
    moment = _now(now)
    lease = _iso(moment + timedelta(seconds=LEASE_SECONDS))
    recover(db, now=moment)
    rows = db.execute(
        """
        SELECT id, workspace_id, kind, payload_json, attempts, max_attempts
        FROM job WHERE status = 'queued' AND run_at <= ?
        ORDER BY CASE WHEN kind = 'publish_due' THEN 0 ELSE 1 END, run_at, id
        LIMIT ?
        """,
        (_iso(moment), max(1, int(limit or 1))),
    ).fetchall()
    claimed = []
    for row in rows:
        cursor = db.execute(
            """
            UPDATE job SET status = 'running', lease_owner = ?, lease_until = ?,
                attempts = attempts + 1, updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (owner, lease, _iso(moment), row["id"]),
        )
        if cursor.rowcount == 1:
            item = dict(row)
            item["payload"] = _payload(item.pop("payload_json"))
            item["owner"] = owner
            claimed.append(item)
    db.commit()
    return claimed


def complete(db, job_id, owner=None):
    if owner is None:
        db.execute(
            """
            UPDATE job SET status = 'done', lease_owner = '', lease_until = NULL,
                completed_at = ?, updated_at = ?
            WHERE id = ? AND status = 'running'
            """,
            (_iso(_now()), _iso(_now()), int(job_id)),
        )
    else:
        db.execute(
            """
            UPDATE job SET status = 'done', lease_owner = '', lease_until = NULL,
                completed_at = ?, updated_at = ?
            WHERE id = ? AND status = 'running' AND lease_owner = ?
            """,
            (_iso(_now()), _iso(_now()), int(job_id), owner),
        )
    db.commit()


def fail(db, job_id, owner=None, error="", retry=True, now=None):
    if owner is None:
        row = db.execute(
            "SELECT attempts, max_attempts FROM job WHERE id = ? AND status = 'running'",
            (int(job_id),),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT attempts, max_attempts FROM job WHERE id = ? AND status = 'running' "
            "AND lease_owner = ?",
            (int(job_id), owner),
        ).fetchone()
    if row is None:
        return False
    attempts = int(row["attempts"] or 0)
    maximum = int(row["max_attempts"] or 1)
    moment = _now(now)
    if retry and attempts < maximum:
        delay = RETRY_DELAYS[min(max(attempts - 1, 0), len(RETRY_DELAYS) - 1)]
        db.execute(
            """
            UPDATE job SET status = 'queued', run_at = ?, lease_owner = '',
                lease_until = NULL, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (_iso(moment + timedelta(seconds=delay)), str(error or "")[:500], _iso(moment), int(job_id)),
        )
    else:
        db.execute(
            """
            UPDATE job SET status = 'failed', lease_owner = '', lease_until = NULL,
                last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (str(error or "")[:500], _iso(moment), int(job_id)),
        )
    db.commit()
    return True


def recover(db, now=None):
    moment = _now(now)
    db.execute(
        """
        UPDATE job SET status = 'failed', lease_owner = '', lease_until = NULL,
            last_error = 'Lease expired', updated_at = ?
        WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until <= ?
          AND attempts >= max_attempts
        """,
        (_iso(moment), _iso(moment)),
    )
    db.execute(
        """
        UPDATE job SET status = 'queued', lease_owner = '', lease_until = NULL,
            run_at = ?, updated_at = ?
        WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until <= ?
          AND attempts < max_attempts
        """,
        (_iso(moment), _iso(moment), _iso(moment)),
    )
    db.commit()


def run_once(db, handlers, owner=None, limit=1, now=None, scrubber=None):
    """Claim and execute up to limit jobs. Returns the number attempted."""
    owner = owner or OWNER
    count = 0
    for job in claim(db, owner=owner, limit=limit, now=now):
        handler = handlers.get(job["kind"])
        if handler is None:
            fail(db, job["id"], owner, f"No handler for {job['kind']}", retry=False)
            count += 1
            continue
        try:
            handler(db, job)
        except Exception as error:
            message = scrubber(error) if scrubber else str(error)
            fail(db, job["id"], owner, message, retry=True)
        else:
            complete(db, job["id"], owner)
        count += 1
    return count
