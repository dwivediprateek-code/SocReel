"""Per-attempt publishing ledger.

A delivery row says what the post should do. A delivery_attempt row says what
the publisher actually did, including the dangerous window between sending a
request and recording its result.
"""

from datetime import datetime, timezone

STARTED = "started"
REMOTE_STARTED = "remote_started"
PUBLISHED = "published"
RETRYING = "retrying"
FAILED = "failed"
UNCERTAIN = "uncertain"
SUPERSEDED = "superseded"

TERMINAL = {PUBLISHED, FAILED, UNCERTAIN, SUPERSEDED}
BLOCKING = {REMOTE_STARTED, UNCERTAIN}


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def latest(db, post_id, network):
    return db.execute(
        """
        SELECT * FROM delivery_attempt
        WHERE post_id = ? AND network = ?
        ORDER BY id DESC LIMIT 1
        """,
        (int(post_id), str(network)),
    ).fetchone()


def start(db, workspace_id, post_id, network):
    moment = _now()
    cursor = db.execute(
        """
        INSERT INTO delivery_attempt
            (workspace_id, post_id, network, phase, created_at, updated_at)
        VALUES (?, ?, ?, 'started', ?, ?)
        """,
        (int(workspace_id or 1), int(post_id), str(network), moment, moment),
    )
    db.commit()
    return cursor.lastrowid


def mark_remote_started(db, attempt_id, container_id=None):
    db.execute(
        """
        UPDATE delivery_attempt
        SET phase = ?, container_id = COALESCE(?, container_id), updated_at = ?
        WHERE id = ?
        """,
        (REMOTE_STARTED, container_id, _now(), int(attempt_id)),
    )
    db.commit()


def mark_container(db, attempt_id, container_id):
    if not container_id:
        return
    db.execute(
        "UPDATE delivery_attempt SET container_id = ?, updated_at = ? WHERE id = ?",
        (str(container_id), _now(), int(attempt_id)),
    )
    db.commit()


def mark_published(db, attempt_id, remote_id=None, container_id=None):
    db.execute(
        """
        UPDATE delivery_attempt
        SET phase = ?, remote_id = COALESCE(?, remote_id),
            container_id = COALESCE(?, container_id), error = NULL,
            error_kind = '', updated_at = ?
        WHERE id = ?
        """,
        (PUBLISHED, remote_id, container_id, _now(), int(attempt_id)),
    )
    db.commit()


def mark_failed(db, attempt_id, error="", error_kind="", phase=FAILED):
    db.execute(
        """
        UPDATE delivery_attempt
        SET phase = ?, error = ?, error_kind = ?, updated_at = ?
        WHERE id = ?
        """,
        (phase, str(error or "")[:500], str(error_kind or ""), _now(), int(attempt_id)),
    )
    db.commit()


def supersede(db, post_id, network=None):
    """A manual retry deliberately accepts the risk of a new attempt."""
    if network:
        db.execute(
            """
            UPDATE delivery_attempt SET phase = ?, updated_at = ?
            WHERE post_id = ? AND network = ?
              AND phase IN ('started', 'remote_started', 'retrying', 'uncertain')
            """,
            (SUPERSEDED, _now(), int(post_id), str(network)),
        )
    else:
        db.execute(
            """
            UPDATE delivery_attempt SET phase = ?, updated_at = ?
            WHERE post_id = ?
              AND phase IN ('started', 'remote_started', 'retrying', 'uncertain')
            """,
            (SUPERSEDED, _now(), int(post_id)),
        )
    db.commit()


def blocking_attempt(db, post_id, network):
    row = latest(db, post_id, network)
    if row is not None and row["phase"] in BLOCKING:
        return row
    return None
