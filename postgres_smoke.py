#!/usr/bin/env python3
"""Runtime smoke test against a PostgreSQL database.

Not part of the SQLite unit suite. Run it with SOCREEL_DATABASE_URL set:

    SOCREEL_DATABASE_URL=postgresql://... SOCREEL_AUTH=0 \
        python3 postgres_smoke.py

It uses the real server functions and renderers, so SQLite-only SQL fails here
before the live cutover. It writes a few throwaway rows; use a rehearsal
database, never the live one.
"""

from __future__ import annotations

import os
import secrets
import sys

if not os.environ.get("SOCREEL_DATABASE_URL"):
    raise SystemExit("Set SOCREEL_DATABASE_URL to a rehearsal PostgreSQL database.")
if not os.environ["SOCREEL_DATABASE_URL"].rstrip("/").endswith("_rehearsal") and os.environ.get("SOCREEL_ALLOW_LIVE_SMOKE") != "1":
    raise SystemExit("Refusing to run a write-capable staging check against a non-rehearsal database. Use a database ending in _rehearsal.")

import server
import auth
import capabilities
import database
import jobs
import attempts
from unittest.mock import patch


def check(name, fn):
    try:
        value = fn()
    except Exception as error:
        print(f"FAIL {name}: {type(error).__name__}: {error}")
        raise
    print(f"ok   {name}")
    return value


def main():
    db = server.connect_db()
    try:
        check("schema version", lambda: database.schema_version(db))
        check("accounts", lambda: len(server.list_accounts(db, active_only=False)))
        rows = check("posts", lambda: server.list_posts(db, None))
        groups = check("post groups", lambda: server.unique_posts(rows))
        accounts = [dict(row) for row in server.list_accounts(db, active_only=False)]
        creator, opened = server.resolve_creator(db)
        check("render home", lambda: server.render_home(creator or {}, None, None, overview=None))
        check("render schedule", lambda: server.render_schedule(rows))
        check("render queue", lambda: server.render_queue(groups, accounts, {}))
        check("render library", lambda: server.render_library(server.library_assets(db, 1)))
        check("health", lambda: server.health_payload())
        check("activity", lambda: server.audit_entries(db, 1, limit=3))

        account_id = accounts[0]["id"] if accounts else 1
        post_id = check(
            "insert post",
            lambda: server.insert_post(
                db, "PostgreSQL smoke", "video.mp4", "video", None,
                ["facebook", "instagram"], "2099-01-01T00:00:00+00:00",
                account_id=account_id,
            ),
        )
        check("delivery rows", lambda: db.execute(
            "SELECT network, status FROM delivery WHERE post_id = ?", (post_id,)
        ).fetchall())
        check("cancel one network", lambda: server.cancel_delivery(db, post_id, "facebook"))
        check("retry/cancel state", lambda: server.sync_post_status(db, post_id))
        check("audit write", lambda: auth.audit(db, 1, None, "smoke", str(post_id), "", ""))
        check("attempt start", lambda: attempts.start(db, 1, post_id, "instagram"))
        check("remember media", lambda: server.remember_media(
            db, "dddddddddddddddd.mp4", account_id, kind="video", size=1,
            sha256="smoke", tags="smoke", width=1080, height=1920, duration_ms=12000,
        ))
        check("media row", lambda: db.execute(
            "SELECT name, width, height, duration_ms FROM media_file WHERE name = ?",
            ("dddddddddddddddd.mp4",),
        ).fetchone())

        job_id = check("enqueue job", lambda: jobs.enqueue(
            db, 1, "smoke_job", {"value": 1}, dedupe_key="smoke:postgres",
        ))
        ran = check("run job", lambda: jobs.run_once(
            db, {"smoke_job": lambda connection, job: None},
            owner="smoke", limit=1,
        ))
        check("job row", lambda: db.execute(
            "SELECT status FROM job WHERE id = ?", (job_id,),
        ).fetchone())

        settings = check("settings read", lambda: server.read_setting(db, "slots", account_id))
        check("settings write", lambda: server.write_setting(db, "smoke_setting", "1", account_id))
        check("settings read back", lambda: server.read_setting(db, "smoke_setting", account_id))
        check("media reconciliation", lambda: server.reconcile_media(db, delete_orphan_thumbs=False))
        check("progress payload", lambda: server.planner_progress_payload(db))
        check("updates version", lambda: server.updates_version(db))
        check("capability registry", lambda: capabilities.reasons("instagram", "video"))

        # Edits, duplicate, move, and delete.
        check("update post", lambda: server.update_saved_post(
            db, post_id, "PostgreSQL smoke edited", "video.mp4", "video", None,
            ["facebook", "instagram"], "2099-01-02T00:00:00+00:00", "smoke", "draft",
            hook="Edited",
        ))
        check("move post", lambda: server.move_post(db, post_id, "2099-02-03", account_id))
        duplicate = check("duplicate post", lambda: server.duplicate_post(db, post_id))
        check("delete duplicate", lambda: server.delete_drafts(db, [duplicate]))

        # Auth, workspace, and session paths.
        email = f"smoke-{secrets.token_hex(6)}@example.com"
        user_id, token = check("create user", lambda: auth.create_user(db, email, "correct horse"))
        check("verify email", lambda: auth.verify_email(db, token))
        user, reason = check("authenticate", lambda: auth.authenticate(db, email, "correct horse"))
        session_token, _csrf = check("create session", lambda: auth.create_session(db, user_id))
        check("session user", lambda: auth.session_user(db, session_token))
        check("workspaces for user", lambda: auth.workspaces_for_user(db, user_id))
        second_email = f"smoke-{secrets.token_hex(6)}@example.com"
        second_id, second_token = check("create second user", lambda: auth.create_user(db, second_email, "correct horse"))
        check("verify second user", lambda: auth.verify_email(db, second_token))
        workspace_id = check("create workspace", lambda: auth.create_workspace(db, "Smoke Studio", user_id))
        check("add member", lambda: auth.add_member(db, workspace_id, second_id, "editor", "owner"))
        check("set role", lambda: auth.set_member_role(db, workspace_id, second_id, "viewer", "owner"))
        check("remove member", lambda: auth.remove_member(db, workspace_id, second_id, "owner"))
        check("workspace members", lambda: auth.workspace_members(db, workspace_id))

        # Analytics snapshot and page paths.
        payload = {
            "facebook": {
                "followers": 10, "views": 20, "interactions": 3, "reach": 30,
                "posts": [{"id": "smoke-fb-post", "caption": "Smoke", "views": 5, "likes": 2}],
            },
            "instagram": {
                "followers": 11, "views": 21, "interactions": 4, "reach": 31,
                "posts": [{"id": "smoke-ig-post", "caption": "Smoke", "views": 6, "likes": 3}],
            },
        }
        check("store analytics", lambda: server.store_analytics(db, payload, account_id))
        snapshot = check("load snapshot", lambda: db.execute(
            "SELECT payload_json, fetched_at FROM metric_snapshot WHERE id = ?", (account_id,)
        ).fetchone())
        check("render analytics", lambda: server.render_home(creator or {}, snapshot, None, overview=None))
        check("set prepare status", lambda: server.set_prepare_status(db, {"stage": "done"}, account_id))
        check("load prepare status", lambda: server.load_prepare_status(db, account_id))
        check("comment targets", lambda: server.comment_targets(db, account_id))
        check("state write", lambda: server.state_set(db, "smoke_state", "1"))
        check("state read", lambda: server.state_get(db, "smoke_state"))
        old_post = check("insert overdue post", lambda: server.insert_post(
            db, "PostgreSQL overdue", None, None, None, ["facebook"],
            "2020-01-01T00:00:00+00:00", status="queued", account_id=account_id,
        ))
        check("catch up overdue", lambda: server.catch_up_overdue(db, minutes=5))
        check("overdue marked failed", lambda: db.execute(
            "SELECT status FROM post WHERE id = ?", (old_post,)
        ).fetchone()["status"])
        check("retry overdue", lambda: server.retry_post(db, old_post, "facebook"))
        publish_post = check("insert publish post", lambda: server.insert_post(
            db, "PostgreSQL publish", "video.mp4", "video", None,
            ["facebook", "instagram"], "2099-01-01T00:00:00+00:00",
            status="queued", account_id=account_id,
        ))
        with patch("server.publish_facebook", return_value="fb-remote"), patch(
            "server.publish_instagram", return_value=("ig-remote", "ig-container")
        ):
            check("publish claimed", lambda: server.publish_claimed(db, publish_post))
        check("published deliveries", lambda: db.execute(
            "SELECT network, status, remote_id FROM delivery WHERE post_id = ? ORDER BY network",
            (publish_post,),
        ).fetchall())
        check("published attempts", lambda: db.execute(
            "SELECT network, phase, remote_id FROM delivery_attempt WHERE post_id = ? ORDER BY id",
            (publish_post,),
        ).fetchall())
        uncertain_post = check("insert uncertain post", lambda: server.insert_post(
            db, "PostgreSQL uncertain", "video.mp4", "video", None,
            ["facebook"], "2099-01-01T00:00:00+00:00",
            status="queued", account_id=account_id,
        ))
        with patch("server.publish_facebook", side_effect=RuntimeError("timed out")):
            check("uncertain publish", lambda: server.publish_claimed(db, uncertain_post))
        check("uncertain state", lambda: db.execute(
            "SELECT status, error_kind FROM delivery WHERE post_id = ?", (uncertain_post,)
        ).fetchone())
        check("cancel overdue", lambda: server.cancel_delivery(db, old_post, "facebook"))
        check("reclaim stuck", lambda: server.reclaim_stuck(db, owned_only=True))
        check("claim due", lambda: server.claim_due(db, server.now_iso()))

        # Cleanup the temporary users, workspace, and post rows.
        check("delete workspace members", lambda: db.execute(
            "DELETE FROM workspace_member WHERE workspace_id = ?", (workspace_id,)
        ))
        check("delete workspace", lambda: db.execute(
            "DELETE FROM workspace WHERE id = ?", (workspace_id,)
        ))
        check("delete users", lambda: db.execute(
            "DELETE FROM \"user\" WHERE id IN (?, ?)", (user_id, second_id)
        ))
        for temp in (publish_post, uncertain_post):
            db.execute("DELETE FROM delivery_attempt WHERE post_id = ?", (temp,))
            db.execute("DELETE FROM delivery WHERE post_id = ?", (temp,))
            db.execute("DELETE FROM post WHERE id = ?", (temp,))
        db.execute("DELETE FROM delivery_attempt WHERE post_id = ?", (old_post,))
        db.execute("DELETE FROM delivery WHERE post_id = ?", (old_post,))
        db.execute("DELETE FROM post WHERE id = ?", (old_post,))
        db.execute("DELETE FROM app_state WHERE key = 'smoke_state'")
        db.execute("DELETE FROM post_stat WHERE remote_id LIKE 'smoke-%'")
        db.execute("DELETE FROM delivery_attempt WHERE post_id = ?", (post_id,))
        db.execute("DELETE FROM delivery WHERE post_id = ?", (post_id,))
        db.execute("DELETE FROM post WHERE id = ?", (post_id,))
        db.execute("DELETE FROM media_file WHERE name = ?", ("dddddddddddddddd.mp4",))
        db.execute("DELETE FROM job WHERE id = ?", (job_id,))
        db.execute("DELETE FROM audit_log WHERE action = 'smoke'")
        db.execute("DELETE FROM app_state WHERE key LIKE 'acct:%:smoke_setting'")
        db.commit()
    finally:
        db.close()
    print("PASS PostgreSQL runtime smoke")


if __name__ == "__main__":
    sys.exit(main())
