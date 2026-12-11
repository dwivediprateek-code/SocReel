#!/usr/bin/env python3
"""Queue and compose checks. These do not call Meta."""

import contextlib
import io
import json
import os

# The live .env may turn auth on, or point at PostgreSQL, for the running app.
# Tests are hermetic and always use an in-memory SQLite database.
os.environ["SOCREEL_AUTH"] = "0"
os.environ["SOCREEL_VERIFY_LINK"] = "0"
os.environ["SOCREEL_DATABASE_URL"] = ""
os.environ["SOCREEL_TOKEN_KEY_FILE"] = ""
os.environ["SOCREEL_PUBLISH_JOBS"] = "0"
import re
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, unquote, urlencode

import approvals
import attempts
import auth
import backup_verify
import capabilities
import crypto
import database
import jobs
import object_store
import presets
import plans
import server

assert not database.is_postgres(), "Tests must run on SQLite, not the live PostgreSQL database."
assert not crypto.enabled(), "Tests must not use the live token-encryption key."


def memory_db():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    server.init_schema(connection)
    return connection


def pass_report(note=""):
    report = server.empty_face_report()
    report["state"] = "passed"
    report["note"] = note
    return report


def sample_page(token="page-token", page_id="page1"):
    return {
        "id": page_id,
        "name": "Aanya Shetty",
        "access_token": token,
        "instagram_business_account": {"id": "ig1", "username": "aanyashetty97"},
    }


def save_sample_connection(db, token="page-token", user_token="user-token", expiry=None):
    return server.save_connection(db, sample_page(token), user_token, expiry)


class Recorder:
    def __init__(self):
        self.status = None
        self.html = ""
        self.location = None
        self.file = None
        self.content_type = None
        self.extra_headers = []
        self.headers = {}
        self.path = "/"
        self.rfile = io.BytesIO(b"")

    def send_html(self, status, body, headers=None):
        self.status = status
        self.html = body

    def redirect(self, location, headers=None):
        self.status = 302
        self.location = location
        self.extra_headers = list(headers or [])

    def send_file(self, path, content_type, cache="private, no-cache"):
        self.status = 200
        self.file = path
        self.content_type = content_type
        self.cache = cache

    def media_workspace_allowed(self, name, require_owner=True):
        return True

    def client_ip(self):
        return ""

    def user_agent(self):
        return ""

    def session_token(self):
        return ""


class FakeHandler(Recorder):
    """Stand-in request. Handler methods run against this object and its temp files."""

    def __init__(self, path="/", body=b"", content_type="application/x-www-form-urlencoded", cookie=""):
        super().__init__()
        self.path = path
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Cookie": cookie,
        }
        self.rfile = io.BytesIO(body)

    def media_workspace_allowed(self, name, require_owner=True):
        return server.Handler.media_workspace_allowed(self, name, require_owner)

    def session_token(self):
        return server.Handler.session_token(self)

    def __getattr__(self, name):
        if name.startswith("handle_") or name in {
            "compose_extras", "prefill_form", "cookies", "send_error_page", "read_body",
        }:
            method = getattr(server.Handler, name)
            return lambda *args, **kwargs: method(self, *args, **kwargs)
        method = getattr(server.Handler, name, None)
        if callable(method):
            return lambda *args, **kwargs: method(self, *args, **kwargs)
        raise AttributeError(name)


@contextmanager
def isolated_app():
    original = (server.DB_PATH, server.MEDIA_DIR, server.THUMB_DIR, server.BACKUP_DIR)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        server.DB_PATH = root / "data.sqlite"
        server.MEDIA_DIR = root / "media"
        server.THUMB_DIR = root / "thumbs"
        server.BACKUP_DIR = root / "backups"
        server.MEDIA_DIR.mkdir()
        server.THUMB_DIR.mkdir()
        try:
            yield root
        finally:
            server.DB_PATH, server.MEDIA_DIR, server.THUMB_DIR, server.BACKUP_DIR = original


@contextmanager
def temp_media():
    original = server.MEDIA_DIR
    with tempfile.TemporaryDirectory() as tmp:
        server.MEDIA_DIR = Path(tmp)
        try:
            yield Path(tmp)
        finally:
            server.MEDIA_DIR = original


class CapabilityTests(unittest.TestCase):
    """One registry governs composer, scheduler, and publishing."""

    def test_registry_reports_media_and_limits(self):
        self.assertTrue(capabilities.supports("facebook", None))
        self.assertTrue(capabilities.supports("facebook", "image"))
        self.assertTrue(capabilities.supports("instagram", "video"))
        self.assertFalse(capabilities.supports("instagram", None))
        self.assertFalse(capabilities.supports("youtube", "image"))
        self.assertFalse(capabilities.built("threads"))
        self.assertEqual(capabilities.caption_limit_for(["instagram"], 5000), 2200)
        self.assertEqual(capabilities.caption_limit_for(["youtube"], 2200), 2200)
        self.assertEqual(capabilities.caption_limit_for([], 2200), 2200)

    def test_scheduler_blocks_content_the_destination_cannot_take(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Text only", None, None, None, ["instagram"],
                    "2020-01-01T00:00:00+00:00", account_id=account_id,
                )
                with patch("server.publish_instagram", side_effect=AssertionError("must not call")):
                    server.publish_claimed(db, post_id)
                delivery = db.execute(
                    "SELECT status, error_kind, error FROM delivery WHERE post_id = ?",
                    (post_id,),
                ).fetchone()
            finally:
                db.close()
            self.assertEqual(delivery["status"], "failed")
            self.assertEqual(delivery["error_kind"], "permanent")
            self.assertIn("text-only", delivery["error"])

    def test_media_duration_limits_are_shared(self):
        long_reel = server.validate_compose(
            "Reel", ["instagram"], "video", "", True, None,
            media_details={"duration_ms": 120000},
        )
        self.assertTrue(any("90 seconds or less" in item for item in long_reel))
        short_reel = server.validate_compose(
            "Reel", ["instagram"], "video", "", True, None,
            media_details={"duration_ms": 10000},
        )
        self.assertEqual(short_reel, [])
        story = capabilities.media_reasons(
            "instagram_story", "video", duration_seconds=61,
        )
        self.assertTrue(any("60 seconds" in item for item in story))
        oversized = capabilities.media_reasons(
            "instagram", "video", size_bytes=200 * 1024 * 1024,
        )
        self.assertTrue(any("100 MB" in item for item in oversized))

    def test_composer_shows_registry_guidance(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            handler = FakeHandler(path="/compose")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn("Facebook: Text, a photo, or a Reel.", handler.html)


class VariantTests(unittest.TestCase):
    """Per-destination content stays independent from the master post."""

    def test_variant_overrides_only_its_network(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Master caption", "master.mp4", "video", None,
            ["facebook", "instagram"], "2099-01-01T00:00:00+00:00",
        )
        server.save_variants(db, post_id, 1, {
            "facebook": {"enabled": True, "caption": "Facebook caption", "hook": "FB hook"},
            "instagram": {"enabled": True, "caption": "Instagram caption", "hook": "IG hook"},
        })
        master = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
        facebook = server.variant_post(db, master, "facebook")
        instagram = server.variant_post(db, master, "instagram")
        self.assertEqual(master["caption"], "Master caption")
        self.assertEqual(facebook["caption"], "Facebook caption")
        self.assertEqual(facebook["hook"], "FB hook")
        self.assertEqual(instagram["caption"], "Instagram caption")
        self.assertEqual(instagram["hook"], "IG hook")

    def test_variant_media_is_independent(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Master", "master.mp4", "video", None, ["facebook"],
            "2099-01-01T00:00:00+00:00",
        )
        server.save_variants(db, post_id, 1, {
            "facebook": {"enabled": True, "caption": "Alt", "media_path": "other.mp4"},
        })
        row = server.list_variants(db, post_id)["facebook"]
        self.assertEqual(row["media_path"], "other.mp4")
        self.assertEqual(row["media_kind"], "video")

    def test_publishing_uses_each_variant(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Master", "master.mp4", "video", None,
            ["facebook", "instagram"], "2099-01-01T00:00:00+00:00",
        )
        server.save_variants(db, post_id, 1, {
            "facebook": {"enabled": True, "caption": "FB caption"},
            "instagram": {"enabled": True, "caption": "IG caption"},
        })
        seen = {}

        def facebook(post, *_args, **_kwargs):
            seen["facebook"] = dict(post)
            return "fb-1"

        def instagram(post, *_args, **_kwargs):
            seen["instagram"] = dict(post)
            return "ig-1", "container-1"

        with patch("server.publish_facebook", facebook), patch("server.publish_instagram", instagram):
            server.publish_claimed(db, post_id)
        self.assertEqual(seen["facebook"]["caption"], "FB caption")
        self.assertEqual(seen["instagram"]["caption"], "IG caption")

    def test_removing_a_variant_restores_the_master(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Master", None, None, None, ["facebook"],
            "2099-01-01T00:00:00+00:00",
        )
        server.save_variants(db, post_id, 1, {"facebook": {"enabled": True, "caption": "Alt"}})
        self.assertIn("facebook", server.list_variants(db, post_id))
        server.save_variants(db, post_id, 1, {})
        self.assertEqual(server.list_variants(db, post_id), {})
        master = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
        self.assertEqual(server.variant_post(db, master, "facebook")["caption"], "Master")

    def test_duplicate_copies_variants_and_delete_removes_them(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Master", None, None, None, ["facebook"],
            "2099-01-01T00:00:00+00:00", status="draft",
        )
        server.save_variants(db, post_id, 1, {"facebook": {"enabled": True, "caption": "Copy me"}})
        duplicate = server.duplicate_post(db, post_id)
        self.assertEqual(server.list_variants(db, duplicate)["facebook"]["caption"], "Copy me")
        deleted, skipped = server.delete_drafts(db, [duplicate])
        self.assertEqual(deleted, [duplicate])
        self.assertEqual(skipped, [])
        self.assertEqual(server.list_variants(db, duplicate), {})

    def test_composer_saves_and_prefills_a_variant(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            body = urlencode([
                ("caption", "Master caption"),
                ("hook", "Master hook"),
                ("networks", "facebook"),
                ("when", "now"),
                ("intent", "schedule"),
                ("variant_on_facebook", "1"),
                ("variant_caption_facebook", "Facebook only"),
                ("variant_hook_facebook", "FB hook"),
            ]).encode()
            handler = FakeHandler(path="/compose", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            db = server.connect_db()
            try:
                post_id = db.execute("SELECT id FROM post ORDER BY id DESC LIMIT 1").fetchone()["id"]
                variants = server.list_variants(db, post_id)
            finally:
                db.close()
            self.assertEqual(variants["facebook"]["caption"], "Facebook only")
            page = FakeHandler(path=f"/compose?id={post_id}")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Facebook only", page.html)
            self.assertIn("Use different content for Facebook", page.html)

    def test_composer_rejects_an_invalid_instagram_variant(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            body = urlencode([
                ("caption", "Master caption"),
                ("networks", "instagram"),
                ("when", "now"),
                ("intent", "schedule"),
                ("variant_on_instagram", "1"),
                ("variant_caption_instagram", "No media here"),
            ]).encode()
            handler = FakeHandler(path="/compose", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 400)
            self.assertIn("Instagram variant", handler.html)
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM post_variant").fetchone()[0], 0)
            finally:
                db.close()


class ApprovalTests(unittest.TestCase):
    """Draft approval is optional until a draft is submitted."""

    def _draft(self, db, caption="Needs a look", when="2099-01-01T00:00:00+00:00"):
        save_sample_connection(db)
        return server.insert_post(
            db, caption, None, None, None, ["facebook"], when, status="draft",
        )

    def test_an_unsubmitted_draft_can_still_be_queued(self):
        db = memory_db()
        post_id = self._draft(db)
        queued, skipped = server.queue_drafts(db, [post_id])
        self.assertEqual(queued, [post_id])
        self.assertEqual(skipped, [])

    def test_submit_blocks_queue_until_an_owner_approves(self):
        db = memory_db()
        post_id = self._draft(db)
        approvals.submit(db, post_id, 1, "Please check")
        queued, skipped = server.queue_drafts(db, [post_id])
        self.assertEqual(queued, [])
        self.assertIn("waiting for approval", skipped[0]["error"])
        with self.assertRaises(ValueError):
            approvals.decide(db, post_id, 2, "editor", "approve")
        approvals.decide(db, post_id, 1, "owner", "approve")
        queued, skipped = server.queue_drafts(db, [post_id])
        self.assertEqual(queued, [post_id])
        self.assertEqual(skipped, [])

    def test_reject_and_request_changes_need_a_comment_and_block_queue(self):
        db = memory_db()
        post_id = self._draft(db)
        approvals.submit(db, post_id, 1)
        with self.assertRaises(ValueError):
            approvals.decide(db, post_id, 1, "admin", "reject", "")
        approvals.decide(db, post_id, 1, "admin", "changes", "Shorten the hook")
        queued, skipped = server.queue_drafts(db, [post_id])
        self.assertEqual(queued, [])
        self.assertIn("Changes were requested", skipped[0]["error"])
        self.assertEqual(len(approvals.history(db, post_id)), 2)

    def test_publish_now_respects_a_pending_approval(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Pending draft", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
                approvals.submit(db, post_id, 1)
            finally:
                db.close()
            body = urlencode([
                ("caption", "Pending draft"),
                ("networks", "facebook"),
                ("when", "now"),
                ("intent", "publish_now"),
                ("post_id", str(post_id)),
            ]).encode()
            handler = FakeHandler(path=f"/compose?id={post_id}", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 400)
            self.assertIn("waiting for approval", handler.html)
            db = server.connect_db()
            try:
                self.assertEqual(
                    db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"],
                    "draft",
                )
            finally:
                db.close()

    def test_a_material_edit_clears_approval(self):
        db = memory_db()
        post_id = self._draft(db)
        approvals.submit(db, post_id, 1)
        approvals.decide(db, post_id, 1, "owner", "approve")
        db.execute("UPDATE post SET caption = ? WHERE id = ?", ("Changed caption", post_id))
        db.commit()
        self.assertTrue(approvals.note_material_change(db, post_id, 1))
        self.assertFalse(approvals.note_material_change(db, post_id, 1))
        queued, skipped = server.queue_drafts(db, [post_id])
        self.assertEqual(queued, [])
        self.assertIn("cleared the approval", skipped[0]["error"])
        approvals.submit(db, post_id, 1, "Updated")
        self.assertEqual(approvals.latest(db, post_id)["version"], 2)
        self.assertEqual(approvals.latest(db, post_id)["status"], approvals.PENDING)

    def test_another_workspace_cannot_submit_or_decide(self):
        with isolated_app():
            self.old_enabled = auth.AUTH_ENABLED
            auth.AUTH_ENABLED = True
            try:
                with server.db_session() as db:
                    owner, token = auth.create_user(db, "owner@example.com", "correct horse")
                    auth.verify_email(db, token)
                    other, other_token = auth.create_user(db, "other@example.com", "correct horse")
                    auth.verify_email(db, other_token)
                    server.set_request_scope(1, None, "owner")
                    account_id = save_sample_connection(db)
                    post_id = server.insert_post(
                        db, "Private draft", None, None, None, ["facebook"],
                        "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                    )
                    session, _csrf = auth.create_session(db, other)
                handler = FakeHandler(
                    path="/approvals/submit",
                    body=urlencode({"post_id": str(post_id), "comment": "nope"}).encode(),
                    cookie=auth.SESSION_COOKIE + "=" + session,
                )
                server.Handler.do_POST(handler)
                self.assertEqual(handler.status, 400)
                self.assertIn("not in this workspace", handler.html)
            finally:
                auth.AUTH_ENABLED = self.old_enabled
                server.clear_request_scope()


class AccountScopeTests(unittest.TestCase):
    """Each Page inside a workspace has its own queue, library, calendar, and approvals."""

    def _page(self, db, page_id, name):
        return server.save_connection(
            db,
            {
                "id": page_id,
                "name": name,
                "access_token": "token-" + page_id,
                "instagram_business_account": {"id": "ig-" + page_id, "username": name.lower().replace(" ", "")},
            },
            "user-" + page_id,
            None,
        )

    def test_queue_library_calendar_and_campaigns_are_page_scoped(self):
        with isolated_app():
            db = server.connect_db()
            try:
                first = self._page(db, "page1", "Jeevan Mantra")
                second = self._page(db, "page2", "Aanya Shetty")
                server.insert_post(
                    db, "Jeevan queue", None, None, None, ["facebook"],
                    (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat(),
                    status="queued", account_id=first,
                )
                server.insert_post(
                    db, "Aanya queue", None, None, None, ["facebook"],
                    (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat(),
                    status="queued", account_id=second,
                )
                server.remember_media(db, "aaaaaaaaaaaaaaaa.jpg", first, kind="image")
                server.remember_media(db, "bbbbbbbbbbbbbbbb.jpg", second, kind="image")
                (server.MEDIA_DIR / "aaaaaaaaaaaaaaaa.jpg").write_bytes(b"a")
                (server.MEDIA_DIR / "bbbbbbbbbbbbbbbb.jpg").write_bytes(b"b")
                server.create_campaign(db, 1, "Jeevan campaign", account_id=first)
                server.create_campaign(db, 1, "Aanya campaign", account_id=second)
                server.state_set(db, "account_id", str(second))
            finally:
                db.close()
            queue = FakeHandler(path="/queue?status=all")
            server.Handler.do_GET(queue)
            self.assertIn("Aanya queue", queue.html)
            self.assertNotIn("Jeevan queue", queue.html)
            library = FakeHandler(path="/library")
            server.Handler.do_GET(library)
            self.assertIn("bbbbbbbbbbbbbbbb.jpg", library.html)
            self.assertNotIn("aaaaaaaaaaaaaaaa.jpg", library.html)
            schedule = FakeHandler(path="/schedule?view=month")
            server.Handler.do_GET(schedule)
            self.assertIn("Aanya queue", schedule.html)
            self.assertNotIn("Jeevan queue", schedule.html)
            db = server.connect_db()
            try:
                names = [item["name"] for item in server.list_campaigns(db, 1, second)]
            finally:
                db.close()
            self.assertEqual(names, ["Aanya campaign"])

    def test_account_switch_keeps_the_current_page(self):
        with isolated_app():
            db = server.connect_db()
            try:
                self._page(db, "page1", "Jeevan Mantra")
                second = self._page(db, "page2", "Aanya Shetty")
            finally:
                db.close()
            handler = FakeHandler(
                path="/account",
                body=urlencode({"account_id": str(second), "next": "/queue"}).encode(),
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            self.assertEqual(handler.location, "/queue")
            db = server.connect_db()
            try:
                self.assertEqual(int(server.state_get(db, "account_id")), second)
            finally:
                db.close()

    def test_approval_queue_is_page_scoped(self):
        db = memory_db()
        first = self._page(db, "page1", "Jeevan Mantra")
        second = self._page(db, "page2", "Aanya Shetty")
        one = server.insert_post(
            db, "Jeevan draft", None, None, None, ["facebook"],
            "2099-01-01T00:00:00+00:00", status="draft", account_id=first,
        )
        two = server.insert_post(
            db, "Aanya draft", None, None, None, ["facebook"],
            "2099-01-02T00:00:00+00:00", status="draft", account_id=second,
        )
        approvals.submit(db, one, 1)
        approvals.submit(db, two, 1)
        rows = approvals.workspace_queue(db, 1, approvals.PENDING, account_id=second)
        self.assertEqual([row["post_id"] for row in rows], [two])


class ClipTests(unittest.TestCase):
    def _video(self, seconds=2):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg is not available")
        path = server.MEDIA_DIR / (secrets.token_hex(8) + ".mp4")
        subprocess.run(
            [ffmpeg, "-nostdin", "-y", "-f", "lavfi", "-i", f"color=c=green:s=320x240:d={seconds}",
             "-pix_fmt", "yuv420p", str(path)],
            check=True, capture_output=True, timeout=60,
        )
        return path

    def _draft(self, db, path):
        account_id = save_sample_connection(db)
        server.remember_media(db, path.name, account_id, kind="video", size=path.stat().st_size)
        post_id = server.insert_post(
            db, "Clip draft", path.name, "video", None, ["instagram"],
            "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
        )
        return account_id, post_id

    def test_clips_add_order_remove_and_validate(self):
        with isolated_app():
            path = self._video()
            db = server.connect_db()
            try:
                account_id, post_id = self._draft(db, path)
                self.assertIsNone(server.add_clip(db, post_id, path.name, 0, 1, account_id))
                self.assertIsNone(server.add_clip(db, post_id, path.name, 1, 2, account_id))
                clips = server.list_clips(db, post_id)
                self.assertEqual(len(clips), 2)
                self.assertIn("inside", server.add_clip(db, post_id, path.name, 0, 3, account_id))
                self.assertIsNone(server.move_clip(db, clips[1]["id"], post_id, account_id, "up"))
                self.assertIsNone(server.remove_clip(db, clips[0]["id"], post_id, account_id))
                self.assertEqual(len(server.list_clips(db, post_id)), 1)
            finally:
                db.close()

    def test_render_clips_creates_a_new_vertical_file(self):
        with isolated_app():
            path = self._video(2)
            original = path.read_bytes()
            db = server.connect_db()
            try:
                account_id, post_id = self._draft(db, path)
                self.assertIsNone(server.add_clip(db, post_id, path.name, 0, 1, account_id))
                self.assertIsNone(server.add_clip(db, post_id, path.name, 1, 2, account_id))
            finally:
                db.close()
            with tempfile.TemporaryDirectory() as objects:
                saved = object_store.STORE
                object_store.STORE = object_store.LocalObjectStore(objects)
                try:
                    db = server.connect_db()
                    try:
                        stored, error = server.render_clips(db, post_id, account_id)
                        self.assertIsNone(error)
                        row = db.execute("SELECT media_path FROM post WHERE id = ?", (post_id,)).fetchone()
                    finally:
                        db.close()
                    self.assertEqual(row["media_path"], stored)
                    details = server.media_probe(server.MEDIA_DIR / stored)
                    self.assertEqual((details["width"], details["height"]), (1080, 1920))
                    self.assertGreaterEqual(details["duration_ms"] or 0, 1500)
                    self.assertEqual(path.read_bytes(), original)
                finally:
                    object_store.STORE = saved

    def test_studio_shows_the_clip_editor(self):
        with isolated_app():
            path = self._video(2)
            db = server.connect_db()
            try:
                account_id, post_id = self._draft(db, path)
                self.assertIsNone(server.add_clip(db, post_id, path.name, 0, 1, account_id))
            finally:
                db.close()
            page = FakeHandler(path=f"/studio?draft={post_id}")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Clip editor", page.html)
            self.assertIn("Render clips into draft", page.html)
            self.assertIn("0.0s – 1.0s", page.html)


class SmartTimeTests(unittest.TestCase):
    def test_smart_times_need_a_sample_and_rank_buckets(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        self.assertFalse(server.smart_times(db, account_id)["enough"])
        # 18:30 IST = 13:00 UTC. Six posts at one weekday/hour.
        for index in range(6):
            day = f"2026-10-{5 + index:02d}T13:00:00+00:00"
            if index == 0:
                day = "2026-10-05T13:00:00+00:00"
            db.execute(
                """INSERT INTO post_stat (account_id, workspace_id, network, remote_id,
                       posted_at, caption, likes, comments, fetched_at)
                   VALUES (?, 1, 'instagram', ?, ?, 'Post', 10, 2, ?)""",
                (account_id, f"r{index}", day, server.now_iso()),
            )
        db.commit()
        result = server.smart_times(db, account_id)
        self.assertTrue(result["enough"])
        self.assertEqual(result["times"][0]["hour"], 18)
        self.assertEqual(result["times"][0]["sample"], 6)
        self.assertEqual(result["times"][0]["confidence"], "medium")
        html = server.smart_times_html(result)
        self.assertIn("18:00", html)
        self.assertIn("Use 18:00", html)

    def test_composer_accepts_a_smart_time(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            page = FakeHandler(path="/compose?at=18:00")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("T18:00", page.html)


class ReportTests(unittest.TestCase):
    def test_report_totals_growth_and_csv(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        db.execute(
            """INSERT INTO post_stat (account_id, workspace_id, network, remote_id, posted_at,
                   caption, views, likes, comments, fetched_at)
               VALUES (?, 1, 'instagram', 'r1', '2099-01-01', 'First', 100, 7, 2, ?)""",
            (account_id, server.now_iso()),
        )
        early = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        db.execute(
            """INSERT INTO metric_point (fetched_at, network, followers, views, account_id, workspace_id)
               VALUES (?, 'instagram', 10, 5, ?, 1),
                      (?, 'instagram', 25, 12, ?, 1)""",
            (early, account_id, server.now_iso(), account_id),
        )
        db.commit()
        report = server.report_data(db, account_id, 90, "instagram")
        self.assertEqual(report["totals"]["views"], 100)
        self.assertEqual(report["totals"]["likes"], 7)
        self.assertEqual(report["growth"]["instagram"]["followers"], 15)
        self.assertEqual(report["top"][0]["caption"], "First")
        csv = server.report_csv(report)
        self.assertIn("network,remote_id", csv)
        self.assertIn("First", csv)
        page = server.render_reports(report, {"page_name": "Test"})
        self.assertIn("Top posts", page)
        self.assertIn("Download CSV", page)


class BrandTests(unittest.TestCase):
    def test_brand_profile_is_per_page_and_enters_prompts(self):
        db = memory_db()
        first = save_sample_connection(db)
        second = server.save_connection(
            db,
            {"id": "page2", "name": "Aanya", "access_token": "token2"},
            "user2", None,
        )
        server.save_brand_profile(db, 1, first, {
            "brand_name": "Jeevan Mantra", "tone": "warm and calm",
            "audience": "Hindi-speaking families", "avoid_words": "cure",
        })
        profile = server.get_brand_profile(db, first)
        self.assertEqual(profile["brand_name"], "Jeevan Mantra")
        self.assertEqual(server.get_brand_profile(db, second)["brand_name"], "")
        text = server.brand_profile_text(db, first)
        self.assertIn("Jeevan Mantra", text)
        prompt = server.caption_prompt("Write a reel.", [], "", text)
        self.assertIn("Brand rules:", prompt)
        self.assertIn("warm and calm", prompt)

    def test_brand_sources_are_scoped_retrieved_and_deleted(self):
        with isolated_app():
            db = server.connect_db()
            try:
                first = save_sample_connection(db)
                second = server.save_connection(
                    db,
                    {"id": "page2", "name": "Aanya", "access_token": "token2"},
                    "user2", None,
                )
                source_id = server.save_brand_source(
                    db, 1, first, "Refund policy", "faq",
                    "Refunds within seven days. No cash refunds.", "faq.md",
                )
                server.save_brand_source(db, 1, second, "Private", "note", "Secret second page fact.")
                self.assertEqual(
                    [item["title"] for item in server.list_brand_sources(db, 1, first)],
                    ["Refund policy"],
                )
                found = server.brand_knowledge_text(db, first, "refund policy")
                self.assertIn("Refunds within seven days", found)
                self.assertIn("Refund policy", found)
                self.assertNotIn("Secret second page fact", found)
                self.assertEqual(server.brand_knowledge_text(db, first, "unrelatedterm"), "")
                self.assertIsNone(server.get_brand_source(db, 1, second, source_id))
                self.assertFalse(server.delete_brand_source(db, 1, second, source_id))
                self.assertTrue(server.delete_brand_source(db, 1, first, source_id))
                self.assertEqual(server.list_brand_sources(db, 1, first), [])
                self.assertNotIn("Refund policy", server.brand_knowledge_text(db, first, "refund"))
            finally:
                db.close()

    def test_brand_source_text_reads_documents_and_rejects_binary(self):
        text, filename = server.brand_source_text({
            "filename": "faq.md", "data": "# FAQ\nRefunds within seven days.".encode(),
        })
        self.assertIn("Refunds within seven days", text)
        self.assertEqual(filename, "faq.md")
        with self.assertRaises(ValueError):
            server.brand_source_text({"filename": "tool.exe", "data": b"MZ binary"})
        with self.assertRaises(ValueError):
            server.brand_source_text({"filename": "empty.txt", "data": b"   "})
        with self.assertRaises(ValueError):
            server.brand_source_text({
                "filename": "big.txt", "data": b"x" * (server.BRAND_SOURCE_MAX_BYTES + 1),
            })

    def test_brand_page_lists_sources_and_detail_is_inspectable(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                source_id = server.save_brand_source(
                    db, 1, account_id, "Shipping FAQ", "product",
                    "Orders ship in two days. <script>alert(1)</script>",
                )
                sources = server.list_brand_sources(db, 1, account_id)
                source = server.get_brand_source(db, 1, account_id, source_id)
                account = db.execute(
                    "SELECT page_name FROM connection WHERE id = ?", (account_id,)
                ).fetchone()
                profile = server.get_brand_profile(db, account_id)
            finally:
                db.close()
            page = server.render_brand(account, profile, sources, "Source saved.")
            self.assertIn("Brand knowledge", page)
            self.assertIn("Shipping FAQ", page)
            self.assertIn("Add source", page)
            self.assertIn('enctype="multipart/form-data"', page)
            detail = server.render_brand_source(account, source)
            self.assertIn("Orders ship in two days.", detail)
            self.assertIn("&lt;script&gt;", detail)
            self.assertNotIn("<script>", detail)

    def test_brand_source_handler_rejects_empty_or_oversized_text(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            handler = FakeHandler(path="/settings/brand/source")
            handler.user = {"id": 1, "workspace_id": 1, "role": "owner"}
            with patch("server.auth.enabled", return_value=True):
                server.Handler.handle_brand_source_save(
                    handler, {"title": ["Empty"], "body": ["   "]}, []
                )
            self.assertEqual(handler.status, 400)
            self.assertIn("Add the source text", handler.html)
            handler = FakeHandler(path="/settings/brand/source")
            handler.user = {"id": 1, "workspace_id": 1, "role": "owner"}
            with patch("server.auth.enabled", return_value=True):
                server.Handler.handle_brand_source_save(
                    handler, {"title": ["Big"], "body": ["x" * 200001]}, []
                )
            self.assertEqual(handler.status, 400)
            self.assertIn("longer than 200,000", handler.html)

    def test_brand_knowledge_reaches_caption_prompt(self):
        prompt = server.caption_prompt(
            "Write a reel.", [], "", "Voice: calm.",
            "[Shipping FAQ] Orders ship in two days.",
        )
        self.assertIn("Approved brand sources:", prompt)
        self.assertIn("Orders ship in two days", prompt)


class PlanTests(unittest.TestCase):
    """BILL-001 plans enforce usage without deleting existing content."""

    def _workspace(self, db, plan="free"):
        moment = server.now_iso()
        db.execute(
            "INSERT OR IGNORE INTO workspace (id, name, settings_json, created_at, updated_at) VALUES (1, 'Test', '{}', ?, ?)",
            (moment, moment),
        )
        db.execute("UPDATE workspace SET plan = ? WHERE id = 1", (plan,))
        db.commit()

    def test_plan_usage_and_limits_are_accurate(self):
        with isolated_app():
            db = memory_db()
            try:
                self._workspace(db)
                account_id = save_sample_connection(db)
                self.assertEqual(plans.workspace_plan(db, 1), "free")
                self.assertEqual(plans.workspace_usage(db, 1)["accounts"], 1)
                self.assertIn("allows 1 connected account.", plans.limit_error(db, 1, "accounts"))
                self.assertEqual(plans.limit_error(db, 1, "posts_month"), "")
                server.insert_post(
                    db, "One", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
                server.save_brand_source(db, 1, account_id, "Fact", "note", "A source.")
                usage = plans.workspace_usage(db, 1)
                self.assertEqual(usage["posts_month"], 1)
                self.assertEqual(usage["knowledge_sources"], 1)
                self.assertEqual(plans.remaining(db, 1, "posts_month"), 29)
                plans.set_workspace_plan(db, 1, "creator")
                self.assertEqual(plans.workspace_plan(db, 1), "creator")
                self.assertEqual(plans.remaining(db, 1, "posts_month"), 299)
            finally:
                db.close()

    def test_plan_change_keeps_content_and_blocks_only_new_items(self):
        with isolated_app():
            db = memory_db()
            try:
                self._workspace(db, "agency")
                first = save_sample_connection(db)
                second = server.save_connection(
                    db, {"id": "page2", "name": "Second", "access_token": "token2"},
                    "user2", None,
                )
                server.insert_post(
                    db, "Existing", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=first,
                )
                server.save_brand_source(db, 1, first, "Fact", "note", "A source.")
                before = plans.workspace_usage(db, 1)
                plans.set_workspace_plan(db, 1, "free")
                after = plans.workspace_usage(db, 1)
                self.assertEqual(before, after)
                self.assertEqual(after["accounts"], 2)
                self.assertEqual(after["posts_month"], 1)
                self.assertEqual(after["knowledge_sources"], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM post").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM brand_source").fetchone()[0], 1)
                self.assertIn("allows 1 connected account.", plans.limit_error(db, 1, "accounts"))
            finally:
                db.close()

    def test_plan_page_explains_current_plan_and_overage(self):
        usage = {"accounts": 2, "members": 1, "posts_month": 5, "knowledge_sources": 0}
        page = server.render_plan("free", usage, "", True)
        self.assertIn("Plan and usage", page)
        self.assertIn("Current plan", page)
        self.assertIn("Choose Creator", page)
        self.assertIn("above the current plan", page)
        self.assertIn("connected accounts", page)
        reader = server.render_plan("free", usage, "", False)
        self.assertIn("Only an owner or admin can change the plan.", reader)

    def test_plan_change_rejects_an_unknown_plan(self):
        with isolated_app():
            db = server.connect_db()
            try:
                self._workspace(db, "agency")
                save_sample_connection(db)
            finally:
                db.close()
            handler = FakeHandler(path="/settings/plan")
            handler.user = {"id": 1, "workspace_id": 1, "role": "owner"}
            with patch("server.auth.enabled", return_value=True):
                server.Handler.handle_plan_change(handler, {"plan": ["bogus"]})
            self.assertEqual(handler.status, 400)
            self.assertIn("Choose a valid plan.", handler.html)
            db = server.connect_db()
            try:
                self.assertEqual(plans.workspace_plan(db, 1), "agency")
            finally:
                db.close()

    def test_duplicate_blocks_over_the_plan_limit(self):
        future = "2099-01-01T00:00:00+00:00"
        with isolated_app():
            db = server.connect_db()
            try:
                self._workspace(db)
                account_id = save_sample_connection(db)
                last_id = None
                for index in range(30):
                    last_id = server.insert_post(
                        db, f"Post {index}", None, None, None, ["facebook"],
                        future, status="draft", account_id=account_id,
                    )
            finally:
                db.close()
            body = urlencode([("action", "duplicate"), ("post_id", str(last_id))]).encode()
            handler = FakeHandler(path="/posts/action", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 400)
            self.assertIn("plan allows 30 new posts this month", handler.html)
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM post").fetchone()[0], 30)
            finally:
                db.close()

    def test_compose_blocks_a_new_post_over_the_plan_limit(self):
        future = "2099-01-01T00:00:00+00:00"
        with isolated_app():
            db = server.connect_db()
            try:
                self._workspace(db)
                account_id = save_sample_connection(db)
                for index in range(30):
                    server.insert_post(
                        db, f"Post {index}", None, None, None, ["facebook"],
                        future, status="draft", account_id=account_id,
                    )
            finally:
                db.close()
            body = urlencode([
                ("caption", "Blocked post"),
                ("networks", "facebook"),
                ("when", "now"),
            ]).encode()
            handler = FakeHandler(path="/compose", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 400)
            self.assertIn("plan allows 30 new posts this month", handler.html)
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM post").fetchone()[0], 30)
            finally:
                db.close()


class UiRegressionTests(unittest.TestCase):
    """The shell CSS and the main UI labels stay consistent."""

    def test_shell_css_covers_core_components(self):
        for selector in (
            ".table {", ".queue-filters {", ".media-grid {", ".media-card {",
            ".auth-account", ".hold {", ".expiry-chip.err",
        ):
            self.assertIn(selector, server.SHELL_CSS)

    def test_brand_notice_is_shown_once(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                account = db.execute("SELECT * FROM connection WHERE id = ?", (account_id,)).fetchone()
                page = server.render_brand(
                    account, server.get_brand_profile(db, account_id), [], "Source saved."
                )
            finally:
                db.close()
            self.assertEqual(page.count("Source saved."), 1)

    def test_connection_badge_and_expiry_reflect_an_expired_inactive_login(self):
        past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        row = {
            "id": 1, "platform": "youtube", "page_id": "youtube:abc", "page_name": "Channel",
            "ig_username": "handle", "active": 0, "user_token_expires_at": past,
        }
        card = server.external_connection_card(
            "youtube", [row], None, {"ext:1": "Token has expired or revoked."}
        )
        self.assertIn("Off", card)
        self.assertIn("Expired", card)
        self.assertIn("Token has expired or revoked.", card)
        self.assertNotIn(">Connected<", card)
        active = dict(row, active=1)
        reconnect = server.external_connection_card(
            "youtube", [active], None, {"ext:1": "Token has expired or revoked."}
        )
        self.assertIn("Needs reconnect", reconnect)

    def test_attention_and_expiry_copy_use_singular_verbs(self):
        attention = server.render_attention({"failed": 1, "retrying": 1, "drafts": 1, "connections": 1})
        self.assertIn("1 failed post", attention)
        self.assertIn("1 post retrying", attention)
        self.assertIn("1 draft not queued", attention)
        self.assertIn("1 connection warning", attention)
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.assertTrue(server.expiry_sentence(past).startswith("It expired"))

    def test_global_search_finds_posts_and_pages(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.insert_post(
                    db, "Searchable beach reel", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
            finally:
                db.close()
            page = FakeHandler(path="/search?q=beach")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Searchable beach reel", page.html)
            self.assertIn("<h1>Search</h1>", page.html)
            self.assertIn("Aanya Shetty", page.html)

    def test_shell_has_one_primary_nav_and_analytics_label(self):
        shell = server.page_shell("Today", "")
        self.assertNotIn('class="topnav"', shell)
        self.assertIn('<span>Today</span>', shell)
        self.assertIn('href="/pipeline"', shell)
        self.assertIn('href="/insights"', shell)
        self.assertIn('class="bottomnav"', shell)

    def test_repurpose_source_fields_toggle_and_library_labels(self):
        editor = server.repurpose_editor_html(
            {"id": 1, "repurpose_kind": "", "repurpose_label": ""}, [], ["facebook"]
        )
        self.assertIn('id="repurpose-source-kind"', editor)
        self.assertIn('id="repurpose-post-row"', editor)
        self.assertIn('id="repurpose-brief-row"', editor)
        self.assertIn("repurpose-source-kind", editor)
        library = server.render_library([{
            "name": "file.mp4", "kind": "video", "size": 10, "tags": "",
            "sha256": "", "created_at": "", "post_count": 0,
            "width": None, "height": None, "duration_ms": None, "thumb": "",
        }])
        self.assertIn('aria-label="Search media by name or tag"', library)
        self.assertIn('aria-label="Tags for file.mp4"', library)


class IdeaTests(unittest.TestCase):
    def _draft(self):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg is not available")
        path = server.MEDIA_DIR / (secrets.token_hex(8) + ".mp4")
        subprocess.run(
            [ffmpeg, "-nostdin", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x240:d=2",
             "-pix_fmt", "yuv420p", str(path)],
            check=True, capture_output=True, timeout=60,
        )
        db = server.connect_db()
        try:
            account_id = save_sample_connection(db)
            server.remember_media(db, path.name, account_id, kind="video", size=path.stat().st_size)
            post_id = server.insert_post(
                db, "Idea draft", path.name, "video", None, ["instagram"],
                "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
            )
        finally:
            db.close()
        return path, account_id, post_id

    def test_ideas_stay_inside_available_media(self):
        with isolated_app():
            path, account_id, post_id = self._draft()
            fake = {
                "topics": ["Calm"],
                "hooks": ["A quiet start"],
                "angles": ["Behind the scenes"],
                "captions": ["A short caption"],
                "clip_order": [
                    {"source": path.name, "start": 0, "end": 1, "why": "opening"},
                    {"source": "invented.mp4", "start": 0, "end": 1, "why": "fake"},
                    {"source": path.name, "start": 0, "end": 99, "why": "too long"},
                ],
            }
            with patch("server.ollama_chat", return_value=fake):
                db = server.connect_db()
                try:
                    ideas, error = server.generate_ideas(db, post_id, account_id)
                finally:
                    db.close()
            self.assertIsNone(error)
            self.assertEqual(len(ideas["clip_order"]), 1)
            self.assertEqual(ideas["clip_order"][0]["source"], path.name)

    def test_apply_idea_updates_the_draft(self):
        with isolated_app():
            path, account_id, post_id = self._draft()
            db = server.connect_db()
            try:
                error = server.apply_idea(db, post_id, account_id, "hook", "A better hook")
                row = db.execute("SELECT hook, caption FROM post WHERE id = ?", (post_id,)).fetchone()
            finally:
                db.close()
            self.assertIsNone(error)
            self.assertEqual(row["hook"], "A better hook")
            self.assertEqual(row["caption"], "Idea draft")

    def test_studio_shows_ai_ideas(self):
        with isolated_app():
            path, account_id, post_id = self._draft()
            db = server.connect_db()
            try:
                server.save_ideas(db, post_id, {"topics": ["Topic"], "hooks": ["Hook"], "captions": ["Caption"]})
            finally:
                db.close()
            page = FakeHandler(path=f"/studio?draft={post_id}")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("AI ideas", page.html)
            self.assertIn("Suggest ideas", page.html)
            self.assertIn("Topic", page.html)
            self.assertIn("Use hook", page.html)


class SubtitleTests(unittest.TestCase):
    def test_srt_round_trip(self):
        rows = [
            {"start_ms": 0, "end_ms": 1500, "text": "First line"},
            {"start_ms": 2000, "end_ms": 4200, "text": "Second line"},
        ]
        text = server.format_srt(rows)
        parsed = server.parse_srt(text)
        self.assertEqual(parsed, rows)

    def test_save_and_burn_subtitles(self):
        with isolated_app():
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                self.skipTest("ffmpeg is not available")
            source = server.MEDIA_DIR / (secrets.token_hex(8) + ".mp4")
            subprocess.run(
                [ffmpeg, "-nostdin", "-y", "-f", "lavfi", "-i", "color=c=navy:s=320x240:d=2",
                 "-pix_fmt", "yuv420p", str(source)],
                check=True, capture_output=True, timeout=60,
            )
            original = source.read_bytes()
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Subtitle draft", source.name, "video", None, ["instagram"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
                rows = server.parse_srt("1\n00:00:00,000 --> 00:00:01,000\nHello")
                self.assertEqual(server.save_subtitles(db, post_id, account_id, rows), 1)
            finally:
                db.close()
            with tempfile.TemporaryDirectory() as objects:
                saved = object_store.STORE
                object_store.STORE = object_store.LocalObjectStore(objects)
                try:
                    db = server.connect_db()
                    try:
                        stored, error = server.burn_subtitles(db, post_id, account_id)
                        row = db.execute("SELECT media_path FROM post WHERE id = ?", (post_id,)).fetchone()
                    finally:
                        db.close()
                    self.assertIsNone(error)
                    self.assertEqual(row["media_path"], stored)
                    details = server.media_probe(server.MEDIA_DIR / stored)
                    self.assertEqual((details["width"], details["height"]), (1080, 1920))
                    self.assertEqual(source.read_bytes(), original)
                finally:
                    object_store.STORE = saved

    def test_studio_shows_subtitle_editor(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Subtitle UI", "video.mp4", "video", None, ["instagram"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
            finally:
                db.close()
            page = FakeHandler(path=f"/studio?draft={post_id}")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Subtitles", page.html)
            self.assertIn("Transcribe audio", page.html)
            self.assertIn("Burn into draft", page.html)


class PresetTests(unittest.TestCase):
    def test_presets_are_versioned(self):
        for key, label, note in presets.choices():
            self.assertTrue(presets.get(key))
            self.assertEqual(presets.get(key)["width"], 1080)
            self.assertEqual(presets.get(key)["height"], 1920)
            self.assertEqual(presets.get(key)["version"], 1)

    def test_export_writes_a_new_vertical_file(self):
        with isolated_app():
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                self.skipTest("ffmpeg is not available")
            source = server.MEDIA_DIR / "aaaaaaaaaaaaaaaa.mp4"
            subprocess.run(
                [ffmpeg, "-nostdin", "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1",
                 "-pix_fmt", "yuv420p", str(source)],
                check=True, capture_output=True, timeout=60,
            )
            original = source.read_bytes()
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Export me", source.name, "video", None, ["instagram"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
            finally:
                db.close()
            with tempfile.TemporaryDirectory() as objects:
                saved = object_store.STORE
                object_store.STORE = object_store.LocalObjectStore(objects)
                try:
                    db = server.connect_db()
                    try:
                        stored, error = server.export_reel(db, post_id, "instagram_reel", account_id)
                        self.assertIsNone(error)
                        self.assertNotEqual(stored, source.name)
                        row = db.execute("SELECT media_path FROM post WHERE id = ?", (post_id,)).fetchone()
                    finally:
                        db.close()
                    self.assertEqual(row["media_path"], stored)
                    details = server.media_probe(server.MEDIA_DIR / stored)
                    self.assertEqual((details["width"], details["height"]), (1080, 1920))
                    self.assertTrue((server.MEDIA_DIR / stored).is_file())
                    self.assertEqual(source.read_bytes(), original)
                finally:
                    object_store.STORE = saved

    def test_export_needs_a_video(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "No video", None, None, None, ["instagram"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=account_id,
                )
                stored, error = server.export_reel(db, post_id, "instagram_reel", account_id)
            finally:
                db.close()
            self.assertIsNone(stored)
            self.assertIn("no video", error)


class StudioTests(unittest.TestCase):
    """Reel Studio hub surfaces the existing prepare/media workflow."""

    def test_studio_page_and_navigation(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            page = FakeHandler(path="/studio")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Reel Studio", page.html)
            self.assertIn("Prepare uses Brand voice", page.html)
            self.assertIn('href="/schedule"', page.html)
            self.assertIn("Media library", page.html)
            self.assertIn("Footage", page.html)
            self.assertIn('href="/pipeline"', page.html)

    def test_studio_without_a_page(self):
        with isolated_app():
            page = FakeHandler(path="/studio")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Add a Facebook Page", page.html)

    def test_a_picked_draft_shows_the_preview_on_studio(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                future = (datetime.now(timezone.utc) + timedelta(days=9)).replace(microsecond=0).isoformat()
                post_id = server.insert_post(
                    db, "Studio preview reel", "0123456789abcdef.mp4", "video", None, ["instagram"], future,
                    status="draft", hook="Watch", tags="sunny", account_id=1,
                )
                campaign = server.create_campaign(db, 1, "Launch", "#22AA66")
                server.assign_campaign(db, post_id, campaign, 1)
                db.commit()
            finally:
                db.close()
            original = server.THUMB_DIR
            with tempfile.TemporaryDirectory() as tmp:
                server.THUMB_DIR = Path(tmp)
                try:
                    server.write_thumb(f"cover:{post_id}", b"\xff\xd8" + b"x" * 40)
                    page = FakeHandler(path=f"/studio?draft={post_id}")
                    server.Handler.do_GET(page)
                finally:
                    server.THUMB_DIR = original
            self.assertEqual(page.status, 200)
            self.assertIn('class="panel side-panel"', page.html)
            self.assertIn("Studio preview reel", page.html)
            self.assertIn('class="reel-frame"', page.html)
            self.assertIn("Launch", page.html)
            self.assertIn('name="action" value="assign"', page.html)
            self.assertNotIn(">Open in Studio</a>", page.html)
            self.assertIn(f'href="/studio?draft={post_id}"', page.html)
            self.assertNotIn(f'href="/schedule?post={post_id}"', page.html)
            db = server.connect_db()
            try:
                db.execute("UPDATE post SET frame_ms = '1000,2500' WHERE id = ?", (post_id,))
                db.commit()
            finally:
                db.close()
            original = server.THUMB_DIR
            with tempfile.TemporaryDirectory() as tmp:
                server.THUMB_DIR = Path(tmp)
                try:
                    server.write_thumb(f"frame:{post_id}:0", b"\xff\xd8" + b"x" * 40)
                    server.write_thumb(f"frame:{post_id}:1", b"\xff\xd8" + b"y" * 40)
                    page = FakeHandler(path=f"/studio?draft={post_id}")
                    server.Handler.do_GET(page)
                finally:
                    server.THUMB_DIR = original
            self.assertIn('class="frame-pick"', page.html)


class RepurposeTests(unittest.TestCase):
    """AI-005 writes independent platform variants and links them to the source."""

    def test_repurpose_writes_independent_variants_and_links_the_source(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                source_id = server.insert_post(
                    db, "A long approved blog about shipping.", None, None, None,
                    ["facebook", "instagram"], future, status="draft", account_id=account_id,
                )
                draft_id = server.insert_post(
                    db, "", None, None, None, ["facebook", "instagram"],
                    future, status="draft", account_id=account_id,
                )
                server.save_variants(db, draft_id, 1, {
                    "instagram": {"enabled": True, "caption": "Keep this Instagram caption."},
                })
                server.save_brand_source(
                    db, 1, account_id, "Shipping facts", "product",
                    "Orders ship in two days.",
                )
                seen = []

                def asker(prompt, images):
                    seen.append(prompt)
                    return {
                        "facebook": {"hook": "FB hook", "caption": "Facebook caption."},
                        "instagram": {"hook": "IG hook", "caption": "Instagram caption."},
                    }

                updated, error = server.repurpose_draft(
                    db, draft_id, account_id, "post", source_id, "",
                    ["facebook", "instagram"], asker,
                )
                self.assertIsNone(error)
                self.assertEqual(updated, ["facebook", "instagram"])
                variants = server.list_variants(db, draft_id)
                self.assertEqual(variants["facebook"]["caption"], "Facebook caption.")
                self.assertEqual(variants["instagram"]["caption"], "Instagram caption.")
                self.assertNotEqual(variants["facebook"]["caption"], variants["instagram"]["caption"])
                linked = db.execute(
                    "SELECT repurpose_kind, repurpose_post_id, repurpose_label FROM post WHERE id = ?",
                    (draft_id,),
                ).fetchone()
                self.assertEqual(linked["repurpose_kind"], "post")
                self.assertEqual(linked["repurpose_post_id"], source_id)
                self.assertEqual(linked["repurpose_label"], f"Draft #{source_id}")
                targets = dict(db.execute("SELECT networks FROM post WHERE id = ?", (draft_id,)).fetchone())
                self.assertIn("instagram", targets["networks"].split(","))
                self.assertIn("A long approved blog", seen[0])
                self.assertIn("approved brand facts", seen[0])
                self.assertIn("Approved brand sources:", seen[0])
                self.assertIn("Orders ship in two days", seen[0])
                self.assertIn("Instagram", seen[0])
            finally:
                db.close()

    def test_repurpose_preserves_unselected_variants(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                draft_id = server.insert_post(
                    db, "Source copy.", None, None, None, ["facebook", "instagram"],
                    future, status="draft", account_id=account_id,
                )
                server.save_variants(db, draft_id, 1, {
                    "instagram": {"enabled": True, "caption": "Old Instagram caption."},
                })
                updated, error = server.repurpose_draft(
                    db, draft_id, account_id, "current", None, "",
                    ["facebook"], lambda prompt, images: {
                        "facebook": {"hook": "", "caption": "New Facebook caption."},
                    },
                )
                self.assertIsNone(error)
                self.assertEqual(updated, ["facebook"])
                variants = server.list_variants(db, draft_id)
                self.assertEqual(variants["facebook"]["caption"], "New Facebook caption.")
                self.assertEqual(variants["instagram"]["caption"], "Old Instagram caption.")
            finally:
                db.close()

    def test_repurpose_offers_only_connected_platforms(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = server.save_connection(
                    db,
                    {"id": "plain", "name": "Plain", "access_token": "token"},
                    "user", None,
                )
                self.assertEqual(server.supported_repurpose_networks(db, account_id), ["facebook"])
                future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
                draft_id = server.insert_post(
                    db, "Facebook only source.", None, None, None, ["facebook"],
                    future, status="draft", account_id=account_id,
                )
                updated, error = server.repurpose_draft(
                    db, draft_id, account_id, "current", None, "", ["instagram"],
                    lambda prompt, images: {"instagram": {"caption": "Should not be used"}},
                )
                self.assertIsNone(updated)
                self.assertIn("Choose Facebook", error)
                editor = server.repurpose_editor_html(
                    dict(db.execute("SELECT * FROM post WHERE id = ?", (draft_id,)).fetchone()),
                    [], ["facebook"],
                )
                self.assertIn("Facebook", editor)
                self.assertNotIn("Instagram", editor)
                self.assertNotIn("YouTube", editor)
                self.assertNotIn("LinkedIn", editor)
                self.assertNotIn("Threads", editor)
            finally:
                db.close()

    def test_repurpose_handler_saves_variants_and_redirects(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                source_id = server.insert_post(
                    db, "Handler source text.", None, None, None, ["facebook"],
                    future, status="draft", account_id=account_id,
                )
                draft_id = server.insert_post(
                    db, "", None, None, None, ["facebook", "instagram"],
                    future, status="draft", account_id=account_id,
                )
            finally:
                db.close()
            body = urlencode([
                ("post_id", str(draft_id)),
                ("source_kind", "post"),
                ("source_post_id", str(source_id)),
                ("network_facebook", "on"),
                ("network_instagram", "on"),
            ]).encode()
            handler = FakeHandler(path="/studio/repurpose", body=body)
            with patch("server.ollama_chat", return_value={
                "facebook": {"hook": "FB hook", "caption": "FB handler caption."},
                "instagram": {"hook": "IG hook", "caption": "IG handler caption."},
            }):
                server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            self.assertIn(f"/studio?draft={draft_id}", handler.location)
            db = server.connect_db()
            try:
                variants = server.list_variants(db, draft_id)
                self.assertEqual(variants["facebook"]["caption"], "FB handler caption.")
                self.assertEqual(variants["instagram"]["caption"], "IG handler caption.")
            finally:
                db.close()

    def test_composer_keeps_a_youtube_target_and_shows_it(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                draft_id = server.insert_post(
                    db, "YouTube draft", None, None, None, ["facebook", "youtube"],
                    future, status="draft", account_id=account_id,
                )
                form = {
                    "caption": "YouTube draft", "networks": ["facebook", "youtube"],
                    "when": "schedule", "publish_local": "", "tags": "",
                }
                page = server.render_compose(server.load_connection(db), None, form, draft_id)
                self.assertIn("also targets YouTube", page)
            finally:
                db.close()
            body = urlencode([
                ("post_id", str(draft_id)),
                ("caption", "Edited YouTube draft"),
                ("networks", "facebook"),
                ("when", "schedule"),
                ("publish_local", (datetime.now(server.IST) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")),
            ]).encode()
            handler = FakeHandler(path="/compose", body=body)
            server.Handler.do_POST(handler)
            db = server.connect_db()
            try:
                row = db.execute("SELECT networks FROM post WHERE id = ?", (draft_id,)).fetchone()
                self.assertIn("youtube", (row["networks"] or "").split(","))
            finally:
                db.close()

    def test_youtube_variants_are_stored_when_chosen(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                draft_id = server.insert_post(
                    db, "YouTube source.", None, None, None, ["youtube"],
                    future, status="draft", account_id=account_id,
                )
                server.save_variants(db, draft_id, 1, {
                    "youtube": {"enabled": True, "caption": "YouTube description."},
                })
                self.assertEqual(server.list_variants(db, draft_id)["youtube"]["caption"], "YouTube description.")
            finally:
                db.close()


class CampaignTests(unittest.TestCase):
    """Campaign labels are workspace-scoped."""

    def test_campaign_create_assign_filter_and_delete(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                campaign = server.create_campaign(db, 1, "Launch", "#22AA66", "2099-01-01", "2099-01-31")
                first = server.insert_post(
                    db, "In campaign", None, None, None, ["facebook"],
                    (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat(),
                    status="queued", account_id=account_id,
                )
                server.insert_post(
                    db, "Outside campaign", None, None, None, ["facebook"],
                    (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat(),
                    status="queued", account_id=account_id,
                )
                self.assertTrue(server.assign_campaign(db, first, campaign, 1))
                row = db.execute(
                    """SELECT post.campaign_id, campaign.name AS campaign_name,
                              campaign.color AS campaign_color
                       FROM post LEFT JOIN campaign ON campaign.id = post.campaign_id
                       WHERE post.id = ?""", (first,)
                ).fetchone()
                self.assertEqual(row["campaign_name"], "Launch")
                self.assertEqual(row["campaign_color"], "#22AA66")
            finally:
                db.close()
            page = FakeHandler(path=f"/schedule?view=month&campaign={campaign}")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("In campaign", page.html)
            self.assertNotIn("Outside campaign", page.html)
            db = server.connect_db()
            try:
                self.assertTrue(server.delete_campaign(db, campaign, 1))
                self.assertIsNone(
                    db.execute("SELECT campaign_id FROM post WHERE id = ?", (first,)).fetchone()["campaign_id"]
                )
            finally:
                db.close()

    def test_campaign_is_workspace_scoped(self):
        db = memory_db()
        save_sample_connection(db)
        post = server.insert_post(
            db, "Scoped", None, None, None, ["facebook"],
            "2099-01-01T00:00:00+00:00", status="queued",
        )
        campaign = server.create_campaign(db, 2, "Other workspace")
        self.assertFalse(server.assign_campaign(db, post, campaign, 1))


class ComposeTests(unittest.TestCase):
    def test_text_post_is_facebook_only(self):
        errors = server.validate_compose("Hello", ["facebook"], None, "", True, None)
        self.assertEqual(errors, [])

    def test_instagram_rejects_text_only(self):
        errors = server.validate_compose("Hello", ["instagram"], None, "", True, None)
        self.assertTrue(any("text-only" in item for item in errors))

    def test_instagram_photo_needs_public_url(self):
        errors = server.validate_compose("Hello", ["instagram"], "image", "", True, None)
        self.assertTrue(any("public https" in item for item in errors))

    def test_instagram_accepts_public_photo_and_reel(self):
        photo = server.validate_compose("Hello", ["instagram"], None, "https://cdn.example.com/a.jpg", True, None)
        reel = server.validate_compose("Hello", ["facebook", "instagram"], "video", "", True, None)
        self.assertEqual(photo, [])
        self.assertEqual(reel, [])

    def test_localhost_image_url_is_rejected(self):
        errors = server.validate_compose("Hello", ["facebook"], None, "https://localhost/a.jpg", True, None)
        self.assertTrue(errors)

    def test_past_time_is_rejected(self):
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        errors = server.validate_compose("Hello", ["facebook"], None, "", True, past)
        self.assertTrue(any("past" in item for item in errors))

    def test_composer_generates_caption_with_brand_profile(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.save_brand_profile(db, 1, account_id, {"brand_name": "Jeevan Mantra", "tone": "calm"})
                server.save_brand_source(
                    db, 1, account_id, "Morning routine", "note",
                    "A calm morning routine starts with a glass of water.",
                )
            finally:
                db.close()
            body = urlencode([
                ("caption", ""),
                ("ai_brief", "A calm morning thought"),
                ("networks", "facebook"),
                ("when", "now"),
                ("intent", "generate"),
            ]).encode()
            handler = FakeHandler(path="/compose", body=body)
            with patch("server.ollama_chat", return_value={
                "hook": "Generated hook", "caption": "Generated caption", "tags": ["calm"], "ask": "",
            }) as model:
                server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn("Generated hook", handler.html)
            self.assertIn("Generated caption", handler.html)
            self.assertIn("Draft generated", handler.html)
            self.assertEqual(model.call_count, 1)
            prompt = model.call_args[0][0]
            self.assertIn("Approved brand sources:", prompt)
            self.assertIn("A calm morning routine", prompt)
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM post").fetchone()[0], 0)
            finally:
                db.close()

    def test_publish_now_queues_immediately(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            body = urlencode([
                ("caption", "Publish now"),
                ("networks", "facebook"),
                ("when", "now"),
                ("intent", "publish_now"),
            ]).encode()
            handler = FakeHandler(path="/compose", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            db = server.connect_db()
            try:
                row = db.execute(
                    "SELECT status, publish_at FROM post WHERE caption = 'Publish now'"
                ).fetchone()
            finally:
                db.close()
            self.assertEqual(row["status"], "queued")
            self.assertIsNotNone(server.parse_iso(row["publish_at"]))
            self.assertLess(
                abs((server.parse_iso(row["publish_at"]) - datetime.now(timezone.utc)).total_seconds()),
                120,
            )

    def test_composer_shows_platform_previews(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            page = FakeHandler(path="/compose")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("YouTube Shorts", page.html)
            self.assertNotIn('data-platform="linkedin"', page.html)
            self.assertNotIn("data-platform=\"x\"", page.html)
            self.assertIn("preview-platform", page.html)
            self.assertIn("split-button", page.html)
            self.assertIn('value="publish_now">Publish now</button>', page.html)

    def test_india_time_converts_to_utc(self):
        stored = server.parse_ist_local("2026-10-21T18:30")
        self.assertEqual(stored, "2026-10-21T13:00:00+00:00")
        self.assertEqual(server.ist_input_value(stored), "2026-10-21T18:30")

    def test_multipart_form(self):
        boundary = "----TestBoundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="caption"\r\n\r\n'
            "Hello\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="networks"\r\n\r\n'
            "facebook\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="networks"\r\n\r\n'
            "instagram\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="media"; filename="clip.mp4"\r\n'
            "Content-Type: video/mp4\r\n\r\n"
        ).encode() + b"\x00\x01video" + f"\r\n--{boundary}--\r\n".encode()
        fields, upload = server.parse_request_body(f"multipart/form-data; boundary={boundary}", body)
        self.assertEqual(fields["caption"], ["Hello"])
        self.assertEqual(fields["networks"], ["facebook", "instagram"])
        self.assertEqual(upload["filename"], "clip.mp4")
        self.assertEqual(upload["data"], b"\x00\x01video")


class AnalyticsCacheTests(unittest.TestCase):
    def store(self, payload, fetched_at):
        db = memory_db()
        db.execute(
            "INSERT INTO metric_snapshot (id, payload_json, fetched_at) VALUES (1, ?, ?)",
            (json.dumps(payload), fetched_at),
        )
        return db

    def test_network_failure_is_retried(self):
        fetched = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0).isoformat()
        payload = {
            "facebook": {"errors": ["[Errno -3] Temporary failure in name resolution"]},
            "instagram": {"errors": []},
            "errors": [],
        }
        self.assertTrue(server.analytics_stale(self.store(payload, fetched)))

    def test_fresh_success_stays_cached(self):
        fetched = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        payload = {"facebook": {"followers": 4, "errors": []}, "instagram": {"errors": []}, "errors": []}
        self.assertFalse(server.analytics_stale(self.store(payload, fetched)))


class QueueTests(unittest.TestCase):
    def test_claim_publishes_due_once_and_leaves_future(self):
        db = memory_db()
        due = server.insert_post(db, "now", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")
        future = server.insert_post(db, "later", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00")
        seen = []

        def publisher(connection, post_id):
            seen.append(post_id)
            server.mark_delivery(connection, post_id, "facebook", "published", remote_id="remote")
            server.sync_post_status(connection, post_id)

        server.run_due(db, publisher)
        server.run_due(db, publisher)
        self.assertEqual(seen, [due])
        future_status = db.execute("SELECT status FROM post WHERE id = ?", (future,)).fetchone()["status"]
        self.assertEqual(future_status, "queued")
        due_status = db.execute("SELECT status FROM post WHERE id = ?", (due,)).fetchone()["status"]
        self.assertEqual(due_status, "published")

    def test_cancel_and_retry(self):
        db = memory_db()
        post_id = server.insert_post(db, "Hello", None, None, None, ["facebook", "instagram"], "2099-01-01T00:00:00+00:00")
        self.assertTrue(server.cancel_post(db, post_id))
        self.assertFalse(server.cancel_post(db, post_id))
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "cancelled")

        failed = server.insert_post(db, "Again", None, None, None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(db, failed, "facebook", "published", remote_id="ok")
        server.mark_delivery(db, failed, "instagram", "failed", error="nope")
        self.assertEqual(server.sync_post_status(db, failed), "failed")
        self.assertTrue(server.retry_post(db, failed))
        rows = db.execute("SELECT network, status FROM delivery WHERE post_id = ? ORDER BY network", (failed,)).fetchall()
        self.assertEqual([(row["network"], row["status"]) for row in rows], [("facebook", "published"), ("instagram", "queued")])
        post = db.execute("SELECT status, publish_at FROM post WHERE id = ?", (failed,)).fetchone()
        self.assertEqual(post["status"], "queued")
        self.assertGreater(post["publish_at"], "2020-01-01T00:00:00+00:00")

    def test_a_draft_can_be_discarded(self):
        db = memory_db()
        post_id = server.insert_post(db, "idea", None, None, None, ["facebook"], server.now_iso(), status="draft")
        self.assertTrue(server.cancel_post(db, post_id))
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "cancelled")
        self.assertFalse(server.cancel_post(db, post_id))

    def test_published_post_cannot_be_cancelled(self):
        db = memory_db()
        post_id = server.insert_post(db, "Live", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(db, post_id, "facebook", "published", remote_id="remote")
        self.assertEqual(server.sync_post_status(db, post_id), "published")
        self.assertFalse(server.cancel_post(db, post_id))
        row = db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()
        delivery = db.execute("SELECT status FROM delivery WHERE post_id = ?", (post_id,)).fetchone()
        self.assertEqual(row["status"], "published")
        self.assertEqual(delivery["status"], "published")

    def test_a_post_left_publishing_is_tried_again(self):
        db = memory_db()
        post_id = server.insert_post(db, "now", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")
        self.assertEqual(server.claim_due(db, server.now_iso()), [post_id])
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "publishing")
        seen = []

        def publisher(connection, claimed_id):
            seen.append(claimed_id)
            server.mark_delivery(connection, claimed_id, "facebook", "published", remote_id="remote")
            server.sync_post_status(connection, claimed_id)

        server.run_due(db, publisher)
        server.run_due(db, publisher)
        self.assertEqual(seen, [post_id])
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "published")

    def test_publish_skips_a_network_that_already_went_out(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", "video.mp4", "video", None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb1")
        calls = []

        def facebook(*_args):
            calls.append("facebook")
            return "fb"

        def instagram(_post, _token, _ig_id, container_id=None, on_container=None, db=None):
            calls.append("instagram")
            return "ig-remote", container_id

        with patch("server.publish_facebook", facebook), patch("server.publish_instagram", instagram):
            server.publish_claimed(db, post_id)
        self.assertEqual(calls, ["instagram"])
        rows = db.execute(
            "SELECT network, status FROM delivery WHERE post_id = ? ORDER BY network",
            (post_id,),
        ).fetchall()
        self.assertEqual([(row["network"], row["status"]) for row in rows], [("facebook", "published"), ("instagram", "published")])

    def test_one_network_failing_still_tries_the_other(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", "video.mp4", "video", None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        calls = []

        def facebook(*_args):
            calls.append("facebook")
            raise RuntimeError("facebook down")

        def instagram(_post, _token, _ig_id, container_id=None, on_container=None, db=None):
            calls.append("instagram")
            return "ig-remote", container_id

        with patch("server.publish_facebook", facebook), patch("server.publish_instagram", instagram):
            server.publish_claimed(db, post_id)
        self.assertEqual(sorted(calls), ["facebook", "instagram"])
        rows = {
            row["network"]: row["status"]
            for row in db.execute("SELECT network, status FROM delivery WHERE post_id = ?", (post_id,))
        }
        self.assertEqual(rows["facebook"], "failed")
        self.assertEqual(rows["instagram"], "published")
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "failed")

    def test_a_failed_publish_stores_a_scrubbed_error(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")

        def explode(*_args):
            raise RuntimeError("access_token=page-token EAABFAKETOKEN")

        with patch("server.publish_facebook", explode):
            server.publish_claimed(db, post_id)
        row = db.execute("SELECT status, error FROM delivery WHERE post_id = ?", (post_id,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertNotIn("page-token", row["error"])
        self.assertNotIn("EAABFAKETOKEN", row["error"])
        self.assertIn("[redacted]", row["error"])

    def test_edit_keeps_only_queued_rows(self):
        db = memory_db()
        post_id = server.insert_post(db, "Hello", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00")
        self.assertTrue(
            server.update_queued_post(
                db,
                post_id,
                "Changed",
                None,
                None,
                None,
                ["facebook", "instagram"],
                "2099-06-01T00:00:00+00:00",
            )
        )
        caption = db.execute("SELECT caption FROM post WHERE id = ?", (post_id,)).fetchone()["caption"]
        networks = [row["network"] for row in db.execute("SELECT network FROM delivery WHERE post_id = ? ORDER BY network", (post_id,))]
        self.assertEqual(caption, "Changed")
        self.assertEqual(networks, ["facebook", "instagram"])

    def test_scrub_hides_tokens(self):
        self.assertNotIn("EAAB123secret", server.scrub("failed EAAB123secret access_token=abc123"))
        self.assertIn("[redacted]", server.scrub("access_token=abc123"))


class AttemptTests(unittest.TestCase):
    """The per-delivery attempt ledger protects the crash window."""

    def _post(self, db, networks=("facebook",)):
        save_sample_connection(db)
        return server.insert_post(
            db, "Hi", None, None, None, list(networks),
            "2020-01-01T00:00:00+00:00",
        )

    def test_success_writes_a_published_attempt(self):
        db = memory_db()
        post_id = self._post(db)
        with patch("server.publish_facebook", return_value="remote-1"):
            server.publish_claimed(db, post_id)
        row = attempts.latest(db, post_id, "facebook")
        self.assertEqual(row["phase"], attempts.PUBLISHED)
        self.assertEqual(row["remote_id"], "remote-1")

    def test_ambiguous_timeout_stops_automatic_retry(self):
        db = memory_db()
        post_id = self._post(db)
        calls = []

        def timeout(*_args, **_kwargs):
            calls.append("facebook")
            raise RuntimeError("timed out")

        with patch("server.publish_facebook", timeout):
            server.publish_claimed(db, post_id)
            server.publish_claimed(db, post_id)
        self.assertEqual(calls, ["facebook"])
        delivery = db.execute(
            "SELECT status, error_kind FROM delivery WHERE post_id = ?", (post_id,)
        ).fetchone()
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["error_kind"], "uncertain")
        row = attempts.latest(db, post_id, "facebook")
        self.assertEqual(row["phase"], attempts.UNCERTAIN)

    def test_manual_retry_supersedes_an_uncertain_attempt(self):
        db = memory_db()
        post_id = self._post(db)
        with patch("server.publish_facebook", side_effect=RuntimeError("timed out")):
            server.publish_claimed(db, post_id)
        self.assertTrue(server.retry_post(db, post_id))
        row = attempts.latest(db, post_id, "facebook")
        self.assertEqual(row["phase"], attempts.SUPERSEDED)
        with patch("server.publish_facebook", return_value="remote-2"):
            server.publish_claimed(db, post_id)
        delivery = db.execute(
            "SELECT status, remote_id FROM delivery WHERE post_id = ?", (post_id,)
        ).fetchone()
        self.assertEqual((delivery["status"], delivery["remote_id"]), ("published", "remote-2"))

    def test_remote_started_attempt_blocks_a_republish(self):
        db = memory_db()
        post_id = self._post(db)
        attempt_id = attempts.start(db, 1, post_id, "facebook")
        attempts.mark_remote_started(db, attempt_id)
        calls = []
        with patch("server.publish_facebook", side_effect=lambda *_a: calls.append("call")):
            server.publish_claimed(db, post_id)
        self.assertEqual(calls, [])
        delivery = db.execute(
            "SELECT status, error_kind FROM delivery WHERE post_id = ?", (post_id,)
        ).fetchone()
        self.assertEqual((delivery["status"], delivery["error_kind"]), ("failed", "uncertain"))

    def test_published_attempt_is_recovered_without_a_second_call(self):
        db = memory_db()
        post_id = self._post(db)
        attempt_id = attempts.start(db, 1, post_id, "facebook")
        attempts.mark_published(db, attempt_id, remote_id="remote-recovered")
        with patch("server.publish_facebook", side_effect=AssertionError("must not call")):
            server.publish_claimed(db, post_id)
        delivery = db.execute(
            "SELECT status, remote_id FROM delivery WHERE post_id = ?", (post_id,)
        ).fetchone()
        self.assertEqual((delivery["status"], delivery["remote_id"]), ("published", "remote-recovered"))


class QueueDashboardTests(unittest.TestCase):
    def test_queue_shows_delivery_state_attempt_and_retry(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Queue caption", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", account_id=account_id,
                )
                server.mark_delivery(
                    db, post_id, "facebook", "failed",
                    error="The last publish attempt is unknown.",
                    error_kind="uncertain", next_attempt_at=None,
                )
                attempt_id = attempts.start(db, 1, post_id, "facebook")
                attempts.mark_remote_started(db, attempt_id)
                attempts.mark_failed(db, attempt_id, "timed out", "uncertain", attempts.UNCERTAIN)
            finally:
                db.close()
            handler = FakeHandler(path="/queue?status=all")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn("Queue caption", handler.html)
            self.assertIn("Retry facebook", handler.html)
            self.assertIn("Cancel facebook", handler.html)
            self.assertIn("uncertain", handler.html)
            self.assertIn("Publishing queue", handler.html)

    def test_analytics_range_selector(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            page = FakeHandler(path="/?range=7")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("7 days", page.html)
            self.assertIn("90 days", page.html)
            self.assertIn("range=7", page.html)

    def test_insights_leaves_the_overview_to_today(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                upcoming = server.insert_post(
                    db, "Upcoming caption", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", account_id=account_id, status="queued",
                )
                server.insert_post(
                    db, "Draft caption", None, None, None, ["facebook"],
                    "2099-01-02T00:00:00+00:00", account_id=account_id, status="draft",
                )
                auth.audit(db, 1, None, "publish_success", f"{upcoming}:facebook", "remote-1", "")
            finally:
                db.close()
            handler = FakeHandler(path="/insights")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertNotIn("Workspace overview", handler.html)
            self.assertNotIn("Recent activity", handler.html)
            self.assertNotIn("saved ", handler.html)
            today = FakeHandler(path="/")
            server.Handler.do_GET(today)
            self.assertEqual(today.status, 200)

    def test_today_upcoming_rows_show_thumbnails(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                media = "0123456789abcdef.mp4"
                (server.MEDIA_DIR / media).write_bytes(b"video")
                server.write_thumb("media:" + media, b"\xff\xd8" + b"x" * 40)
                still = server.thumb_file("media:" + media)
                video_post = server.insert_post(
                    db, "Reel with a frame", media, "video", None, ["instagram"],
                    (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat(),
                    account_id=account_id, status="queued",
                )
                text_post = server.insert_post(
                    db, "Text only", None, None, None, ["facebook"],
                    (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat(),
                    account_id=account_id, status="queued",
                )
                auth.audit(db, 1, None, "publish_success", f"{video_post}:facebook", "remote-1", "")
                auth.audit(db, 1, None, "publish_failed", "999:instagram", "gone", "")
            finally:
                db.close()
            handler = FakeHandler(path="/")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn(f"/thumbs/{still}", handler.html)
            self.assertIn("Reel with a frame", handler.html)
            self.assertIn("Text only", handler.html)
            self.assertIn('class="reel next-row', handler.html)

    def test_home_shows_needs_attention_for_failed_posts(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Needs attention", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", account_id=account_id,
                )
                server.mark_delivery(db, post_id, "facebook", "failed", error="bad", error_kind="permanent")
                server.sync_post_status(db, post_id)
            finally:
                db.close()
            handler = FakeHandler(path="/insights")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn("Needs attention", handler.html)
            self.assertIn("/queue?status=failed", handler.html)

    def test_cancel_one_destination_keeps_the_other(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Two networks", "video.mp4", "video", None, ["facebook", "instagram"],
            "2099-01-01T00:00:00+00:00", status="queued",
        )
        self.assertTrue(server.cancel_delivery(db, post_id, "facebook"))
        rows = {
            row["network"]: row["status"]
            for row in db.execute("SELECT network, status FROM delivery WHERE post_id = ?", (post_id,))
        }
        self.assertEqual(rows["facebook"], "cancelled")
        self.assertEqual(rows["instagram"], "queued")
        self.assertEqual(
            db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"],
            "queued",
        )
        self.assertTrue(server.cancel_delivery(db, post_id, "instagram"))
        self.assertEqual(
            db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"],
            "cancelled",
        )
        self.assertFalse(server.cancel_delivery(db, post_id, "facebook"))

    def test_queue_status_filter(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                failed = server.insert_post(
                    db, "Failed queue item", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", account_id=account_id,
                )
                published = server.insert_post(
                    db, "Published queue item", None, None, None, ["facebook"],
                    "2099-01-02T00:00:00+00:00", account_id=account_id,
                )
                server.mark_delivery(db, failed, "facebook", "failed", error="bad", error_kind="permanent")
                server.mark_delivery(db, published, "facebook", "published", remote_id="remote")
                server.sync_post_status(db, failed)
                server.sync_post_status(db, published)
            finally:
                db.close()
            handler = FakeHandler(path="/queue?status=failed")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn("Failed queue item", handler.html)
            self.assertNotIn("Published queue item", handler.html)


class ObjectStoreTests(unittest.TestCase):
    """INF-003 content-addressed media objects and serving fallback."""

    def test_local_store_deduplicates_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = object_store.LocalObjectStore(tmp)
            first = store.put_bytes(b"same bytes")
            second = store.put_bytes(b"same bytes")
            self.assertEqual(first, second)
            self.assertTrue(store.exists(first))
            self.assertTrue(store.verify(first))
            self.assertEqual(store.read(first), b"same bytes")
            self.assertFalse(store.verify("0" * 64))
            with self.assertRaises(ValueError):
                store.path("../escape")

    def test_media_falls_back_to_the_object_store(self):
        with tempfile.TemporaryDirectory() as objects, isolated_app():
            store = object_store.LocalObjectStore(objects)
            saved = object_store.STORE
            object_store.STORE = store
            try:
                data = b"\xff\xd8\xff\xe0" + b"object" * 5
                key = store.put_bytes(data)
                db = server.connect_db()
                try:
                    account_id = save_sample_connection(db)
                    server.remember_media(
                        db, "eeeeeeeeeeeeeeee.jpg", account_id,
                        kind="image", size=len(data), sha256=key,
                    )
                finally:
                    db.close()
                self.assertFalse((server.MEDIA_DIR / "eeeeeeeeeeeeeeee.jpg").exists())
                page = FakeHandler(path="/media/eeeeeeeeeeeeeeee.jpg")
                server.Handler.do_GET(page)
                self.assertEqual(page.status, 200)
                self.assertEqual(page.file.read_bytes(), data)
            finally:
                object_store.STORE = saved


class LibraryTests(unittest.TestCase):
    def _image(self):
        return b"\xff\xd8\xff\xe0" + b"0" * 20

    def test_library_lists_tags_and_deletes(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
                name = "aaaaaaaaaaaaaaaa.jpg"
                (server.MEDIA_DIR / name).write_bytes(self._image())
                server.remember_media(db, name, account_id, kind="image", size=24, sha256="abc", tags="launch")
            finally:
                db.close()
            page = FakeHandler(path="/library")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn(name, page.html)
            self.assertIn("launch", page.html)

            tagged = FakeHandler(path="/library/tag", body=urlencode({"name": name, "tags": "product, launch"}).encode())
            server.Handler.do_POST(tagged)
            self.assertEqual(tagged.status, 302)
            db = server.connect_db()
            try:
                self.assertEqual(
                    db.execute("SELECT tags FROM media_file WHERE name = ?", (name,)).fetchone()[0],
                    "product,launch",
                )
            finally:
                db.close()

            deleted = FakeHandler(path="/library/delete", body=urlencode({"name": name}).encode())
            server.Handler.do_POST(deleted)
            self.assertEqual(deleted.status, 302)
            self.assertFalse((server.MEDIA_DIR / name).exists())

    def test_library_upload_is_validated_and_deduplicated(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            image = {"filename": "one.jpg", "data": self._image(), "type": "image/jpeg"}
            handler = FakeHandler(path="/library/upload")
            server.Handler.handle_library_upload(handler, {"tags": ["launch"]}, [image, dict(image)])
            self.assertEqual(handler.status, 302)
            db = server.connect_db()
            try:
                rows = db.execute("SELECT name, kind, size, sha256, tags FROM media_file").fetchall()
            finally:
                db.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "image")
            self.assertEqual(rows[0]["tags"], "launch")
            self.assertEqual(len(rows[0]["sha256"]), 64)

    def test_library_rejects_disguised_content(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            bad = {"filename": "bad.jpg", "data": b"<html>not an image</html>", "type": "image/jpeg"}
            handler = FakeHandler(path="/library/upload")
            server.Handler.handle_library_upload(handler, {"tags": [""]}, [bad])
            self.assertEqual(handler.status, 302)
            self.assertIn("could not be imported", unquote(handler.location))
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM media_file").fetchone()[0], 0)
            finally:
                db.close()

    def test_one_bad_file_does_not_fail_the_batch(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            good = {"filename": "good.jpg", "data": self._image(), "type": "image/jpeg"}
            bad = {"filename": "bad.jpg", "data": b"<html>not an image</html>", "type": "image/jpeg"}
            handler = FakeHandler(path="/library/upload")
            server.Handler.handle_library_upload(handler, {"tags": ["launch"]}, [good, bad])
            self.assertEqual(handler.status, 302)
            note = unquote(handler.location)
            self.assertIn("Uploaded 1 file", note)
            self.assertIn("1 file could not be imported", note)
            db = server.connect_db()
            try:
                rows = db.execute("SELECT name, tags FROM media_file").fetchall()
            finally:
                db.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["tags"], "launch")

    def test_library_shows_media_metadata(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
                name = "bbbbbbbbbbbbbbbb.mp4"
                (server.MEDIA_DIR / name).write_bytes(b"fake-video")
                server.remember_media(
                    db, name, account_id, kind="video", size=10, sha256="def",
                    tags="", width=1080, height=1920, duration_ms=12500,
                )
            finally:
                db.close()
            page = FakeHandler(path="/library")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("1080×1920", page.html)
            self.assertIn("12.5s", page.html)


class BackupTests(unittest.TestCase):
    """INF-006: backups are verified and media is snapshotted."""

    def test_database_backup_and_media_snapshot_verify(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.insert_post(
                    db, "Backup me", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00",
                )
            finally:
                db.close()
            server.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            (server.MEDIA_DIR / "cccccccccccccccc.mp4").write_bytes(b"video-bytes")
            path = server.backup_database(force=True)
            self.assertIsNotNone(path)
            self.assertFalse(Path(str(path) + "-wal").exists())
            self.assertFalse(Path(str(path) + "-shm").exists())
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            finally:
                connection.close()
            checked = server.verify_sqlite_backup(path)
            self.assertTrue(checked["ok"], checked["issues"])
            self.assertEqual(checked["counts"]["post"], 1)
            self.assertEqual(checked["counts"]["connection"], 1)
            snapshots = list(server.BACKUP_DIR.glob("media-*"))
            self.assertEqual(len(snapshots), 1)
            self.assertTrue((snapshots[0] / "cccccccccccccccc.mp4").is_file())
            self.assertEqual((snapshots[0] / "cccccccccccccccc.mp4").read_bytes(), b"video-bytes")
            manifest = json.loads((snapshots[0] / "manifest.json").read_text())
            self.assertEqual(manifest["files"], 1)
            self.assertTrue(backup_verify.verify_database(path)["ok"])
            self.assertTrue(backup_verify.verify_media(snapshots[0])["ok"])

    def test_a_broken_backup_fails_verification(self):
        with isolated_app():
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            broken = server.BACKUP_DIR / "broken.sqlite"
            broken.write_bytes(b"not a database")
            result = server.verify_sqlite_backup(broken)
            self.assertFalse(result["ok"])
            self.assertTrue(result["issues"])

    def test_a_backup_without_core_tables_fails_verification(self):
        with isolated_app():
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            empty = server.BACKUP_DIR / "empty.sqlite"
            connection = sqlite3.connect(empty)
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
            connection.commit()
            connection.close()
            result = backup_verify.verify_database(empty)
            self.assertFalse(result["ok"])
            self.assertTrue(any("post table is missing" in item for item in result["issues"]))


class PlannerTests(unittest.TestCase):
    def test_draft_is_not_published(self):
        db = memory_db()
        draft = server.insert_post(db, "idea", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00", status="draft")
        seen = []
        server.run_due(db, lambda connection, post_id: seen.append(post_id))
        self.assertEqual(seen, [])
        status = db.execute("SELECT status FROM post WHERE id = ?", (draft,)).fetchone()["status"]
        self.assertEqual(status, "draft")

    def test_duplicate_stays_a_draft(self):
        db = memory_db()
        original = server.insert_post(db, "Hello", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00")
        copy_id = server.duplicate_post(db, original)
        copy = db.execute("SELECT status, caption FROM post WHERE id = ?", (copy_id,)).fetchone()
        self.assertEqual(copy["status"], "draft")
        self.assertEqual(copy["caption"], "Hello")
        deliveries = db.execute("SELECT COUNT(*) AS n FROM delivery WHERE post_id = ?", (copy_id,)).fetchone()["n"]
        self.assertEqual(deliveries, 0)

    def test_next_slot_skips_times_already_passed(self):
        moment = datetime(2026, 10, 21, 12, 0, tzinfo=server.IST)
        found = server.next_slot(["09:00", "18:00"], now=moment)
        self.assertEqual(found.strftime("%Y-%m-%d %H:%M"), "2026-10-21 18:00")

    def test_best_times_rank_stronger_hours(self):
        posts = [
            {"when": "05 Oct 2026, 19:00 IST", "likes": 10, "comments": 2},
            {"when": "12 Oct 2026, 19:00 IST", "likes": 8, "comments": 1},
            {"when": "07 Oct 2026, 08:00 IST", "likes": 1, "comments": 0},
        ]
        labels, weekdays = server.best_time_summary(posts)
        self.assertEqual(labels[0], "Mon 19:00")
        self.assertIn(0, weekdays)

    def test_reel_folder_stays_inside_home(self):
        root, error = server.safe_reel_root("/tmp")
        self.assertIsNone(root)
        self.assertTrue(error)

    def test_slots_parse_clock_times(self):
        self.assertEqual(server.parse_slots("10:00 and 18:00, 10:00"), ["10:00", "18:00"])

    def test_eight_tags_is_the_limit(self):
        tags = server.clean_tags("One, two three four five six seven eight nine!")
        self.assertEqual(tags, ["one", "two", "three", "four", "five", "six", "seven", "eight"])

    def test_a_broken_reel_file_does_not_hide_the_folder(self):
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            parent = Path(tmp)
            inbox = parent / "inbox"
            inbox.mkdir()
            (inbox / "good.mp4").write_bytes(b"good")
            (inbox / "broken.mp4").symlink_to(parent / "missing.mp4")
            outside = parent / "outside.mp4"
            outside.write_bytes(b"secret")
            (inbox / "linked.mp4").symlink_to(outside)
            names, error = server.list_reels(str(inbox))
        self.assertIsNone(error)
        self.assertEqual(names, ["good.mp4"])


class MusicTests(unittest.TestCase):
    def test_music_folder_stays_inside_home(self):
        root, error = server.safe_music_root("/tmp")
        self.assertIsNone(root)
        self.assertTrue(error)

    def test_volume_stays_between_zero_and_full(self):
        self.assertEqual(server.parse_volume("150", 80), 100)
        self.assertEqual(server.parse_volume("-4", 80), 0)
        self.assertEqual(server.parse_volume("nope", 40), 40)
        self.assertEqual(server.parse_volume("35", 80), 35)

    def test_tracks_rotate_in_name_order(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            root = Path(tmp)
            (root / "b.mp3").write_bytes(b"b")
            (root / "a.wav").write_bytes(b"a")
            (root / "note.txt").write_bytes(b"no")
            first = server.choose_track(root, db)
            server.advance_track(db, root)
            second = server.choose_track(root, db)
            server.advance_track(db, root)
            third = server.choose_track(root, db)
        self.assertEqual(first.name, "a.wav")
        self.assertEqual(second.name, "b.mp3")
        self.assertEqual(third.name, "a.wav")

    def test_song_label_is_escaped_on_the_draft(self):
        db = memory_db()
        post_id = server.insert_post(
            db, "", None, "video", None, ["instagram"], server.now_iso(), status="draft", audio_label="<script>"
        )
        html = server.render_schedule(server.list_posts(db), selected_id=post_id)
        self.assertIn("Music: &lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_make_draft_mixes_the_next_song(self):
        if server.shutil.which("ffmpeg") is None or server.shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg is not available")
        db = memory_db()
        created = []
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            root = Path(tmp)
            reels = root / "reels"
            songs = root / "songs"
            reels.mkdir()
            songs.mkdir()
            video = reels / "clip.mp4"
            subprocess_ok = __import__("subprocess").run(
                [
                    "ffmpeg", "-nostdin", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=320x568:d=1:r=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(video),
                ],
                check=False, capture_output=True, timeout=30,
            )
            self.assertEqual(subprocess_ok.returncode, 0, subprocess_ok.stderr[-200:])
            for name, freq in (("beta.wav", "660"), ("alpha.wav", "880")):
                tone = __import__("subprocess").run(
                    ["ffmpeg", "-nostdin", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=2", str(songs / name)],
                    check=False, capture_output=True, timeout=30,
                )
                self.assertEqual(tone.returncode, 0)
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_dir", str(songs))
            server.state_set(db, "music_volume", "70")
            server.state_set(db, "video_volume", "20")
            server.state_set(db, "music_mix", "1")
            try:
                with patch("server.reel_frame_hash", return_value=""):
                    post_id, error = server.make_reel_draft(db, "clip.mp4")
                    self.assertIsNone(error)
                    row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
                    created.append(row["media_path"])
                    self.assertEqual(row["status"], "draft")
                    self.assertEqual(row["networks"], "facebook,instagram")
                    self.assertIn("alpha.wav", row["audio_label"])
                    self.assertIn("music 70", row["audio_label"])
                    mixed = server.MEDIA_DIR / row["media_path"]
                    self.assertTrue(server.file_has_audio(mixed))
                    self.assertLess(abs(server.media_seconds(mixed) - 1), 0.4)
                    again, again_error = server.make_reel_draft(db, "clip.mp4")
                self.assertIsNone(again_error)
                second = db.execute("SELECT media_path, audio_label FROM post WHERE id = ?", (again,)).fetchone()
                created.append(second["media_path"])
                self.assertIn("beta.wav", second["audio_label"])
            finally:
                for name in created:
                    path = server.MEDIA_DIR / name
                    if path.is_file():
                        path.unlink()

    def test_unset_music_folder_copies_without_mixing(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            (reels / "clip.mp4").write_bytes(b"copied-video")
            server.state_set(db, "reel_inbox", str(reels))
            post_id, error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(error)
            row = db.execute("SELECT status, audio_label, media_path FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(row["status"], "draft")
            self.assertEqual(row["audio_label"], "")
            self.assertEqual((server.MEDIA_DIR / row["media_path"]).read_bytes(), b"copied-video")
            self.assertIsNone(server.state_get(db, "music_next"))

    def test_empty_music_folder_does_not_advance_or_draft(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            reels = Path(tmp) / "reels"
            songs = Path(tmp) / "songs"
            reels.mkdir()
            songs.mkdir()
            (reels / "clip.mp4").write_bytes(b"video")
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_dir", str(songs))
            server.state_set(db, "music_next", "0")
            server.state_set(db, "music_mix", "1")
            post_id, error = server.make_reel_draft(db, "clip.mp4")
        self.assertIsNone(post_id)
        self.assertIn("no audio", error)
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"], 0)
        self.assertEqual(server.state_get(db, "music_next"), "0")

    def test_both_volumes_at_zero_are_rejected(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            reels = Path(tmp) / "reels"
            songs = Path(tmp) / "songs"
            reels.mkdir()
            songs.mkdir()
            (reels / "clip.mp4").write_bytes(b"video")
            (songs / "alpha.wav").write_bytes(b"song")
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_dir", str(songs))
            server.state_set(db, "music_volume", "0")
            server.state_set(db, "video_volume", "0")
            server.state_set(db, "music_next", "0")
            server.state_set(db, "music_mix", "1")
            post_id, error = server.make_reel_draft(db, "clip.mp4")
        self.assertIsNone(post_id)
        self.assertIn("volume", error)
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"], 0)
        self.assertEqual(server.state_get(db, "music_next"), "0")

    def test_a_failed_mix_does_not_advance_or_draft(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            reels = Path(tmp) / "reels"
            songs = Path(tmp) / "songs"
            reels.mkdir()
            songs.mkdir()
            (reels / "clip.mp4").write_bytes(b"not a video")
            (songs / "alpha.wav").write_bytes(b"not a song")
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_dir", str(songs))
            server.state_set(db, "music_next", "0")
            server.state_set(db, "music_mix", "1")
            post_id, error = server.make_reel_draft(db, "clip.mp4")
        self.assertIsNone(post_id)
        self.assertEqual(error, "Could not mix the song into that video.")
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"], 0)
        self.assertEqual(server.state_get(db, "music_next"), "0")

    def test_missing_ffmpeg_is_named(self):
        with temp_media(), patch("server.shutil.which", return_value=None):
            stored, error = server.mix_into_media(Path("clip.mp4"), Path("song.wav"), 80, 40)
        self.assertIsNone(stored)
        self.assertEqual(error, "ffmpeg is not available.")

    def test_an_oversized_reel_is_rejected_before_mixing(self):
        db = memory_db()
        original = server.MAX_UPLOAD
        server.MAX_UPLOAD = 8
        try:
            with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
                reels = Path(tmp) / "reels"
                songs = Path(tmp) / "songs"
                reels.mkdir()
                songs.mkdir()
                (reels / "clip.mp4").write_bytes(b"0123456789")
                (songs / "alpha.wav").write_bytes(b"song")
                server.state_set(db, "reel_inbox", str(reels))
                server.state_set(db, "music_dir", str(songs))
                server.state_set(db, "music_next", "0")
                post_id, error = server.make_reel_draft(db, "clip.mp4")
        finally:
            server.MAX_UPLOAD = original
        self.assertIsNone(post_id)
        self.assertIn("100 MB", error)
        self.assertEqual(server.state_get(db, "music_next"), "0")
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"], 0)

    def test_a_file_outside_the_reel_folder_is_rejected(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            parent = Path(tmp)
            reels = parent / "reels"
            reels.mkdir()
            outside = parent / "secret.mp4"
            outside.write_bytes(b"secret")
            (reels / "linked.mp4").symlink_to(outside)
            server.state_set(db, "reel_inbox", str(reels))
            slipped, slipped_error = server.make_reel_draft(db, "linked.mp4")
            escaped, escaped_error = server.make_reel_draft(db, "../secret.mp4")
        self.assertIsNone(slipped)
        self.assertIsNone(escaped)
        self.assertTrue(slipped_error)
        self.assertTrue(escaped_error)
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"], 0)

    def test_replacing_the_video_clears_the_song_label(self):
        db = memory_db()
        label = "alpha.wav · music 80 · original 40"
        post_id = server.insert_post(
            db, "cap", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["instagram"], server.now_iso(), status="draft", audio_label=label
        )
        server.update_saved_post(
            db, post_id, "cap", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["instagram"], server.now_iso(), "", "draft"
        )
        kept = db.execute("SELECT audio_label FROM post WHERE id = ?", (post_id,)).fetchone()["audio_label"]
        self.assertEqual(kept, label)
        server.update_saved_post(
            db, post_id, "cap", "bbbbbbbbbbbbbbbb.mp4", "video", None, ["instagram"], server.now_iso(), "", "draft"
        )
        cleared = db.execute("SELECT audio_label, media_path FROM post WHERE id = ?", (post_id,)).fetchone()
        self.assertEqual(cleared["audio_label"], "")
        self.assertEqual(cleared["media_path"], "bbbbbbbbbbbbbbbb.mp4")

    def test_duplicate_keeps_the_song_and_the_file(self):
        db = memory_db()
        label = "alpha.wav · music 80 · original 40"
        original = server.insert_post(
            db, "Hello", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["instagram"], server.now_iso(), status="draft", audio_label=label
        )
        copy_id = server.duplicate_post(db, original)
        copy = db.execute("SELECT status, media_path, audio_label FROM post WHERE id = ?", (copy_id,)).fetchone()
        self.assertEqual(copy["status"], "draft")
        self.assertEqual(copy["media_path"], "aaaaaaaaaaaaaaaa.mp4")
        self.assertEqual(copy["audio_label"], label)

    def test_song_choice_can_be_random_or_matched_to_the_reel(self):
        page = server.render_workshop(None, [], None, None, [], None, False)
        self.assertIn('name="music_mix" value="1"', page)
        self.assertNotIn('name="music_mix" value="1" checked', page)
        self.assertIn("Mix a song into each reel", page)
        self.assertIn("Reels keep the audio they already have", page)
        self.assertIn('name="music_mode" value="order" checked', page)
        self.assertIn('name="music_mode" value="random"', page)
        self.assertIn('name="music_mode" value="match"', page)
        self.assertIn("Random from the folder", page)
        self.assertIn("Best song for this reel", page)
        self.assertNotIn('value="random" checked', page)
        self.assertNotIn("<script>", page)
        matched = server.render_workshop(None, [], None, None, [], None, False, music_mode="match", music_mix=True)
        self.assertIn('name="music_mix" value="1" checked', matched)
        self.assertIn('value="match" checked', matched)
        self.assertNotIn('value="order" checked', matched)
        self.assertIn("Gemma looks at the reel", matched)

        wide = [Path(f"{index:02d}.mp3") for index in range(50)]
        picked = server.song_choices(wide)
        self.assertEqual(picked[0].name, "00.mp3")
        self.assertEqual(picked[-1].name, "49.mp3")
        self.assertLessEqual(len(picked), 40)

        db = memory_db()
        server.write_setting(db, "music_mode", "match", 2)
        server.state_set(db, "music_mode", "random")
        self.assertEqual(server.music_mode(db, 1), "random")
        self.assertEqual(server.music_mode(db, 2), "match")

        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            root = Path(tmp)
            reels = root / "reels"
            songs = root / "songs"
            reels.mkdir()
            songs.mkdir()
            (reels / "new.mp4").write_bytes(b"new")
            (reels / "old.mp4").write_bytes(b"old")
            os.utime(reels / "old.mp4", (1, 1))
            os.utime(reels / "new.mp4", (2, 2))
            (songs / "alpha.wav").write_bytes(b"a")
            (songs / "beta.wav").write_bytes(b"b")
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_next", "0")
            server.state_set(db, "music_mix", "1")

            def reverse(items):
                items.reverse()

            with patch("server.random.shuffle", side_effect=reverse):
                created, skipped = server.fill_reels(
                    db, 1, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST),
                )
            self.assertEqual(skipped, [])
            self.assertEqual(created[0]["file"], "old.mp4")
            server.state_set(db, "music_dir", str(songs))

            seen = []

            def pick(pool):
                seen.append([item.name for item in pool])
                return pool[0]

            with patch("server.random.choice", side_effect=pick):
                chosen = server.choose_track(songs, db, avoid=["alpha.wav"])
            self.assertEqual(chosen.name, "beta.wav")
            self.assertEqual(seen, [["beta.wav"]])
            self.assertEqual(server.state_get(db, "music_next"), "0")

            captured = {}

            def ask(prompt, images):
                captured["prompt"] = prompt
                captured["images"] = images
                return {"song": "BETA.wav"}

            with patch("server.grab_frames", return_value=[]), patch("server.media_seconds", return_value=12), patch(
                "server.track_energy_label", return_value="calm"
            ):
                found = server.match_track(reels / "old.mp4", [songs / "alpha.wav", songs / "beta.wav"], asker=ask)
            self.assertEqual(found.name, "beta.wav")
            self.assertIn("alpha.wav", captured["prompt"])
            self.assertNotIn(str(songs), captured["prompt"])
            self.assertIsNone(captured["images"])
            with patch("server.grab_frames", return_value=[]), patch("server.ollama_chat", return_value={"song": "../secret.wav"}):
                self.assertIsNone(server.match_track(reels / "old.mp4", [songs / "alpha.wav"]))

            server.state_set(db, "music_mode", "match")
            with patch("server.match_track", return_value=songs / "beta.wav"), patch(
                "server.mix_into_media", return_value=("abcdef0123456789.mp4", None)
            ):
                post_id, error = server.make_reel_draft(db, "new.mp4")
            self.assertIsNone(error)
            label = db.execute("SELECT audio_label FROM post WHERE id = ?", (post_id,)).fetchone()["audio_label"]
            self.assertIn("beta.wav", label)
            self.assertNotIn(server.SONG_FALLBACK, label)
            self.assertEqual(server.state_get(db, "music_next"), "0")
            with patch("server.match_track", return_value=None), patch(
                "server.random.choice", side_effect=lambda pool: pool[-1]
            ), patch("server.mix_into_media", return_value=("abcdef0123456789.mp4", None)):
                fallback_id, fallback_error = server.make_reel_draft(db, "old.mp4")
            self.assertIsNone(fallback_error)
            fallback = db.execute("SELECT audio_label FROM post WHERE id = ?", (fallback_id,)).fetchone()["audio_label"]
            self.assertIn("beta.wav", fallback)
            self.assertIn(server.SONG_FALLBACK, fallback)
            self.assertEqual(server.state_get(db, "music_next"), "0")
        db.close()

        with isolated_app():
            with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
                saved = Recorder()
                server.Handler.handle_planner_settings(
                    saved,
                    {
                        "action": ["music"],
                        "music_dir": [tmp],
                        "music_volume": ["80"],
                        "video_volume": ["40"],
                        "music_mode": ["match"],
                        "next": ["/studio"],
                    },
                )
                self.assertEqual(saved.location, "/studio")
                kept = Recorder()
                server.Handler.handle_planner_settings(
                    kept,
                    {
                        "action": ["music"],
                        "music_dir": [tmp],
                        "music_volume": ["80"],
                        "video_volume": ["40"],
                        "music_mode": ["nope"],
                        "next": ["/studio"],
                    },
                )
                self.assertEqual(kept.location, "/studio")
                db = server.connect_db()
                try:
                    self.assertEqual(server.state_get(db, "music_mode"), "match")
                finally:
                    db.close()

    def test_mixing_off_keeps_the_reel_audio_and_the_folder_order(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            root = Path(tmp)
            reels = root / "reels"
            songs = root / "songs"
            reels.mkdir()
            songs.mkdir()
            (reels / "clip.mp4").write_bytes(b"copied-video")
            (reels / "new.mp4").write_bytes(b"new")
            (reels / "old.mp4").write_bytes(b"old")
            os.utime(reels / "old.mp4", (1, 1))
            os.utime(reels / "new.mp4", (2, 2))
            (songs / "alpha.wav").write_bytes(b"song")
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_dir", str(songs))
            server.state_set(db, "music_mode", "random")
            server.state_set(db, "music_next", "0")
            post_id, error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(error)
            row = db.execute(
                "SELECT status, audio_label, media_path FROM post WHERE id = ?",
                (post_id,),
            ).fetchone()
            self.assertEqual(row["status"], "draft")
            self.assertEqual(row["audio_label"], "")
            self.assertEqual((server.MEDIA_DIR / row["media_path"]).read_bytes(), b"copied-video")
            self.assertEqual(server.state_get(db, "music_next"), "0")

            def reverse(items):
                items.reverse()

            with patch("server.random.shuffle", side_effect=reverse):
                created, skipped = server.fill_reels(
                    db, 1, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST),
                )
            self.assertEqual(skipped, [])
            self.assertEqual(created[0]["file"], "new.mp4")
            kept = db.execute(
                "SELECT audio_label FROM post WHERE id = ?",
                (created[0]["post_id"],),
            ).fetchone()
            self.assertEqual(kept["audio_label"], "")
            self.assertEqual(server.state_get(db, "music_next"), "0")
        db.close()

    def test_one_account_mixing_does_not_change_the_other(self):
        db = memory_db()
        self.assertFalse(server.music_mix_on(db, 1))
        self.assertFalse(server.music_mix_on(db, 2))
        server.write_setting(db, "music_mix", "1", 2)
        self.assertFalse(server.music_mix_on(db, 1))
        self.assertTrue(server.music_mix_on(db, 2))
        server.write_setting(db, "music_mix", "0", 1)
        self.assertFalse(server.music_mix_on(db, 1))
        self.assertTrue(server.music_mix_on(db, 2))
        self.assertEqual(server.state_get(db, "music_mix"), "0")
        self.assertEqual(server.state_get(db, "acct:1:music_mix"), "0")
        self.assertEqual(server.state_get(db, "acct:2:music_mix"), "1")
        db.close()


class ThumbTests(unittest.TestCase):
    def test_cache_picture_rejects_non_https(self):
        self.assertIsNone(server.cache_picture("http://example.com/a.jpg", "instagram:1"))
        self.assertIsNone(server.cache_picture(None, "instagram:1"))

    def test_thumb_img_rejects_bad_names(self):
        self.assertEqual(server.thumb_img("../secret.jpg"), "")
        self.assertEqual(server.thumb_img("abc.jpg"), "")
        name = "a" * 20 + ".jpg"
        self.assertIn(f"/thumbs/{name}", server.thumb_img(name))

    def test_cache_picture_saves_a_jpeg_and_skips_html(self):
        jpeg = b"\xff\xd8" + b"x" * 40

        class Response:
            def __init__(self, payload, content_type):
                self.payload = payload
                self.headers = {"Content-Type": content_type}

            def read(self, _limit):
                return self.payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        original = server.THUMB_DIR
        with tempfile.TemporaryDirectory() as tmp:
            server.THUMB_DIR = Path(tmp)
            try:
                with patch("server.urlopen", return_value=Response(b"<html>" + b"y" * 40, "text/html")):
                    self.assertIsNone(server.cache_picture("https://cdn.example/a.jpg", "instagram:1"))
                with patch("server.urlopen", return_value=Response(jpeg, "image/jpeg")):
                    name = server.cache_picture("https://cdn.example/a.jpg", "instagram:1")
                self.assertTrue(name.endswith(".jpg"))
                self.assertTrue((Path(tmp) / name).is_file())
                self.assertEqual(server.cache_picture("http://cdn.example/other.jpg", "instagram:1"), None)
                self.assertEqual(server.thumb_file("instagram:1"), name)
            finally:
                server.THUMB_DIR = original

    def test_video_still_grabs_a_jpeg_from_a_local_reel(self):
        source = server.MEDIA_DIR / "68709b3350d4918d.mp4"
        if not source.is_file() or server.shutil.which("ffmpeg") is None:
            self.skipTest("local reel or ffmpeg is not available")
        original = server.THUMB_DIR
        with tempfile.TemporaryDirectory() as tmp:
            server.THUMB_DIR = Path(tmp)
            try:
                name = server.video_still(source, "media:" + source.name, source.parent)
                again = server.video_still(source, "media:" + source.name, source.parent)
            finally:
                server.THUMB_DIR = original
        self.assertTrue(name and name.endswith(".jpg"))
        self.assertEqual(again, name)

    def test_video_still_rejects_a_file_outside_its_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "inbox"
            parent.mkdir()
            outside = Path(tmp) / "secret.mp4"
            outside.write_bytes(b"not a video")
            self.assertIsNone(server.video_still(outside, "reel:outside", parent))
            self.assertEqual(server.reel_thumb(parent, "../secret.mp4"), "")
            self.assertEqual(server.file_thumb("../0123456789abcdef.mp4"), "")

    def test_preview_box_escapes_a_url(self):
        shown = server.preview_box(None, 'https://cdn.example/a.jpg" onerror="alert(1)')
        self.assertIn("&quot;", shown)
        self.assertNotIn("<script>", shown)
        self.assertNotIn('onerror="', shown)
        self.assertIn("/media/0123456789abcdef.jpg", server.preview_box("0123456789abcdef.jpg", None))

    def test_local_video_still_shows_on_draft_and_week(self):
        db = memory_db()
        media = "0123456789abcdef.mp4"
        server.insert_post(db, "Draft reel", media, "video", None, ["instagram"], server.now_iso(), status="draft")
        server.insert_post(db, "Queued reel", media, "video", None, ["instagram"], server.now_iso(), status="queued")
        name = server.thumb_digest("media:" + media) + ".jpg"
        original = server.THUMB_DIR
        with tempfile.TemporaryDirectory() as tmp:
            server.THUMB_DIR = Path(tmp)
            try:
                (Path(tmp) / name).write_bytes(b"\xff\xd8" + b"x" * 40)
                rows = server.list_posts(db)
                drafts = [item for item in server.unique_posts(rows) if item["row"]["status"] == "draft"]
                html = server.render_schedule(rows) + server.render_workshop(None, drafts, [], None, [], None, False)
            finally:
                server.THUMB_DIR = original
        self.assertGreaterEqual(html.count(f"/thumbs/{name}"), 2)
        self.assertIn("Draft reel", html)
        self.assertNotIn("<script>", html)

    def test_published_cover_shows_without_a_script(self):
        db = memory_db()
        post_id = server.insert_post(db, "Cover check", None, "video", None, ["instagram"], server.now_iso())
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (post_id,))
        db.execute(
            "UPDATE delivery SET status = 'published', remote_id = ? WHERE post_id = ?",
            ("igmedia1", post_id),
        )
        db.commit()
        name = server.thumb_digest("instagram:igmedia1") + ".jpg"
        original = server.THUMB_DIR
        with tempfile.TemporaryDirectory() as tmp:
            server.THUMB_DIR = Path(tmp)
            try:
                (Path(tmp) / name).write_bytes(b"\xff\xd8" + b"x" * 40)
                rows = server.list_posts(db)
                html = server.render_schedule(rows)
                home = server.render_posts([{"caption": "Live", "thumb": name, "likes": 2, "comments": 1}], "instagram")
            finally:
                server.THUMB_DIR = original
        self.assertIn(f"/thumbs/{name}", html)
        self.assertIn(f"/thumbs/{name}", home)
        self.assertNotIn("<script>", html)
        self.assertNotIn("access_token", html)


class PageTests(unittest.TestCase):
    def test_schedule_page_escapes_caption(self):
        db = memory_db()
        server.insert_post(db, "<script>", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00")
        rows = server.list_posts(db)
        html = server.render_schedule(rows, selected_id=rows[0]["id"])
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("2099", html)
        self.assertNotIn('class="plan-rail"', html)
        self.assertLess(html.index('class="plan-calendar"'), html.index('class="panel side-panel"'))

    def test_music_folder_is_escaped(self):
        html = server.render_workshop(None, [], [], None, [], None, False, music_dir="<script>")
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_only_the_composer_has_the_preview_script(self):
        db = memory_db()
        save_sample_connection(db)
        row = server.load_connection(db)
        compose = server.render_compose(row)
        home = server.render_home(row, None, None)
        schedule = server.render_schedule([])
        self.assertIn("<script>", compose)
        self.assertNotIn("<script>", home)
        self.assertNotIn("<script>", schedule)


class PublishShapeTests(unittest.TestCase):
    def test_graph_post_puts_the_token_in_the_body(self):
        captured = {}

        def fake_open(request):
            captured["url"] = request.full_url
            captured["body"] = request.data.decode()
            return {"id": "1"}

        with patch("server.open_request", fake_open):
            server.graph_post("page1/feed", "page-token", {"message": "hi"})
        self.assertNotIn("page-token", captured["url"])
        self.assertIn("access_token=page-token", captured["body"])

    def test_reel_upload_sends_oauth_not_bearer(self):
        captured = {}

        def fake_open(request):
            captured["url"] = request.full_url
            captured["auth"] = request.get_header("Authorization")
            return {"success": True}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.mp4"
            path.write_bytes(b"0123456789")
            with patch("server.open_request", fake_open):
                server.upload_bytes("https://rupload.example/video-upload/v22.0/1", "page-token", path)
        self.assertEqual(captured["auth"], "OAuth page-token")
        self.assertNotIn("Bearer", captured["auth"])
        self.assertNotIn("page-token", captured["url"])

    def test_facebook_text_posts_to_the_feed(self):
        calls = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            return {"id": "feed1"}

        post = {"caption": "Hi", "media_kind": None, "media_path": None, "public_image_url": None}
        with patch("server.graph_post", fake_post):
            self.assertEqual(server.publish_facebook(post, "page-token", "page1"), "feed1")
        self.assertEqual(calls, [("page1/feed", {"message": "Hi"})])

    def test_facebook_photo_uploads_the_file(self):
        calls = []

        def fake_multi(path, _token, fields, file_field, _filename, _content_type, data):
            calls.append((path, dict(fields), file_field, data))
            return {"post_id": "p1"}

        with temp_media() as media:
            (media / "abcdabcdabcdabcd.jpg").write_bytes(b"jpeg")
            post = {"caption": "Hi", "media_kind": "image", "media_path": "abcdabcdabcdabcd.jpg", "public_image_url": None}
            with patch("server.graph_multipart", fake_multi):
                self.assertEqual(server.publish_facebook(post, "page-token", "page1"), "p1")
        self.assertEqual(calls[0][0], "page1/photos")
        self.assertEqual(calls[0][1]["message"], "Hi")
        self.assertEqual(calls[0][2], "source")
        self.assertEqual(calls[0][3], b"jpeg")

    def test_facebook_reel_finish_has_no_music_field(self):
        calls = []
        uploads = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            if fields.get("upload_phase") == "start":
                return {"video_id": "vid1", "upload_url": "https://rupload.example/vid1"}
            return {"success": True}

        def fake_upload(url, token, _file_path):
            uploads.append((url, token))
            return {"success": True}

        post = {"caption": "Hello", "media_kind": "video", "media_path": "clip.mp4", "public_image_url": None}
        with patch("server.graph_post", fake_post), patch("server.upload_bytes", fake_upload), patch("server.wait_fb_reel_ready", return_value="ready"):
            self.assertEqual(server.publish_facebook(post, "page-token", "page1"), "vid1")
        self.assertEqual(calls[0][1], {"upload_phase": "start"})
        self.assertEqual(uploads, [("https://rupload.example/vid1", "page-token")])
        finish = calls[1][1]
        self.assertEqual(finish["upload_phase"], "finish")
        self.assertEqual(finish["video_state"], "PUBLISHED")
        self.assertEqual(finish["description"], "Hello")
        self.assertNotIn("audio_id", finish)
        self.assertNotIn("thumb_offset", finish)

    def test_instagram_photo_uses_the_public_url(self):
        calls = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            return {"id": "c1"}

        post = {"caption": "Hi", "media_kind": "image", "media_path": None, "public_image_url": "https://cdn.example/a.jpg"}
        with patch("server.graph_post", fake_post), patch("server.wait_ig_ready", return_value="FINISHED"):
            remote, container = server.publish_instagram(post, "page-token", "ig1")
        self.assertEqual(remote, "c1")
        self.assertEqual(container, "c1")
        self.assertEqual(calls[0][1]["image_url"], "https://cdn.example/a.jpg")
        self.assertEqual(calls[0][1]["caption"], "Hi")
        self.assertNotIn("media_type", calls[0][1])
        self.assertEqual(calls[1], ("ig1/media_publish", {"creation_id": "c1"}))

    def test_instagram_text_is_rejected_before_a_request(self):
        post = {"caption": "Hi", "media_kind": None, "media_path": None, "public_image_url": None}
        with patch("server.graph_post") as mocked:
            with self.assertRaises(RuntimeError):
                server.publish_instagram(post, "page-token", "ig1")
            mocked.assert_not_called()

    def test_instagram_reel_create_is_resumable_without_music(self):
        calls = []
        uploaded = []
        remembered = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            if path.endswith("/media"):
                return {"id": "cont1", "uri": "https://rupload.example/ig"}
            return {"id": "pub1"}

        def fake_upload(url, _token, _file_path):
            uploaded.append(url)
            return {"success": True}

        post = {"caption": "Hello", "media_kind": "video", "media_path": "clip.mp4", "public_image_url": None}
        with patch("server.graph_post", fake_post), patch("server.upload_bytes", fake_upload), patch("server.wait_ig_ready", return_value="FINISHED"):
            remote, container = server.publish_instagram(post, "page-token", "ig1", on_container=remembered.append)
        self.assertEqual((remote, container), ("pub1", "cont1"))
        self.assertEqual(remembered, ["cont1"])
        self.assertEqual(calls[0][1], {"media_type": "REELS", "upload_type": "resumable", "caption": "Hello"})
        self.assertNotIn("audio_id", calls[0][1])
        self.assertNotIn("thumb_offset", calls[0][1])
        self.assertEqual(uploaded, ["https://rupload.example/ig"])
        self.assertEqual(calls[1], ("ig1/media_publish", {"creation_id": "cont1"}))

    def test_instagram_reel_does_not_reupload_when_finished(self):
        gets = []
        posts = []
        uploaded = []

        def fake_graph(path, params):
            gets.append((path, params.get("fields")))
            return {"status_code": "FINISHED"}

        def fake_post(path, _token, fields):
            posts.append((path, dict(fields)))
            return {"id": "pub1"}

        post = {"caption": "Hello", "media_kind": "video", "media_path": "clip.mp4", "public_image_url": None}
        with patch("server.graph", fake_graph), patch("server.graph_post", fake_post), patch("server.upload_bytes", lambda *_args: uploaded.append("upload")), patch("server.wait_ig_ready", return_value="FINISHED"):
            remote, container = server.publish_instagram(post, "page-token", "ig1", container_id="cont9")
        self.assertEqual((remote, container), ("pub1", "cont9"))
        self.assertEqual(uploaded, [])
        self.assertEqual(gets, [("cont9", "status_code,status")])
        self.assertEqual(posts, [("ig1/media_publish", {"creation_id": "cont9"})])

    def test_a_processing_blip_is_not_the_end_of_the_reel(self):
        answers = [
            {"status_code": "ERROR", "status": "Request processing failed"},
            {"status_code": "IN_PROGRESS", "status": "In Progress"},
            {"status_code": "FINISHED", "status": "Finished"},
        ]

        def fake_graph(_path, _params):
            return answers.pop(0)

        with patch("server.graph", side_effect=fake_graph), patch("server.time.sleep"):
            server.wait_ig_ready("cont", "token")
        self.assertEqual(answers, [])

    def test_a_real_instagram_error_stops_the_reel(self):
        def fake_graph(_path, _params):
            return {"status_code": "ERROR", "status": "Invalid aspect ratio"}

        with patch("server.graph", side_effect=fake_graph), patch("server.time.sleep") as slept:
            with self.assertRaisesRegex(RuntimeError, "Invalid aspect ratio"):
                server.wait_ig_ready("cont", "token")
        slept.assert_not_called()

    def test_a_finished_comment_prompt_container_is_published(self):
        calls = []

        def fake_graph(_path, _params):
            return {"status_code": "FINISHED", "status": "Finished"}

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            return {"id": "pub1"}

        post = {
            "caption": "Hello",
            "hook": "",
            "tags": "",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
            "trial": "performance",
            "ask_comment": 1,
            "comment_ask": "What would you do?",
        }
        with patch("server.graph", fake_graph), patch("server.graph_post", fake_post), patch(
            "server.upload_bytes"
        ) as uploaded, patch("server.wait_ig_ready", return_value="FINISHED"):
            remote, container = server.publish_instagram(post, "page-token", "ig1", container_id="ready")
        self.assertEqual((remote, container), ("pub1", "ready"))
        uploaded.assert_not_called()
        self.assertEqual(calls, [("ig1/media_publish", {"creation_id": "ready"})])


class TokenTests(unittest.TestCase):
    def test_token_far_from_expiry_is_left_alone(self):
        db = memory_db()
        expiry = (datetime.now(timezone.utc) + timedelta(days=40)).isoformat()
        with patch("server.graph") as mocked:
            notice = server.maybe_refresh_token(db, {"page_id": "page1", "user_token": "user-token", "user_token_expires_at": expiry})
        self.assertIsNone(notice)
        mocked.assert_not_called()

    def test_missing_expiry_is_checked_once_and_explained(self):
        db = memory_db()
        with patch("server.graph", return_value={"data": {"expires_at": 0}}) as mocked:
            notice = server.maybe_refresh_token(
                db, {"page_id": "page1", "user_token": "user-token", "user_token_expires_at": None}
            )
            again = server.maybe_refresh_token(
                db, {"page_id": "page1", "user_token": "user-token", "user_token_expires_at": None}
            )
        self.assertEqual(mocked.call_count, 1)
        self.assertIn("expiry is unknown", notice)
        self.assertEqual(again, notice)

    def test_token_near_expiry_is_renewed_once_per_day(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        save_sample_connection(db, expiry=soon)
        calls = []

        def fake_graph(path, params):
            calls.append(path)
            if path == "oauth/access_token":
                self.assertEqual(params["fb_exchange_token"], "user-token")
                return {"access_token": "user-new", "expires_in": 5_000_000}
            if path == "me/accounts":
                self.assertEqual(params["access_token"], "user-new")
                return {"data": [sample_page("page-new")]}
            raise AssertionError(path)

        row = dict(server.load_connection(db))
        with patch("server.graph", fake_graph):
            self.assertIsNone(server.maybe_refresh_token(db, row))
            self.assertIsNone(server.maybe_refresh_token(db, dict(server.load_connection(db))))
        self.assertEqual(calls, ["oauth/access_token", "me/accounts"])
        saved = server.load_connection(db)
        self.assertEqual(saved["page_id"], "page1")
        self.assertEqual(saved["page_token"], "page-new")
        self.assertEqual(saved["user_token"], "user-new")
        self.assertEqual(saved["ig_username"], "aanyashetty97")

    def test_a_different_page_does_not_replace_the_saved_one(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        save_sample_connection(db, expiry=soon)
        calls = []

        def fake_graph(path, _params):
            calls.append(path)
            if path == "oauth/access_token":
                return {"access_token": "user-new", "expires_in": 5_000_000}
            if path == "me/accounts":
                return {"data": [sample_page("page-other", page_id="other-page")]}
            raise AssertionError(path)

        with patch("server.graph", fake_graph):
            notice = server.maybe_refresh_token(db, dict(server.load_connection(db)))
            again = server.maybe_refresh_token(db, dict(server.load_connection(db)))
        self.assertIn("saved Page", notice)
        self.assertEqual(again, notice)
        self.assertEqual(calls, ["oauth/access_token", "me/accounts"])
        saved = server.load_connection(db)
        self.assertEqual(saved["page_id"], "page1")
        self.assertEqual(saved["page_token"], "page-token")


class SettingsTests(unittest.TestCase):
    def test_slots_save_from_the_studio_form(self):
        with isolated_app():
            fake = Recorder()
            server.Handler.handle_planner_settings(fake, {"action": ["slots"], "slots": ["10:00 and 25:99, 18:00"], "next": ["/studio"]})
            self.assertEqual(fake.location, "/studio")
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "slots"), "10:00,18:00")
            finally:
                db.close()

    def test_reel_folder_outside_home_is_rejected(self):
        with isolated_app():
            fake = Recorder()
            server.Handler.handle_planner_settings(fake, {"action": ["inbox"], "reel_inbox": ["/tmp"]})
            self.assertEqual(fake.status, 400)
            self.assertIn("home directory", fake.html)
            db = server.connect_db()
            try:
                self.assertIsNone(server.state_get(db, "reel_inbox"))
            finally:
                db.close()

    def test_music_folder_can_be_cleared_and_zero_volumes_are_rejected(self):
        with isolated_app():
            with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
                saved = Recorder()
                server.Handler.handle_planner_settings(
                    saved,
                    {"action": ["music"], "music_dir": [tmp], "music_volume": ["70"], "video_volume": ["25"], "next": ["/studio"]},
                )
                self.assertEqual(saved.location, "/studio")
                cleared = Recorder()
                server.Handler.handle_planner_settings(
                    cleared,
                    {"action": ["music"], "music_dir": [""], "music_volume": ["80"], "video_volume": ["40"], "next": ["/studio"]},
                )
                self.assertEqual(cleared.location, "/studio")
                db = server.connect_db()
                try:
                    self.assertEqual(server.state_get(db, "music_dir"), "")
                    outside = Recorder()
                    server.Handler.handle_planner_settings(
                        outside,
                        {"action": ["music"], "music_dir": ["/tmp"], "music_volume": ["80"], "video_volume": ["40"]},
                    )
                    self.assertEqual(outside.status, 400)
                    self.assertIn("home directory", outside.html)
                    rejected = Recorder()
                    server.Handler.handle_planner_settings(
                        rejected,
                        {"action": ["music"], "music_dir": [tmp], "music_volume": ["0"], "video_volume": ["0"]},
                    )
                    self.assertEqual(rejected.status, 400)
                    self.assertIn("volume", rejected.html)
                    self.assertEqual(server.state_get(db, "music_dir"), "")
                    self.assertEqual(server.state_get(db, "music_volume"), "80")
                    self.assertEqual(server.state_get(db, "video_volume"), "40")
                    self.assertEqual(server.state_get(db, "music_mix"), "0")
                    turned = Recorder()
                    server.Handler.handle_planner_settings(
                        turned,
                        {
                            "action": ["music"],
                            "music_dir": [tmp],
                            "music_volume": ["80"],
                            "video_volume": ["40"],
                            "music_mix": ["1"],
                            "next": ["/studio"],
                        },
                    )
                    self.assertEqual(turned.location, "/studio")
                    self.assertEqual(server.state_get(db, "music_mix"), "1")
                    self.assertEqual(server.state_get(db, "music_volume"), "80")
                    self.assertEqual(server.state_get(db, "video_volume"), "40")
                finally:
                    db.close()

    def test_hashtag_set_is_saved_escaped_and_deleted(self):
        with isolated_app():
            saved = Recorder()
            server.Handler.handle_hashtags(saved, {"action": ["save"], "name": [" <script> "], "body": ["#look <script>"], "next": ["/studio"]})
            self.assertEqual(saved.location, "/studio")
            empty = Recorder()
            server.Handler.handle_hashtags(empty, {"action": ["save"], "name": [" "], "body": ["#look"]})
            self.assertEqual(empty.status, 400)
            db = server.connect_db()
            try:
                rows = [dict(row) for row in db.execute("SELECT id, name, body FROM hashtag_set")]
                db.commit()
                html = server.render_workshop(None, [], None, None, [], None, False, hashtags=rows)
                self.assertIn("&lt;script&gt;", html)
                self.assertNotIn("<script>", html)
                self.assertEqual(len(rows), 1)
                removed = Recorder()
                server.Handler.handle_hashtags(removed, {"action": ["delete"], "set_id": [str(rows[0]["id"])], "next": ["/studio"]})
                self.assertEqual(removed.location, "/studio")
                self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM hashtag_set").fetchone()["n"], 0)
            finally:
                db.close()

    def test_shared_media_is_kept_when_another_post_uses_it(self):
        db = memory_db()
        with temp_media() as media:
            stored = "0123456789abcdef.mp4"
            path = media / stored
            path.write_bytes(b"shared")
            first = server.insert_post(db, "One", stored, "video", None, ["instagram"], server.now_iso(), status="draft")
            server.insert_post(db, "Two", stored, "video", None, ["instagram"], server.now_iso(), status="draft")
            server.delete_media(stored, db, except_id=first)
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), b"shared")

    def test_a_failed_edit_does_not_delete_the_saved_video(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                stored = "0123456789abcdef.mp4"
                (server.MEDIA_DIR / stored).write_bytes(b"keep-me")
                post_id = server.insert_post(
                    db,
                    "Hello",
                    stored,
                    "video",
                    None,
                    ["facebook", "instagram"],
                    "2099-01-01T00:00:00+00:00",
                    status="draft",
                    audio_label="alpha.wav · music 80 · original 40",
                )
            finally:
                db.close()
            fake = Recorder()
            fake.compose_extras = lambda db: server.Handler.compose_extras(fake, db)
            server.Handler.handle_compose_post(
                fake,
                {
                    "caption": ["Hello"],
                    "networks": ["instagram"],
                    "when": ["schedule"],
                    "intent": ["schedule"],
                    "publish_local": ["2020-01-01T10:00"],
                    "post_id": [str(post_id)],
                    "public_image_url": [""],
                    "tags": [""],
                },
                {"filename": "new.mp4", "data": b"new-bytes"},
            )
            self.assertEqual(fake.status, 400)
            self.assertIn("not a valid image or video", fake.html)
            self.assertEqual((server.MEDIA_DIR / stored).read_bytes(), b"keep-me")
            self.assertEqual([path.name for path in server.MEDIA_DIR.iterdir()], [stored])
            check = server.connect_db()
            try:
                row = check.execute("SELECT media_path, audio_label, status FROM post WHERE id = ?", (post_id,)).fetchone()
            finally:
                check.close()
            self.assertEqual(row["media_path"], stored)
            self.assertIn("alpha.wav", row["audio_label"])
            self.assertEqual(row["status"], "draft")

    def test_thumb_route_rejects_odd_names(self):
        with isolated_app():
            fake = Recorder()
            server.Handler.handle_thumbs(fake, "../secret.jpg")
            self.assertEqual(fake.status, 404)
            server.Handler.handle_thumbs(fake, "abcd.jpg")
            self.assertEqual(fake.status, 404)
            name = "a" * 20 + ".jpeg"
            (server.THUMB_DIR / name).write_bytes(b"\xff\xd8" + b"x" * 40)
            server.Handler.handle_thumbs(fake, name)
            self.assertEqual(fake.status, 404)
            good = "b" * 20 + ".jpg"
            (server.THUMB_DIR / good).write_bytes(b"\xff\xd8" + b"x" * 40)
            server.Handler.handle_thumbs(fake, good)
            self.assertEqual(fake.status, 200)
            self.assertEqual(fake.file.name, good)
            self.assertEqual(fake.content_type, "image/jpeg")

    def test_connect_page_has_no_preview_script(self):
        with isolated_app():
            fake = Recorder()
            server.Handler.handle_home(fake)
            self.assertEqual(fake.status, 200)
            self.assertIn('href="/connections"', fake.html)
            self.assertNotIn("/auth/meta/start", fake.html)
            self.assertNotIn("<script>", fake.html)


class WeekFillTests(unittest.TestCase):
    def test_saved_slots_win_over_better_hours(self):
        self.assertEqual(
            server.placement_hours(["Wed 18:00", "Mon 23:00", "Wed 18:00"], ["08:00", "13:00"]),
            ["08:00", "13:00"],
        )
        self.assertEqual(
            server.placement_hours(["Wed 18:00", "Mon 23:00", "Wed 18:00"], []),
            ["18:00", "23:00"],
        )
        self.assertEqual(server.placement_hours([], ["18:00", "10:00"]), ["10:00", "18:00"])
        self.assertEqual(server.placement_hours([], []), ["10:00", "18:00"])
        page = server.render_workshop(None, [], [], None, ["08:00", "13:00"], None, False)
        self.assertNotIn("Recent Instagram posts did better around", page)
        self.assertIn("Schedule uses the time already on each draft.", page)
        self.assertIn('value="08:00, 13:00"', page)
        taken = {server.minute_key(datetime(2027, 1, 4, 10, 0, tzinfo=server.IST))}
        before = set(taken)
        found = server.next_open_times(["10:00"], taken, 1, now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
        self.assertEqual(taken, before)
        self.assertEqual(found[0].day, 5)

    def test_fill_can_prepare_every_reel_left_in_the_folder(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            for index in range(5):
                (reels / f"reel{index}.mp4").write_bytes(b"video")
            (reels / "already.mp4").write_bytes(b"video")
            server.state_set(db, "reel_inbox", str(reels))
            server.insert_post(
                db, "", None, "video", None, ["instagram"], server.now_iso(),
                status="draft", source_name="already.mp4",
            )
            created, skipped = server.fill_reels(db, 0, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
            self.assertEqual(skipped, [])
            self.assertEqual(len(created), 5)
            self.assertEqual(
                sorted(item["file"] for item in created),
                [f"reel{index}.mp4" for index in range(5)],
            )
            # asking for more than the folder holds caps the total at what exists
            again, skipped_again = server.fill_reels(db, 0, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
            self.assertEqual(again, [])
            self.assertIn("already has a draft", skipped_again[0]["error"])
            created_many, _ = server.fill_reels(db, 40, [], ["11:00"], now=datetime(2027, 1, 5, 9, 0, tzinfo=server.IST))
            self.assertEqual(created_many, [])
            self.assertTrue(all(item["error"] == "Every video in the folder already has a draft." for item in _))
        db.close()

    def test_fill_honours_a_count_above_fourteen(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            for index in range(20):
                (reels / f"clip{index:02d}.mp4").write_bytes(b"video")
            server.state_set(db, "reel_inbox", str(reels))
            created, skipped = server.fill_reels(db, 20, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
        self.assertEqual(skipped, [])
        self.assertEqual(len(created), 20)
        db.close()

    def test_prepare_all_asks_for_the_plan_limit(self):
        with isolated_app():
            fake = Recorder()
            with patch("server.start_prepare", return_value=True) as mocked:
                server.Handler.handle_planner_settings(fake, {
                    "action": ["prepare"],
                    "count": ["all"],
                    "prepare_facebook": ["1"],
                    "prepare_instagram": ["1"],
                    "next": ["/studio"],
                })
            self.assertTrue(mocked.called)
            asked = mocked.call_args.args[0]
            self.assertGreater(asked, 14)
            self.assertEqual(fake.location, "/studio")

    def test_fill_skips_names_already_drafted_and_keeps_the_folder(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            (reels / "new.mp4").write_bytes(b"new")
            (reels / "old.mp4").write_bytes(b"old")
            os.utime(reels / "old.mp4", (1, 1))
            os.utime(reels / "new.mp4", (2, 2))
            server.state_set(db, "reel_inbox", str(reels))
            server.insert_post(
                db, "", None, "video", None, ["instagram"], server.now_iso(), status="draft", source_name="new.mp4"
            )
            created, skipped = server.fill_reels(db, 1, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
            self.assertEqual(skipped, [])
            self.assertEqual([item["file"] for item in created], ["old.mp4"])
            row = db.execute("SELECT status, source_name, publish_at FROM post WHERE id = ?", (created[0]["post_id"],)).fetchone()
            self.assertEqual(row["status"], "draft")
            self.assertEqual(row["source_name"], "old.mp4")
            self.assertIn("10:00", server.format_ist(row["publish_at"]))
            self.assertEqual(server.state_get(db, "reel_inbox"), str(reels))
            again, skipped_again = server.fill_reels(db, 1, [], ["10:00"])
            self.assertEqual(again, [])
            self.assertIn("already has a draft", skipped_again[0]["error"])
            server.cancel_post(db, created[0]["post_id"])
            reused, reused_skipped = server.fill_reels(
                db, 1, ["Wed 18:00"], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST)
            )
        self.assertEqual(reused_skipped, [])
        self.assertEqual(reused[0]["file"], "old.mp4")
        self.assertIn("10:00", reused[0]["when"])
        self.assertNotIn("18:00", reused[0]["when"])

    def test_fill_reads_past_the_newest_twenty_four(self):
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            for index in range(25):
                path = reels / f"{index:02d}.mp4"
                path.write_bytes(b"x")
                os.utime(path, (index + 1, index + 1))
                if index:
                    server.insert_post(
                        db, "", None, "video", None, ["instagram"], server.now_iso(), status="draft", source_name=path.name
                    )
            server.state_set(db, "reel_inbox", str(reels))
            created, skipped = server.fill_reels(db, 7, [], ["18:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
        self.assertEqual(skipped, [])
        self.assertEqual([item["file"] for item in created], ["00.mp4"])

    def test_fill_does_not_stack_and_a_discard_leaves_the_other(self):
        db = memory_db()
        blocked = datetime(2027, 1, 4, 10, 0, tzinfo=server.IST)
        stored = blocked.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        server.insert_post(db, "held", None, None, None, ["instagram"], stored, status="queued")
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            (reels / "one.mp4").write_bytes(b"one")
            (reels / "two.mp4").write_bytes(b"two")
            server.state_set(db, "reel_inbox", str(reels))
            created, skipped = server.fill_reels(db, 2, [], ["10:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
        self.assertEqual(skipped, [])
        self.assertEqual(len(created), 2)
        self.assertEqual([item["when"] for item in created], ["05 Jan 2027, 10:00 IST", "06 Jan 2027, 10:00 IST"])
        self.assertEqual(len({item["when"] for item in created}), 2)
        self.assertEqual(server.claim_due(db, server.now_iso()), [])
        first, second = created[0]["post_id"], created[1]["post_id"]
        self.assertTrue(server.cancel_post(db, first))
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (second,)).fetchone()["status"], "draft")

    def test_a_bad_file_is_named_and_the_song_does_not_advance(self):
        if subprocess.run(["ffmpeg", "-version"], check=False, capture_output=True).returncode != 0:
            self.skipTest("ffmpeg is not available")
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            root = Path(tmp)
            reels = root / "reels"
            songs = root / "songs"
            reels.mkdir()
            songs.mkdir()
            good = reels / "good.mp4"
            made = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=320x568:d=1:r=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(good),
                ],
                check=False, capture_output=True, timeout=30,
            )
            self.assertEqual(made.returncode, 0, made.stderr[-200:])
            (reels / "bad.mp4").write_bytes(b"not a video")
            os.utime(good, (1, 1))
            os.utime(reels / "bad.mp4", (2, 2))
            for name, freq in (("a.wav", "440"), ("b.wav", "660")):
                tone = subprocess.run(
                    ["ffmpeg", "-nostdin", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1", str(songs / name)],
                    check=False, capture_output=True, timeout=30,
                )
                self.assertEqual(tone.returncode, 0)
            frames = server.grab_frames(good)
            self.assertGreaterEqual(len(frames), 1)
            self.assertLessEqual(len(frames), 5)
            server.state_set(db, "reel_inbox", str(reels))
            server.state_set(db, "music_dir", str(songs))
            server.state_set(db, "music_next", "0")
            server.state_set(db, "music_mix", "1")
            created, skipped = server.fill_reels(db, 1, [], ["18:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
            self.assertEqual(server.state_get(db, "reel_inbox"), str(reels))
            self.assertEqual(server.state_get(db, "music_dir"), str(songs))
        self.assertEqual([item["file"] for item in created], ["good.mp4"])
        self.assertEqual(skipped[0]["file"], "bad.mp4")
        self.assertIn("mix", skipped[0]["error"])
        row = db.execute("SELECT status, audio_label FROM post WHERE id = ?", (created[0]["post_id"],)).fetchone()
        self.assertEqual(row["status"], "draft")
        self.assertIn("a.wav", row["audio_label"])
        self.assertEqual(server.state_get(db, "music_next"), "1")

    def test_an_oversized_file_is_skipped_and_the_next_one_is_drafted(self):
        db = memory_db()
        original = server.MAX_UPLOAD
        server.MAX_UPLOAD = 8
        try:
            with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
                reels = Path(tmp) / "reels"
                reels.mkdir()
                (reels / "big.mp4").write_bytes(b"0123456789")
                (reels / "small.mp4").write_bytes(b"ok")
                os.utime(reels / "small.mp4", (1, 1))
                os.utime(reels / "big.mp4", (2, 2))
                server.state_set(db, "reel_inbox", str(reels))
                created, skipped = server.fill_reels(db, 1, [], ["18:00"], now=datetime(2027, 1, 4, 9, 0, tzinfo=server.IST))
        finally:
            server.MAX_UPLOAD = original
        self.assertEqual([item["file"] for item in created], ["small.mp4"])
        self.assertEqual(skipped[0]["file"], "big.mp4")
        self.assertIn("100 MB", skipped[0]["error"])

    def test_a_future_draft_shows_its_time_song_and_cover(self):
        db = memory_db()
        moment = (datetime.now(server.IST) + timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
        publish = moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db,
            "Body copy",
            "0123456789abcdef.mp4",
            "video",
            None,
            ["instagram"],
            publish,
            status="draft",
            audio_label="alpha.wav · music 80 · original 40",
            hook="Hello there",
            cover_ms=1200,
            source_name="clip.mp4",
        )
        original = server.THUMB_DIR
        with tempfile.TemporaryDirectory() as tmp:
            server.THUMB_DIR = Path(tmp)
            try:
                server.write_thumb(f"cover:{post_id}", b"\xff\xd8" + b"x" * 40)
                drafts = [item for item in server.unique_posts(server.list_posts(db)) if item["row"]["status"] == "draft"]
                html = server.render_workshop(None, drafts, [], None, [], None, False, selected_id=post_id)
            finally:
                server.THUMB_DIR = original
        self.assertIn("Hello there", html)
        self.assertIn("alpha.wav", html)
        self.assertIn(moment.strftime("%H:%M"), html)
        self.assertNotIn("No time yet", html)
        self.assertIn(server.thumb_digest(f"cover:{post_id}"), html)
        self.assertIn(f'name="post_id" value="{post_id}"', html)
        self.assertNotIn(f'name="post_id" value="{post_id}" checked', html)
        self.assertIn(">Schedule</button>", html)
        self.assertIn("Delete checked drafts", html)
        prepare = server.render_prepare_tools("", None)
        self.assertIn('value="7" checked', prepare)
        self.assertNotIn("<script>", html)

    def test_a_running_prepare_shows_the_progress_bar(self):
        html = server.render_workshop(
            None, [], [], None, [], {
                "stage": "fill",
                "file": "clip.mp4",
                "done": 0,
                "total": 7,
                "when": "04 Jan 2027, 18:00 IST",
                "created": [],
                "skipped": [],
            },
        )
        self.assertIn("Mixing 1 of 7: clip.mp4 for 04 Jan 2027, 18:00 IST", html)
        self.assertIn('id="prepare-progress"', html)
        self.assertIn('role="progressbar"', html)
        self.assertIn('fetch("/planner/progress"', html)
        self.assertNotIn('http-equiv="refresh"', html)
        self.assertIn("Queue stays off", html)
        self.assertNotIn("Queue checked drafts", html)
        done = server.render_workshop(
            None, [], [], None, [], {
                "stage": "done",
                "created": [{"file": "a.mp4"}],
                "skipped": [{"file": "bad.mp4", "error": "Could not mix the song into that video."}],
            },
            caption_prompt="<script>",
            queue_notice="<script>",
        )
        self.assertIn("Created 1 draft.", done)
        self.assertIn("bad.mp4: Could not mix the song into that video.", done)
        self.assertIn("&lt;script&gt;", done)
        self.assertNotIn("http-equiv", done)
        self.assertNotIn("<script>", done)

    def test_replacing_the_video_clears_the_cover(self):
        db = memory_db()
        post_id = server.insert_post(
            db,
            "cap",
            "aaaaaaaaaaaaaaaa.mp4",
            "video",
            None,
            ["instagram"],
            server.now_iso(),
            status="draft",
            audio_label="alpha.wav · music 80 · original 40",
            source_name="clip.mp4",
            cover_ms=1000,
            frame_ms="1000,2000",
            prepare_note="ready",
        )
        server.update_saved_post(
            db, post_id, "cap", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["instagram"], server.now_iso(), "", "draft"
        )
        kept = db.execute("SELECT cover_ms, frame_ms, prepare_note, source_name FROM post WHERE id = ?", (post_id,)).fetchone()
        self.assertEqual(kept["cover_ms"], 1000)
        self.assertEqual(kept["frame_ms"], "1000,2000")
        self.assertEqual(kept["source_name"], "clip.mp4")
        server.update_saved_post(
            db, post_id, "cap", "bbbbbbbbbbbbbbbb.mp4", "video", None, ["instagram"], server.now_iso(), "", "draft"
        )
        cleared = db.execute(
            "SELECT cover_ms, frame_ms, prepare_note, audio_label, source_name FROM post WHERE id = ?",
            (post_id,),
        ).fetchone()
        self.assertIsNone(cleared["cover_ms"])
        self.assertEqual(cleared["frame_ms"], "")
        self.assertEqual(cleared["prepare_note"], "")
        self.assertEqual(cleared["audio_label"], "")
        self.assertEqual(cleared["source_name"], "clip.mp4")

    def test_duplicate_keeps_the_source_hook_and_cover(self):
        db = memory_db()
        original = server.insert_post(
            db,
            "Hello",
            "aaaaaaaaaaaaaaaa.mp4",
            "video",
            None,
            ["instagram"],
            server.now_iso(),
            status="draft",
            source_name="clip.mp4",
            hook="Hey",
            cover_ms=10,
            frame_ms="10,20",
        )
        copy_id = server.duplicate_post(db, original)
        copy = db.execute(
            "SELECT source_name, hook, cover_ms, frame_ms, status FROM post WHERE id = ?",
            (copy_id,),
        ).fetchone()
        self.assertEqual(copy["status"], "draft")
        self.assertEqual(copy["source_name"], "clip.mp4")
        self.assertEqual(copy["hook"], "Hey")
        self.assertEqual(copy["cover_ms"], 10)
        self.assertEqual(copy["frame_ms"], "10,20")


class PrepareTests(unittest.TestCase):
    def test_frame_offsets_stay_unique(self):
        offsets = server.frame_offsets(10)
        self.assertEqual(len(offsets), len(set(offsets)))
        self.assertLessEqual(len(offsets), 5)
        self.assertTrue(all(item >= 0 for item in offsets))

    def _patch_dirs(self):
        root = Path(tempfile.mkdtemp())
        media = root / "media"
        thumbs = root / "thumbs"
        media.mkdir()
        thumbs.mkdir()
        return root, media, thumbs

    def test_prepare_stores_the_chosen_cover_caption_and_liked_tags(self):
        db = memory_db()
        liked = server.insert_post(
            db, "Old #loved", "cccccccccccccccc.mp4", "video", None, ["instagram"], server.now_iso(), status="queued", tags="loved"
        )
        db.execute("UPDATE delivery SET likes = 4, status = 'published' WHERE post_id = ?", (liked,))
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (liked,))
        db.commit()
        server.state_set(db, "caption_prompt", "warm and short")
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future, status="draft", source_name="clip.mp4"
        )
        untouched = server.insert_post(
            db, "Leave me", "eeeeeeeeeeeeeeee.mp4", "video", None, ["instagram"], future, status="draft"
        )
        frames = [(1000, b"\xff\xd8" + b"a" * 40), (2500, b"\xff\xd8" + b"b" * 50)]
        seen = []

        def asker(prompt, images):
            seen.append((prompt, list(images)))
            if "clearest" in prompt:
                return {"frame": 1}
            return {"hook": "Watch this", "caption": "A sunny reel", "tags": ["sunny"]}

        root, media, thumbs = self._patch_dirs()
        original = (server.MEDIA_DIR, server.THUMB_DIR)
        server.MEDIA_DIR = media
        server.THUMB_DIR = thumbs
        try:
            (media / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.grab_frames", return_value=frames), patch(
                "server.speech_excerpt", return_value=b"RIFF\x00\x00\x00\x00WAVEbody-extra"
            ):
                note = server.prepare_draft(db, post_id, asker=asker)
            self.assertFalse(note)
            row = db.execute(
                "SELECT hook, caption, tags, cover_ms, frame_ms, prepare_note, status FROM post WHERE id = ?",
                (post_id,),
            ).fetchone()
            self.assertEqual(row["hook"], "Watch this")
            self.assertEqual(row["caption"], "A sunny reel")
            self.assertEqual(row["tags"], "sunny,loved")
            self.assertEqual(row["cover_ms"], 2500)
            self.assertEqual(row["frame_ms"], "1000,2500")
            self.assertEqual(row["prepare_note"], "")
            self.assertEqual(row["status"], "draft")
            self.assertIn("warm and short", seen[1][0])
            self.assertIn("warm and short", seen[1][0])
            self.assertIn("#loved", seen[1][0])
            self.assertTrue(seen[1][1][1].startswith(b"RIFF"))
            self.assertEqual(
                db.execute("SELECT caption FROM post WHERE id = ?", (liked,)).fetchone()["caption"],
                "Old #loved",
            )
            self.assertEqual(
                db.execute("SELECT caption FROM post WHERE id = ?", (untouched,)).fetchone()["caption"],
                "Leave me",
            )
            drafts = [item for item in server.unique_posts(server.list_posts(db)) if item["row"]["status"] == "draft"]
            html = server.render_workshop(None, drafts, [], None, [], None, False, selected_id=post_id)
            self.assertIn('name="action" value="cover"', html)
            self.assertIn(server.thumb_digest(f"cover:{post_id}"), html)
            self.assertNotIn("<script>", html)
            self.assertIsNone(server.choose_frame(db, post_id, 0))
            chosen = db.execute("SELECT cover_ms, prepare_note FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(chosen["cover_ms"], 1000)
            self.assertEqual(chosen["prepare_note"], "Cover frame updated.")
            self.assertTrue(server.choose_frame(db, liked, 0))
            db.execute("UPDATE post SET frame_ms = '1000' WHERE id = ?", (post_id,))
            db.commit()
            drafts = [item for item in server.unique_posts(server.list_posts(db)) if item["row"]["status"] == "draft"]
            hidden = server.render_workshop(None, drafts, [], None, [], None, False, selected_id=post_id)
            self.assertNotIn('value="cover"', hidden)
        finally:
            server.MEDIA_DIR, server.THUMB_DIR = original
            for child in root.rglob("*"):
                pass
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_a_model_failure_leaves_an_empty_caption(self):
        db = memory_db()
        post_id = server.insert_post(
            db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], server.now_iso(), status="draft"
        )
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]

        def asker(prompt, images):
            raise RuntimeError("down")

        root, media, thumbs = self._patch_dirs()
        original = (server.MEDIA_DIR, server.THUMB_DIR)
        server.MEDIA_DIR = media
        server.THUMB_DIR = thumbs
        try:
            (media / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                note = server.prepare_draft(db, post_id, asker=asker)
            row = db.execute("SELECT caption, hook, cover_ms, prepare_note, status FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(row["caption"], "")
            self.assertEqual(row["hook"], "")
            self.assertEqual(row["cover_ms"], 1000)
            self.assertEqual(row["status"], "draft")
            self.assertIn("usable", note)
            self.assertIn("usable", row["prepare_note"])
            with patch("server.grab_frames", return_value=[]):
                empty = server.prepare_draft(db, post_id, asker=asker)
            self.assertIn("cover frames", empty)
        finally:
            server.MEDIA_DIR, server.THUMB_DIR = original
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_prepare_form_voice_and_lock(self):
        self.assertFalse(server.PREPARE_LOCK.locked())
        server.PREPARE_LOCK.acquire()
        try:
            self.assertFalse(server.start_prepare(7))
        finally:
            if server.PREPARE_LOCK.locked():
                server.PREPARE_LOCK.release()
        with isolated_app():
            fake = Recorder()
            with patch("server.start_prepare", return_value=True) as mocked:
                server.Handler.handle_planner_settings(fake, {
                    "action": ["prepare"],
                    "count": ["14"],
                    "prepare_facebook": ["1"],
                    "prepare_instagram": ["1"],
                    "next": ["/studio"],
                })
            self.assertEqual(mocked.call_args.args[0], 14)
            self.assertEqual(fake.location, "/studio")
            fake = Recorder()
            with patch("server.start_prepare", return_value=False):
                server.Handler.handle_planner_settings(fake, {
                    "action": ["prepare"],
                    "prepare_facebook": ["1"],
                    "prepare_instagram": ["1"],
                })
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "planner_notice"), "A prepare is already running.")
            finally:
                db.close()
            fake = Recorder()
            server.Handler.handle_planner_settings(fake, {"action": ["caption_prompt"], "caption_prompt": [" warm \n short "]})
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "caption_prompt"), "warm \n short")
            finally:
                db.close()
            server.Handler.handle_planner_settings(fake, {"action": ["caption_prompt"], "clear": ["1"]})
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "caption_prompt"), "")
            finally:
                db.close()

    def test_quality_checks_can_be_turned_off(self):
        page = server.render_prepare_tools("", None)
        for key, _label in server.QC_CHECKS:
            self.assertIn(f'name="{key}" value="1" checked', page)
        self.assertNotIn("<script>", page)
        with isolated_app():
            fake = Recorder()
            with patch("server.start_prepare", return_value=True):
                server.Handler.handle_planner_settings(fake, {
                    "action": ["prepare"],
                    "count": ["7"],
                    "qc_face": ["1"],
                    "prepare_facebook": ["1"],
                    "prepare_instagram": ["1"],
                    "next": ["/studio"],
                })
            self.assertEqual(fake.location, "/studio")
            db = server.connect_db()
            try:
                page = server.render_prepare_tools("", None, checks=server.qc_choices(db, 1))
            finally:
                db.close()
            self.assertIn('name="qc_face" value="1" checked', page)
            for key in ("qc_duplicate", "qc_quiet", "qc_caption"):
                self.assertIn(f'name="{key}" value="1"', page)
                self.assertNotIn(f'name="{key}" value="1" checked', page)
            self.assertNotIn("<script>", page)
            db = server.connect_db()
            try:
                self.assertFalse(server.qc_enabled(db, "qc_duplicate", 1))
                self.assertTrue(server.qc_enabled(db, "qc_face", 1))
                self.assertTrue(server.qc_enabled(db, "qc_duplicate", 2))
            finally:
                db.close()
        db = memory_db()
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            reels = Path(tmp) / "reels"
            reels.mkdir()
            (reels / "clip.mp4").write_bytes(b"copied-video")
            server.state_set(db, "reel_inbox", str(reels))
            with patch("server.reel_frame_hash", return_value="aaaaaaaaaaaaaaaa"), patch(
                "server.reel_hash_taken", return_value=True
            ):
                skipped_id, skipped_error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(skipped_id)
            self.assertEqual(skipped_error, "Duplicate reel.")
            server.write_setting(db, "qc_duplicate", "0", 1)
            with patch("server.reel_frame_hash", return_value="aaaaaaaaaaaaaaaa"), patch(
                "server.reel_hash_taken", return_value=True
            ):
                kept_id, kept_error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(kept_error)
            self.assertIsNotNone(kept_id)
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future, status="draft"
        )
        for key in ("qc_face", "qc_quiet", "qc_caption"):
            server.write_setting(db, key, "0", 1)
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]
        calls = []

        def asker(prompt, images):
            calls.append(prompt)
            return {"hook": "Hi", "caption": "There", "tags": []}

        def refuse(*_args, **_kwargs):
            raise AssertionError("skipped check ran")

        root, media, thumbs = self._patch_dirs()
        original = (server.MEDIA_DIR, server.THUMB_DIR)
        server.MEDIA_DIR = media
        server.THUMB_DIR = thumbs
        try:
            (media / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.inspect_reel", side_effect=refuse), patch(
                "server.trim_edge_silence", side_effect=refuse
            ), patch("server.grab_frames", return_value=frames), patch(
                "server.speech_excerpt", return_value=None
            ):
                note = server.prepare_draft(db, post_id, asker=asker)
            self.assertEqual(calls, [calls[0]] if calls else [])
            self.assertEqual(len(calls), 1)
            self.assertNotIn("may not match", note or "")
            row = db.execute("SELECT hook, caption, status FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(row["status"], "draft")
            self.assertEqual(row["hook"], "Hi")
            self.assertEqual(row["caption"], "There")
        finally:
            server.MEDIA_DIR, server.THUMB_DIR = original
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_hook_is_saved_on_the_draft(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db,
                    "Body",
                    "0123456789abcdef.mp4",
                    "video",
                    None,
                    ["instagram"],
                    "2099-01-01T00:00:00+00:00",
                    status="draft",
                )
                (server.MEDIA_DIR / "0123456789abcdef.mp4").write_bytes(b"video")
            finally:
                db.close()
            fake = Recorder()
            fake.compose_extras = lambda db: server.Handler.compose_extras(fake, db)
            server.Handler.handle_compose_post(
                fake,
                {
                    "caption": ["Updated body"],
                    "hook": [" Open "],
                    "networks": ["instagram"],
                    "when": ["schedule"],
                    "intent": ["draft"],
                    "publish_local": ["2099-01-01T10:00"],
                    "post_id": [str(post_id)],
                    "public_image_url": [""],
                    "tags": ["sunny"],
                },
                None,
            )
            self.assertEqual(fake.status, 302)
            db = server.connect_db()
            try:
                row = db.execute(
                    "SELECT hook, caption, status, tags, publish_at FROM post WHERE id = ?",
                    (post_id,),
                ).fetchone()
            finally:
                db.close()
        self.assertEqual(row["publish_at"], "2099-01-01T04:30:00+00:00")
        self.assertEqual(row["hook"], "Open")
        self.assertEqual(row["caption"], "Updated body")
        self.assertEqual(row["status"], "draft")
        self.assertEqual(row["tags"], "sunny")
        self.assertTrue(server.validate_draft("a" * 2100, "video", "", hook="b" * 200))
        self.assertEqual(server.validate_draft("", "video", "", hook="Hi"), [])
        self.assertEqual(server.validate_compose("Hi", ["facebook"], None, "", True, ""), [])
        self.assertEqual(server.validate_compose("Hi", ["facebook"], None, "", True, None), [])

    def test_prepare_keeps_text_typed_while_the_model_runs(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future, status="draft"
        )
        frames = [(1000, b"\xff\xd8" + b"a" * 40), (2500, b"\xff\xd8" + b"b" * 50)]

        def asker(prompt, images):
            if "clearest" in prompt:
                return {"frame": 1}
            db.execute(
                "UPDATE post SET hook = ?, caption = ?, tags = ?, cover_ms = ? WHERE id = ?",
                ("Mine", "User caption", "mine", 1000, post_id),
            )
            db.commit()
            return {"hook": "Model", "caption": "Model caption " + ("C" * 3000), "tags": ["sunny"]}

        root, media, thumbs = self._patch_dirs()
        original = (server.MEDIA_DIR, server.THUMB_DIR)
        server.MEDIA_DIR = media
        server.THUMB_DIR = thumbs
        try:
            (media / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                note = server.prepare_draft(db, post_id, asker=asker)
            self.assertFalse(note)
            row = db.execute(
                "SELECT hook, caption, tags, cover_ms, status FROM post WHERE id = ?",
                (post_id,),
            ).fetchone()
            self.assertEqual(row["hook"], "Mine")
            self.assertEqual(row["caption"], "User caption")
            self.assertEqual(row["tags"], "mine")
            self.assertEqual(row["cover_ms"], 1000)
            self.assertEqual(row["status"], "draft")
            long_id = server.insert_post(
                db, "", "eeeeeeeeeeeeeeee.mp4", "video", None, ["instagram"], future, status="draft"
            )
            (media / "eeeeeeeeeeeeeeee.mp4").write_bytes(b"video")

            def long_asker(prompt, images):
                if "clearest" in prompt:
                    return {"frame": 0}
                return {"hook": "H" * 180, "caption": "C" * 2200, "tags": []}

            with patch("server.grab_frames", return_value=frames[:1]), patch("server.speech_excerpt", return_value=None):
                server.prepare_draft(db, long_id, asker=long_asker)
            long_row = db.execute("SELECT hook, caption FROM post WHERE id = ?", (long_id,)).fetchone()
            self.assertEqual(long_row["hook"], "H" * 180)
            self.assertEqual(len(server.combined_text(long_row["hook"], long_row["caption"])), 2200)
            missing_id = server.insert_post(
                db, "Stay", "ffffffffffffffff.mp4", "video", None, ["instagram"], future, status="draft", hook="Hi"
            )
            missing = server.prepare_draft(db, missing_id, asker=asker)
            self.assertIn("missing", missing)
            kept = db.execute("SELECT hook, caption FROM post WHERE id = ?", (missing_id,)).fetchone()
            self.assertEqual(kept["hook"], "Hi")
            self.assertEqual(kept["caption"], "Stay")
            cancel_id = server.insert_post(
                db, "", "1111111111111111.mp4", "video", None, ["instagram"], future, status="draft"
            )
            (media / "1111111111111111.mp4").write_bytes(b"video")

            def cancel_asker(prompt, images):
                db.execute(
                    "UPDATE post SET status = 'cancelled', caption = 'Kept' WHERE id = ?",
                    (cancel_id,),
                )
                db.commit()
                return {"frame": 0}

            with patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                stopped = server.prepare_draft(db, cancel_id, asker=cancel_asker)
            self.assertIn("no longer editable", stopped)
            cancelled = db.execute(
                "SELECT caption, status, cover_ms FROM post WHERE id = ?",
                (cancel_id,),
            ).fetchone()
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(cancelled["caption"], "Kept")
            self.assertIsNone(cancelled["cover_ms"])
        finally:
            server.MEDIA_DIR, server.THUMB_DIR = original
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_a_finished_prepare_line_is_shown_once(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.state_set(db, "prepare_status", json.dumps({
                    "stage": "fill",
                    "file": "clip.mp4",
                    "done": 0,
                    "total": 7,
                    "when": "04 Jan 2027, 18:00 IST",
                    "created": [],
                    "skipped": [],
                }))
            finally:
                db.close()
            fake = Recorder()
            server.Handler.handle_studio(fake, {})
            self.assertIn("Mixing 1 of 7", fake.html)
            db = server.connect_db()
            try:
                self.assertEqual(server.load_prepare_status(db)["stage"], "fill")
                server.state_set(db, "prepare_status", json.dumps({
                    "stage": "done",
                    "file": "",
                    "done": 1,
                    "total": 1,
                    "when": "",
                    "created": [{"file": "clip.mp4"}],
                    "skipped": [],
                }))
            finally:
                db.close()
            fake = Recorder()
            server.Handler.handle_studio(fake, {})
            self.assertIn("Created 1 draft", fake.html)
            db = server.connect_db()
            try:
                self.assertIsNone(server.load_prepare_status(db))
            finally:
                db.close()
            fake = Recorder()
            server.Handler.handle_studio(fake, {})
            self.assertNotIn("Created 1 draft", fake.html)

    def test_a_bad_stretch_is_cut_and_one_sample_is_kept(self):
        action, keeps, note = server.keep_spans([False, True, False, True, True, False], 3)
        self.assertEqual(action, "cut")
        self.assertEqual(keeps, [(0.0, 1.5), (2.5, 3.0)])
        self.assertEqual(note, "Cut 1 seconds that showed two people or a broken face.")
        action, keeps, note = server.keep_spans([True, True, False, False, False], 2.5)
        self.assertEqual(action, "cut")
        self.assertEqual(keeps, [(1.0, 2.5)])
        action, keeps, note = server.keep_spans([True, True, True, True, False], 2.5)
        self.assertEqual(action, "leave")
        self.assertEqual(keeps, [])
        self.assertIn("left as it is", note)
        action, keeps, note = server.keep_spans([False, True, False, False], 2)
        self.assertEqual(action, "keep")
        self.assertEqual(note, "")

    def test_the_vision_check_looks_only_at_odd_frames(self):
        seen = []

        def ask(jpeg):
            seen.append(jpeg)
            return jpeg == b"bad-face"

        flags, unchecked = server.judge_samples(
            ["clear", "odd", "odd", "bad", "bad"],
            [b"clear", b"plain", b"bad-face", b"two", b"two"],
            ask,
            12,
        )
        self.assertEqual(seen, [b"plain", b"bad-face"])
        self.assertEqual(flags, [False, True, True, True, True])
        self.assertEqual(unchecked, 0)
        flags, unchecked = server.judge_samples(["odd"], [b"plain"], lambda jpeg: False, 12)
        self.assertEqual(flags, [False])
        self.assertEqual(unchecked, 0)
        flags, unchecked = server.judge_samples(["odd", "odd"], [b"a", b"b"], lambda jpeg: False, 0)
        self.assertEqual(flags, [False, False])
        self.assertEqual(unchecked, 2)
        lines = []

        def report(step, look=None, looks=None):
            lines.append((step, look, looks))

        server.judge_samples(["odd", "odd"], [b"a", b"b"], lambda jpeg: False, 12, progress=report)
        self.assertEqual(lines, [
            ("Looking at frame 1 of 2.", 1, 2),
            ("Looking at frame 2 of 2.", 2, 2),
        ])

    def test_the_reel_check_refuses_a_file_outside_media(self):
        root = Path(tempfile.mkdtemp())
        try:
            clip = root / "clip.mp4"
            clip.write_bytes(b"video")
            note = server.check_reel(clip)
            self.assertIn("Could not check", note)
            self.assertEqual(clip.read_bytes(), b"video")
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_prepare_checks_the_copy_before_the_cover(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future, status="draft"
        )
        order = []
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]

        def check(path, ask=None, **kwargs):
            order.append(("check", path.name))
            report = pass_report("Cut 1 seconds that showed two people or a broken face.")
            report["cuts"] = [[1.0, 2.0]]
            return report

        def grab(path):
            order.append(("frames", path.name))
            return frames

        root, media, thumbs = self._patch_dirs()
        original = (server.MEDIA_DIR, server.THUMB_DIR)
        server.MEDIA_DIR = media
        server.THUMB_DIR = thumbs
        try:
            (media / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.inspect_reel", side_effect=check), patch(
                "server.grab_frames", side_effect=grab
            ), patch("server.speech_excerpt", return_value=None):
                note = server.prepare_draft(db, post_id, asker=lambda prompt, images: {
                    "frame": 0, "hook": "Hi", "caption": "There", "tags": []
                })
            self.assertEqual([item[0] for item in order], ["check", "frames"])
            self.assertTrue(order[0][1].endswith(".mp4"))
            self.assertEqual(order[1], ("frames", "dddddddddddddddd.mp4"))
            self.assertIn("Cut 1 seconds", note)
            row = db.execute("SELECT prepare_note, status, hook FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(row["status"], "draft")
            self.assertEqual(row["hook"], "Hi")
            self.assertIn("Cut 1 seconds", row["prepare_note"])
        finally:
            server.MEDIA_DIR, server.THUMB_DIR = original
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_a_cut_keeps_the_audio_and_leaves_another_file(self):
        root = Path(tempfile.mkdtemp())
        try:
            source = root / "source.mp4"
            copy = root / "copy.mp4"
            made = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=gray:s=320x240:d=4",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(source),
                ],
                check=False,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(made.returncode, 0, made.stderr[-200:])
            copy.write_bytes(source.read_bytes())
            before = source.read_bytes()
            server.rewrite_kept(copy, [(0, 1), (2, 4)])
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue(server.file_has_audio(copy))
            seconds = server.media_seconds(copy)
            self.assertIsNotNone(seconds)
            self.assertLess(seconds, 3.4)
            self.assertGreater(seconds, 2.6)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_a_reel_keeps_one_face_and_marks_another_person(self):
        main = (1.0, 0.0)
        other = (0.0, 1.0)
        near = (0.99, 0.1)
        main_box = (10, 10, 40, 40)
        other_box = (180, 20, 40, 40)

        def seen(vector, box, area=100, clear=True):
            return {"vector": vector, "box": box, "area": area, "clear": clear}

        alone = [
            [seen(main, main_box)],
            [seen(near, (12, 12, 40, 40))],
            [seen(main, main_box, clear=False)],
            [],
        ]
        self.assertEqual(server.label_reel_faces(alone), ["clear", "clear", "odd", "odd"])
        together = [
            [seen(main, main_box)],
            [seen(main, main_box)],
            [seen(main, main_box), seen(other, other_box, area=80)],
            [seen(other, other_box, area=80)],
            [seen(other, other_box, area=80)],
        ]
        self.assertEqual(
            server.label_reel_faces(together),
            ["clear", "clear", "bad", "bad", "bad"],
        )
        tied = [
            [seen(main, main_box, area=10)],
            [seen(main, main_box, area=10)],
            [seen(other, other_box, area=50)],
            [seen(other, other_box, area=50)],
        ]
        self.assertEqual(server.label_reel_faces(tied), ["bad", "bad", "clear", "clear"])
        same_moment = [[
            seen(main, main_box),
            seen(near, other_box),
        ]]
        self.assertEqual(server.label_reel_faces(same_moment), ["bad"])
        self.assertEqual(server.label_reel_faces([None, []]), ["clear", "odd"])

    def test_a_blank_frame_is_not_counted_as_two_people(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("opencv is not installed")
        if not server.YUNET_PATH.is_file():
            self.skipTest("face model is not installed")
        image = np.full((240, 320, 3), 128, np.uint8)
        self.assertEqual(server.sample_kind(image), "odd")

    def test_the_prepare_banner_names_the_reel_check(self):
        html = server.prepare_banner({
            "stage": "prepare",
            "file": "clip.mp4",
            "done": 0,
            "total": 1,
        })
        self.assertIn("Checking the reel, then the cover and caption 1 of 1", html)
        self.assertIn("clip.mp4", html)
        self.assertIn('id="prepare-progress"', html)
        self.assertIn('role="progressbar"', html)
        self.assertNotIn('http-equiv="refresh"', html)

    def test_a_scheduled_reel_keeps_its_caption_and_time(self):
        idle = server.render_prepare_tools("", None)
        self.assertIn("Check scheduled reels", idle)
        self.assertIn('name="action" value="recheck"', idle)
        self.assertIn('name="action" value="prepare"', idle)
        self.assertIn('name="qc_face" value="1" checked>', idle)
        self.assertNotIn("<script>", idle)
        running = server.render_prepare_tools("", {"stage": "recheck", "done": 0, "total": 3, "file": "clip.mp4"})
        self.assertIn("Checking the scheduled reels.", running)
        self.assertIn("disabled", running)
        self.assertNotIn('value="recheck"', running)
        banner = server.prepare_banner({
            "stage": "recheck",
            "kind": "recheck",
            "file": "clip.mp4",
            "done": 0,
            "total": 3,
        })
        self.assertIn("Checking scheduled reels 1 of 3", banner)
        self.assertIn('id="prepare-progress"', banner)
        self.assertIn('role="progressbar"', banner)
        self.assertIn("The progress stays on this page", running)
        self.assertNotIn('http-equiv="refresh"', banner)
        done = server.prepare_banner({
            "stage": "done",
            "kind": "recheck",
            "done": 2,
            "total": 3,
            "skipped": [{"file": "late.mp4", "error": "That reel is already due."}],
        })
        self.assertIn("Checked 2 scheduled reels.", done)
        self.assertIn("That reel is already due.", done)
        self.assertNotIn("Created", done)
        self.assertNotIn('http-equiv="refresh"', done)
        self.assertNotIn('id="prepare-progress"', done)
        later = (datetime.now(timezone.utc) + timedelta(minutes=3)).replace(microsecond=0).isoformat()
        edge = (datetime.now(timezone.utc) + timedelta(minutes=2)).replace(microsecond=0).isoformat()
        self.assertTrue(server.queued_video_open({"status": "queued", "media_kind": "video", "publish_at": later}))
        self.assertFalse(server.queued_video_open({"status": "queued", "media_kind": "video", "publish_at": edge}))
        self.assertFalse(server.queued_video_open({"status": "draft", "media_kind": "video", "publish_at": later}))

        with isolated_app():
            fake = Recorder()
            with patch("server.start_recheck", return_value=True) as mocked:
                server.Handler.handle_planner_settings(fake, {
                    "action": ["recheck"],
                    "qc_duplicate": ["1"],
                    "qc_face": ["1"],
                    "qc_quiet": ["1"],
                    "qc_caption": ["1"],
                    "next": ["/studio"],
                })
            self.assertTrue(mocked.called)
            self.assertEqual(fake.location, "/studio")
            db = server.connect_db()
            try:
                for key in ("qc_duplicate", "qc_face", "qc_quiet", "qc_caption"):
                    self.assertTrue(server.qc_enabled(db, key, 1))
                server.set_prepare_status(db, {"stage": "recheck", "kind": "recheck", "skipped": []})
            finally:
                db.close()
            server.clear_stale_prepare()
            db = server.connect_db()
            try:
                stopped = server.load_prepare_status(db)
            finally:
                db.close()
            self.assertEqual(stopped["stage"], "done")
            self.assertEqual(stopped["skipped"][-1]["error"], "The prepare stopped. Run it again.")
            fake = Recorder()
            with patch("server.start_recheck", return_value=False):
                server.Handler.handle_planner_settings(fake, {"action": ["recheck"]})
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "planner_notice"), "A prepare is already running.")
                self.assertFalse(server.qc_enabled(db, "qc_face", 1))
            finally:
                db.close()

        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        soon = (datetime.now(timezone.utc) + timedelta(seconds=30)).replace(microsecond=0).isoformat()
        own_name = "aaaaaaaaaaaaaaaa.mp4"
        other_name = "bbbbbbbbbbbbbbbb.mp4"
        with temp_media() as media:
            (media / own_name).write_bytes(b"scheduled-video")
            (media / other_name).write_bytes(b"other-video")
            own = server.insert_post(
                db, "Keep this caption", own_name, "video", None, ["instagram"], future,
                status="queued", tags="stay", hook="Keep this hook", cover_ms=1500,
                account_id=1, source_name="own.mp4",
            )
            twin = server.insert_post(
                db, "Other caption", other_name, "video", None, ["instagram"], future,
                status="queued", hook="Other hook", account_id=1, source_name="twin.mp4",
            )
            draft = server.insert_post(
                db, "Draft caption", own_name, "video", None, ["instagram"], future,
                status="draft", account_id=1, source_name="draft.mp4",
            )
            due = server.insert_post(
                db, "Due caption", own_name, "video", None, ["instagram"], soon,
                status="queued", account_id=1, source_name="due.mp4", prepare_note="leave me",
            )
            elsewhere = server.insert_post(
                db, "Elsewhere", other_name, "video", None, ["instagram"], future,
                status="queued", account_id=2, source_name="else.mp4",
            )
            db.execute("UPDATE post SET frame_hash = ? WHERE id = ?", ("bbbbbbbbbbbbbbbb", own))
            db.execute("UPDATE post SET frame_hash = ? WHERE id = ?", ("aaaaaaaaaaaaaaaa", twin))
            db.commit()
            picked = [row["id"] for row in server.scheduled_video_ids(db, 1)]
            self.assertEqual(picked, [due, own, twin])
            self.assertNotIn(draft, picked)
            self.assertNotIn(elsewhere, picked)
            self.assertFalse(server.reel_hash_taken(db, 1, "bbbbbbbbbbbbbbbb", except_id=own))
            self.assertTrue(server.reel_hash_taken(db, 1, "aaaaaaaaaaaaaaaa", except_id=own))

            def asker(prompt, _images):
                self.assertIn("checking an Instagram caption", prompt)
                return {"matches": False}

            with patch("server.reel_frame_hash", return_value="bbbbbbbbbbbbbbbb"), patch(
                "server.inspect_reel", return_value=pass_report("Cut 2 seconds that showed two people or a broken face.")
            ) as face, patch(
                "server.trim_edge_silence", return_value="Trimmed quiet at the start."
            ) as quiet, patch(
                "server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 20)]
            ):
                outcome, note = server.recheck_queued_post(db, own, asker=asker)
            self.assertEqual(outcome, "checked")
            self.assertNotIn("Duplicate reel.", note)
            self.assertIn("Cut 2 seconds", note)
            self.assertIn("Trimmed quiet at the start.", note)
            self.assertIn("The caption may not match this reel.", note)
            self.assertTrue(face.called)
            self.assertTrue(quiet.called)
            row = db.execute("SELECT * FROM post WHERE id = ?", (own,)).fetchone()
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["caption"], "Keep this caption")
            self.assertEqual(row["hook"], "Keep this hook")
            self.assertEqual(row["tags"], "stay")
            self.assertEqual(row["publish_at"], future)
            self.assertEqual(row["cover_ms"], 1500)
            self.assertEqual(row["networks"], "instagram")
            self.assertEqual(row["frame_hash"], "bbbbbbbbbbbbbbbb")
            self.assertEqual((media / own_name).read_bytes(), b"scheduled-video")

            for key in ("qc_face", "qc_quiet", "qc_caption"):
                server.write_setting(db, key, "0", 1)
            with patch("server.reel_frame_hash", return_value="bbbbbbbbbbbbbbbb"), patch(
                "server.inspect_reel", side_effect=AssertionError("face")
            ), patch("server.trim_edge_silence", side_effect=AssertionError("quiet")), patch(
                "server.grab_frames", side_effect=AssertionError("frames")
            ):
                outcome, note = server.recheck_queued_post(db, twin, asker=asker)
            self.assertEqual(outcome, "checked")
            self.assertEqual(note, "Duplicate reel.")
            twin_row = db.execute(
                "SELECT status, caption, hook, publish_at FROM post WHERE id = ?",
                (twin,),
            ).fetchone()
            self.assertEqual(twin_row["status"], "queued")
            self.assertEqual(twin_row["caption"], "Other caption")
            self.assertEqual(twin_row["hook"], "Other hook")
            self.assertEqual(twin_row["publish_at"], future)

            def boom(*_args, **_kwargs):
                raise AssertionError("due reel was opened")

            with patch("server.reel_frame_hash", side_effect=boom), patch(
                "server.inspect_reel", side_effect=boom
            ), patch("server.trim_edge_silence", side_effect=boom):
                outcome, note = server.recheck_queued_post(db, due)
            self.assertEqual(outcome, "skipped")
            self.assertEqual(note, "That reel is already due.")
            due_row = db.execute(
                "SELECT status, caption, prepare_note FROM post WHERE id = ?",
                (due,),
            ).fetchone()
            self.assertEqual(due_row["status"], "queued")
            self.assertEqual(due_row["caption"], "Due caption")
            self.assertEqual(due_row["prepare_note"], "leave me")
            self.assertEqual((media / own_name).read_bytes(), b"scheduled-video")

            missing = server.insert_post(
                db, "Gone", "cccccccccccccccc.mp4", "video", None, ["instagram"], future,
                status="queued", account_id=1,
            )
            outcome, note = server.recheck_queued_post(db, missing)
            self.assertEqual(outcome, "checked")
            self.assertEqual(note, "The video file is missing.")
            self.assertEqual(
                db.execute("SELECT status FROM post WHERE id = ?", (missing,)).fetchone()["status"],
                "queued",
            )
            outcome, note = server.recheck_queued_post(db, draft)
            self.assertEqual(outcome, "skipped")
            self.assertEqual(
                db.execute("SELECT status, caption FROM post WHERE id = ?", (draft,)).fetchone()["caption"],
                "Draft caption",
            )

        self.assertFalse(server.PREPARE_LOCK.locked())
        server.PREPARE_LOCK.acquire()
        try:
            self.assertFalse(server.start_recheck())
        finally:
            if server.PREPARE_LOCK.locked():
                server.PREPARE_LOCK.release()

    def test_prepare_networks_choose_where_a_reel_goes(self):
        db = memory_db()
        self.assertEqual(
            server.stored_prepare_networks(db, 1, None),
            ["facebook", "instagram"],
        )
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            (reels / "clip.mp4").write_bytes(b"copied-video")
            server.state_set(db, "reel_inbox", str(reels))
            server.write_setting(db, "prepare_networks", "instagram", 1)
            with patch("server.reel_frame_hash", return_value=""):
                post_id, error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(error)
            row = db.execute("SELECT networks FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(row["networks"], "instagram")
            server.write_setting(db, "prepare_networks", "", 1)
            before = db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"]
            with patch("server.reel_frame_hash", return_value=""):
                refused_id, refused = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(refused_id)
            self.assertEqual(refused, "Choose Facebook, Instagram, or both.")
            self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM post").fetchone()["n"], before)

        db.execute(
            "DELETE FROM app_state WHERE key = 'prepare_networks' OR key LIKE 'acct:%:prepare_networks'"
        )
        db.commit()
        plain = {"id": "plain-page", "name": "Plain", "access_token": "token-plain"}
        plain_id = server.save_connection(db, plain, "user-plain", None)
        self.assertIs(server.account_has_instagram(db, plain_id), False)
        self.assertEqual(server.stored_prepare_networks(db, plain_id, False), ["facebook"])
        server.write_setting(db, "prepare_networks", "instagram", plain_id)
        self.assertEqual(server.stored_prepare_networks(db, plain_id, False), [])
        bare = server.render_prepare_tools("", None, prepare_networks=None, has_instagram=False)
        self.assertIn('name="prepare_facebook" value="1" checked>', bare)
        self.assertIn('name="prepare_instagram" value="1" disabled>', bare)
        self.assertNotIn("<script>", bare)

        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        instagram_only = server.insert_post(
            db, "Gram", None, "video", None, ["instagram"], future, status="draft", account_id=1,
        )
        empty = server.insert_post(
            db, "None", None, "video", None, [], future, status="draft", account_id=1,
        )
        queued_ids, skipped = server.queue_drafts(db, [instagram_only, empty], account_id=1)
        self.assertEqual(queued_ids, [instagram_only])
        self.assertEqual(skipped[0]["error"], "Choose Facebook, Instagram, or both.")
        deliveries = db.execute(
            "SELECT network FROM delivery WHERE post_id = ? ORDER BY network",
            (instagram_only,),
        ).fetchall()
        self.assertEqual([item["network"] for item in deliveries], ["instagram"])
        self.assertEqual(
            db.execute("SELECT status FROM post WHERE id = ?", (empty,)).fetchone()["status"],
            "draft",
        )
        queued_only = server.insert_post(
            db, "Queued reel", None, "video", None, ["facebook", "instagram"], future,
            status="queued", account_id=1,
        )
        queued_rows = [row for row in server.list_posts(db) if row["id"] == queued_only]
        queued_page = server.render_workshop(
            None, list(server.unique_posts(queued_rows)), [], None, [], None, False,
            selected_id=queued_only,
        )
        self.assertNotIn('value="networks"', queued_page)

        with isolated_app():
            db = server.connect_db()
            try:
                page = {
                    "id": "page-both",
                    "name": "Both",
                    "access_token": "token-both",
                    "instagram_business_account": {"id": "ig-both", "username": "both"},
                }
                account_id = server.save_connection(db, page, "user-both", None)
                draft_id = server.insert_post(
                    db, "Draft reel", None, "video", None, ["facebook", "instagram"], future,
                    status="draft", account_id=account_id,
                )
                db.execute(
                    "UPDATE post SET trial = 'manual', ask_comment = 1, comment_ask = ? WHERE id = ?",
                    ("What song?", draft_id),
                )
                queued_id = server.insert_post(
                    db, "Stay queued", None, "video", None, ["facebook", "instagram"], future,
                    status="queued", account_id=account_id,
                )
                db.commit()
            finally:
                db.close()

            shown = FakeHandler(path=f"/studio?draft={draft_id}")
            server.Handler.do_GET(shown)
            prepare = server.render_prepare_tools("", None, prepare_networks=["facebook", "instagram"], has_instagram=True)
            self.assertIn('name="prepare_facebook" value="1" checked>', prepare)
            self.assertIn('name="prepare_instagram" value="1" checked>', prepare)
            self.assertIn('name="action" value="networks"', shown.html)
            self.assertIn(f'form="networks-{draft_id}"', shown.html)
            self.assertIn(f'id="networks-{draft_id}"', shown.html)

            started = FakeHandler()
            with patch("server.start_prepare", return_value=True) as prepared:
                server.Handler.handle_planner_settings(started, {
                    "action": ["prepare"],
                    "count": ["7"],
                    "prepare_facebook": ["1"],
                    "next": ["/studio"],
                })
            self.assertTrue(prepared.called)
            self.assertEqual(started.location, "/studio")
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "prepare_networks", account_id), "facebook")
            finally:
                db.close()

            blocked = FakeHandler()
            with patch("server.start_prepare", side_effect=AssertionError("prepare")):
                server.Handler.handle_planner_settings(blocked, {"action": ["prepare"], "count": ["7"]})
            self.assertEqual(blocked.location, "/studio")
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "prepare_networks", account_id), "")
                self.assertEqual(
                    server.read_setting(db, "planner_notice", account_id),
                    "Choose Facebook, Instagram, or both.",
                )
            finally:
                db.close()

            checked = FakeHandler()
            with patch("server.start_recheck", return_value=True) as rechecked:
                server.Handler.handle_planner_settings(checked, {"action": ["recheck"]})
            self.assertTrue(rechecked.called)
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "prepare_networks", account_id), "")
            finally:
                db.close()

            saved = FakeHandler()
            with patch.object(server.WAKE, "set") as woken:
                server.Handler.handle_planner_settings(saved, {
                    "action": ["networks"],
                    "post_id": [str(draft_id)],
                    "facebook": ["1"],
                    "view": ["month"],
                    "network": ["instagram"],
                })
                woken.assert_not_called()
            self.assertEqual(
                saved.location,
                f"/studio?draft={draft_id}&network=instagram",
            )
            db = server.connect_db()
            try:
                changed = db.execute(
                    "SELECT networks, trial, ask_comment, comment_ask, publish_at FROM post WHERE id = ?",
                    (draft_id,),
                ).fetchone()
            finally:
                db.close()
            self.assertEqual(changed["networks"], "facebook")
            self.assertEqual(changed["trial"], "")
            self.assertEqual(changed["ask_comment"], 0)
            self.assertEqual(changed["comment_ask"], "What song?")
            self.assertEqual(changed["publish_at"], future)
            held = FakeHandler()
            with patch.object(server.WAKE, "set") as still:
                server.Handler.handle_planner_settings(held, {
                    "action": ["networks"],
                    "post_id": [str(queued_id)],
                    "instagram": ["1"],
                })
                still.assert_not_called()
            db = server.connect_db()
            try:
                kept = db.execute(
                    "SELECT networks, status FROM post WHERE id = ?",
                    (queued_id,),
                ).fetchone()
                notice = server.read_setting(db, "planner_notice", account_id)
            finally:
                db.close()
            self.assertEqual(kept["networks"], "facebook,instagram")
            self.assertEqual(kept["status"], "queued")
            self.assertEqual(notice, "Only a draft can change where it posts.")

        quiet = server.render_prepare_tools("", None, prepare_networks=[], has_instagram=True)
        self.assertIn('name="prepare_facebook" value="1">', quiet)
        self.assertIn('name="prepare_instagram" value="1">', quiet)
        self.assertNotIn('name="prepare_facebook" value="1" checked>', quiet)
        self.assertNotIn('name="prepare_instagram" value="1" checked>', quiet)


class QueueBatchTests(unittest.TestCase):
    def test_day_and_list_calendar_views(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                day = (datetime.now(server.IST) + timedelta(days=2)).date().isoformat()
                moment = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
                server.insert_post(
                    db, "Calendar view post", None, None, None, ["facebook"],
                    moment, status="queued", account_id=account_id,
                )
            finally:
                db.close()
            listed = FakeHandler(path="/schedule?view=list")
            server.Handler.do_GET(listed)
            self.assertEqual(listed.status, 200)
            self.assertIn("Upcoming", listed.html)
            self.assertIn("Calendar view post", listed.html)
            day = FakeHandler(path=f"/schedule?view=day&day={day}")
            server.Handler.do_GET(day)
            self.assertEqual(day.status, 200)
            self.assertIn("Calendar view post", day.html)
            self.assertIn("Day", day.html)

    def test_select_all_checks_every_draft_without_queueing(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                moment = (datetime.now(server.IST) + timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
                future = moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()
                first = server.insert_post(db, "One", None, None, None, ["instagram"], future, status="draft")
                second = server.insert_post(db, "Two", None, None, None, ["facebook"], future, status="draft")
            finally:
                db.close()
            plain = Recorder()
            server.Handler.handle_studio(plain, {"draft": [str(first)]})
            self.assertIn(f'name="post_id" value="{first}"', plain.html)
            self.assertIn(f'name="post_id" value="{second}"', plain.html)
            self.assertNotIn(f'name="post_id" value="{first}" checked', plain.html)
            self.assertNotIn(f'name="post_id" value="{second}" checked', plain.html)
            self.assertIn(f'href="/studio?draft={first}&select=all"', plain.html)
            self.assertIn(">Select all</a>", plain.html)
            self.assertIn(">Clear selection</a>", plain.html)
            marked = Recorder()
            server.Handler.handle_studio(marked, {"draft": [str(first)], "select": ["all"]})
            self.assertIn(f'name="post_id" value="{first}" checked', marked.html)
            self.assertIn(f'name="post_id" value="{second}" checked', marked.html)
            self.assertIn(f'href="/studio?draft={first}&select=all"', marked.html)
            self.assertIn(f'href="/studio?draft={second}&select=all"', marked.html)
            self.assertIn(f'href="/studio?draft={first}"', marked.html)
            self.assertIn('class="pill on"', marked.html)
            self.assertIn(">Schedule</button>", marked.html)
            self.assertIn("Delete checked drafts", marked.html)
            self.assertIn(f'form="delete-draft-{first}"', marked.html)
            self.assertIn(f'id="delete-draft-{first}"', marked.html)
            self.assertIn(">Delete</button>", marked.html)
            ignored = Recorder()
            server.Handler.handle_studio(ignored, {"select": ["yes"]})
            self.assertNotIn(f'name="post_id" value="{first}" checked', ignored.html)
            self.assertIn(">Select all</a>", ignored.html)
            db = server.connect_db()
            try:
                drafts = [item for item in server.unique_posts(server.list_posts(db)) if item["row"]["status"] == "draft"]
                running = server.render_workshop(
                    None,
                    drafts,
                    [],
                    None,
                    [],
                    {"stage": "prepare", "file": "a.mp4", "done": 0, "total": 1, "created": [], "skipped": []},
                    False,
                    selected_id=first,
                    select_all=True,
                )
            finally:
                db.close()
            self.assertIn(f'name="post_id" value="{first}" checked', running)
            self.assertIn(f'name="post_id" value="{second}" checked', running)
            self.assertIn(">Select all</a>", running)
            self.assertNotIn("Queue checked drafts", running)
            self.assertNotIn("Delete checked drafts", running)
            self.assertNotIn('form="delete-draft-', running)
            self.assertIn("Queue stays off", running)
            self.assertIn('data-poll="progress"', running)
            self.assertNotIn("<script", running.replace(server.UPDATES_SCRIPT, "").replace(server.PROGRESS_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
            db = server.connect_db()
            try:
                statuses = {
                    row["id"]: row["status"]
                    for row in db.execute("SELECT id, status FROM post WHERE id IN (?, ?)", (first, second))
                }
            finally:
                db.close()
            self.assertEqual(statuses, {first: "draft", second: "draft"})

    def test_month_view_shows_four_weeks_and_keeps_the_open_post(self):
        db = memory_db()
        start = server.planner_monday()
        later = (start + timedelta(days=8, hours=15)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        edge = (start + timedelta(days=27, hours=11)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        outside = (start + timedelta(days=28, hours=11)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        second = server.insert_post(db, "Second week post", None, None, None, ["instagram"], later, status="queued", tags="monthtag")
        last = server.insert_post(db, "Last month day", None, None, None, ["instagram"], edge, status="queued")
        server.insert_post(db, "Outside month post", None, None, None, ["instagram"], outside, status="queued")
        rows = server.list_posts(db)
        week = server.render_schedule(rows, selected_id=second)
        month = server.render_schedule(rows, selected_id=second, select_all=True, month=True)
        self.assertEqual(week.count('<div class="week">'), 1)
        self.assertEqual(week.count('class="day-name"'), 7)
        self.assertIn(">This week</h2>", week)
        self.assertIn('class="on" href="/schedule?post=%s"' % second, week)
        self.assertIn(f'href="/schedule?post={second}&view=month"', week)
        week_calendar = week.split('<div class="calendar-block">', 1)[1].split("<!-- /calendar -->", 1)[0]
        month_calendar = month.split('<div class="calendar-block">', 1)[1].split("<!-- /calendar -->", 1)[0]
        self.assertNotIn("Second week post", week_calendar)
        self.assertNotIn(">monthtag ", week)
        self.assertEqual(month.count('<div class="week">'), 4)
        self.assertEqual(month.count('class="day-name"'), 28)
        self.assertEqual(month.count('class="day-month"'), 4)
        self.assertIn(">This month</h2>", month)
        self.assertIn("Second week post", month_calendar)
        self.assertIn("Last month day", month_calendar)
        self.assertNotIn(">monthtag 1</span>", month)
        self.assertNotIn("Outside month post", month_calendar)
        self.assertIn(f'href="/schedule?post={second}&select=all&view=month"', month)
        self.assertIn(f'href="/schedule?post={last}&select=all&view=month"', month)
        self.assertIn(f'href="/schedule?post={second}&select=all">Week</a>', month)
        self.assertIn('name="view" value="month"', month)
        self.assertNotIn("<script", month.replace(server.UPDATES_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
        self.assertNotIn("<script", week.replace(server.UPDATES_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
        with isolated_app():
            fake = Recorder()
            server.Handler.handle_schedule(fake, {"view": ["month"], "post": ["4"]})
            self.assertEqual(fake.html.count('<div class="week">'), 4)
            self.assertIn('href="/schedule?post=4&view=month"', fake.html)
            self.assertNotIn("<script", fake.html.replace(server.UPDATES_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
            other = Recorder()
            server.Handler.handle_schedule(other, {"view": ["week"]})
            self.assertEqual(other.html.count('<div class="week">'), 1)
            self.assertIn(">This week</h2>", other.html)
            back = Recorder()
            server.Handler.handle_planner_settings(back, {"action": ["delete"], "view": ["month"], "next": ["/schedule"]})
            self.assertEqual(back.location, "/schedule?view=month")

    def test_month_view_can_reach_more_weeks(self):
        db = memory_db()
        start = server.planner_monday()
        far = (start + timedelta(days=38, hours=15)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        beyond = (start + timedelta(days=66, hours=11)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        past_four = server.insert_post(db, "Far month post", None, None, None, ["instagram"], far, status="queued")
        past_eight = server.insert_post(db, "Eighth week post", None, None, None, ["instagram"], beyond, status="queued")
        rows = server.list_posts(db)
        four = server.render_schedule(rows, month=True)
        eight = server.render_schedule(rows, month=True, weeks=8)
        later = server.render_schedule(rows, month=True, weeks=4, start=(start + timedelta(days=28)).strftime("%Y-%m-%d"))
        self.assertEqual(four.count('<div class="week">'), 4)
        self.assertIn("Far month post", eight)
        self.assertEqual(eight.count('<div class="week">'), 8)
        self.assertEqual(eight.count('class="day-name"'), 56)
        self.assertIn(">8 weeks</h2>", eight)
        self.assertIn(f'data-post="{past_four}"', eight)
        self.assertNotIn(f'data-post="{past_eight}"', eight)
        self.assertIn("Later", eight)
        self.assertIn("weeks=8", eight)
        self.assertIn("start=", eight)
        self.assertNotIn("Far month post", four)
        self.assertNotIn(f'data-post="{past_four}"', four)
        shifted = later.split('class="calendar-block">', 1)[1]
        first_day = shifted.split('data-day="', 1)[1].split('"', 1)[0]
        self.assertEqual(first_day, (start + timedelta(days=28)).date().isoformat())
        self.assertIn("Earlier", later)
        self.assertIn("This month</a>", later)
        self.assertIn("Far month post", later)
        self.assertNotIn("Eighth week post", later)
        self.assertNotIn("<script>", four.replace(server.UPDATES_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
        with isolated_app():
            fake = Recorder()
            server.Handler.handle_schedule(fake, {"view": ["month"], "weeks": ["8"], "start": [(start + timedelta(days=7)).strftime("%Y-%m-%d")]})
            self.assertEqual(fake.html.count('<div class="week">'), 8)
            self.assertIn("Later", fake.html)
            self.assertIn("Earlier", fake.html)

    def test_checked_drafts_can_be_deleted_without_touching_other_posts(self):
        with isolated_app():
            future = "2099-06-01T04:30:00+00:00"
            own = "bbbbbbbbbbbbbbbb.mp4"
            shared = "aaaaaaaaaaaaaaaa.mp4"
            server.MEDIA_DIR.mkdir(mode=0o700, exist_ok=True)
            server.THUMB_DIR.mkdir(mode=0o700, exist_ok=True)
            (server.MEDIA_DIR / own).write_bytes(b"own-video")
            (server.MEDIA_DIR / shared).write_bytes(b"shared-video")
            db = server.connect_db()
            try:
                gone = server.insert_post(
                    db, "Gone", own, "video", None, ["instagram"], future, status="draft", frame_ms="1000,2000"
                )
                keep = server.insert_post(db, "Keep", shared, "video", None, ["instagram"], future, status="draft")
                twin = server.insert_post(db, "Twin", shared, "video", None, ["instagram"], future, status="draft")
                queued = server.insert_post(db, "Later", None, None, None, ["facebook"], future, status="queued")
                db.execute(
                    "INSERT INTO delivery (post_id, network, status, updated_at) VALUES (?, 'instagram', 'draft', ?)",
                    (gone, server.now_iso()),
                )
                db.commit()
                server.write_thumb(f"cover:{gone}", b"\xff\xd8" + b"x" * 40)
                server.write_thumb(f"frame:{gone}:0", b"\xff\xd8" + b"y" * 40)
                server.write_thumb("media:" + own, b"\xff\xd8" + b"z" * 40)
                server.write_thumb("media:" + shared, b"\xff\xd8" + b"q" * 40)
                drafts = [item for item in server.unique_posts(server.list_posts(db)) if item["row"]["status"] == "draft"]
                html = server.render_workshop(None, drafts, [], None, [], None, False, selected_id=gone)
                side = server.render_schedule(server.list_posts(db), selected_id=gone)
            finally:
                db.close()
            self.assertIn("Delete checked drafts", html)
            self.assertIn(f'<form id="delete-draft-{gone}" method="post" action="/planner/settings">', html)
            self.assertIn(">Delete</button>", html)
            self.assertNotIn(">Discard</button>", html)
            self.assertNotIn("<script", html.replace(server.UPDATES_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
            self.assertIn('class="reel-frame"', side)
            self.assertIn("aspect-ratio: 9 / 16", server.SHELL_CSS)
            self.assertNotIn('<video class="thumb"', side)
            self.assertNotIn("<script", side.replace(server.UPDATES_SCRIPT, "").replace(server.DRAG_SCRIPT, "").replace(server.DRAFT_FILTER_SCRIPT, ""))
            fake = Recorder()
            server.Handler.handle_planner_settings(
                fake, {"action": ["delete"], "post_id": [str(gone), str(queued), "nope"], "next": ["/studio"]}
            )
            self.assertEqual(fake.status, 302)
            self.assertEqual(fake.location, "/studio")
            db = server.connect_db()
            try:
                self.assertIsNone(db.execute("SELECT id FROM post WHERE id = ?", (gone,)).fetchone())
                self.assertEqual(
                    db.execute("SELECT COUNT(*) AS n FROM delivery WHERE post_id = ?", (gone,)).fetchone()["n"],
                    0,
                )
                self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (keep,)).fetchone()["status"], "draft")
                self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (twin,)).fetchone()["status"], "draft")
                self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (queued,)).fetchone()["status"], "queued")
                self.assertEqual(server.state_get(db, "planner_notice"), "Deleted 1 draft. Only a draft can be deleted.")
                self.assertFalse((server.MEDIA_DIR / own).is_file())
                self.assertTrue((server.MEDIA_DIR / shared).is_file())
                self.assertIsNone(server.thumb_file(f"cover:{gone}"))
                self.assertIsNone(server.thumb_file(f"frame:{gone}:0"))
                self.assertIsNone(server.thumb_file("media:" + own))
                self.assertIsNotNone(server.thumb_file("media:" + shared))
                queued_page = server.render_schedule([row for row in server.list_posts(db) if row["id"] == queued], selected_id=queued)
            finally:
                db.close()
            self.assertIn(">Discard</button>", queued_page)
            empty = Recorder()
            server.Handler.handle_planner_settings(empty, {"action": ["delete"]})
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "planner_notice"), "Choose a draft first.")
                self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (keep,)).fetchone()["status"], "draft")
            finally:
                db.close()

    def test_queue_checks_only_future_drafts_and_a_fake_publisher_can_be_cancelled(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        past = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "Later", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["instagram"], future, status="draft"
        )
        other = server.insert_post(
            db, "Stay", "bbbbbbbbbbbbbbbb.mp4", "video", None, ["instagram"], future, status="draft"
        )
        old = server.insert_post(
            db, "Old", "cccccccccccccccc.mp4", "video", None, ["instagram"], past, status="draft"
        )
        live = server.insert_post(db, "Live", None, None, None, ["facebook"], server.now_iso(), status="queued")
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (live,))
        db.commit()
        queued, skipped = server.queue_drafts(db, [post_id])
        self.assertEqual(queued, [post_id])
        self.assertEqual(skipped, [])
        self.assertEqual(db.execute("SELECT status FROM delivery WHERE post_id = ?", (post_id,)).fetchone()["status"], "queued")
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (other,)).fetchone()["status"], "draft")
        called = []
        server.run_due(db, publisher=lambda _db, claimed: called.append(claimed))
        self.assertEqual(called, [])
        self.assertTrue(server.cancel_post(db, post_id))
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "cancelled")
        missed, missed_notes = server.queue_drafts(db, [old, live])
        self.assertEqual(missed, [])
        self.assertIn("future", missed_notes[0]["error"])
        self.assertIn("Only a draft", missed_notes[1]["error"])
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (old,)).fetchone()["status"], "draft")
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (live,)).fetchone()["status"], "published")
        due = server.insert_post(db, "Due", None, None, None, ["facebook"], server.now_iso(), status="queued")
        called.clear()
        server.run_due(db, publisher=lambda _db, claimed: called.append(claimed))
        self.assertEqual(called, [due])
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (other,)).fetchone()["status"], "draft")

    def test_thumb_offset_is_sent_only_when_a_cover_was_chosen(self):
        calls = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            if str(path).endswith("/media"):
                return {"id": "cont1", "uri": "https://rupload.example/ig"}
            if fields.get("upload_phase") == "start":
                return {"video_id": "vid1", "upload_url": "https://rupload.example/vid1"}
            return {"id": "pub1", "success": True}

        post = {
            "caption": "Hello",
            "hook": "Hey",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
            "cover_ms": 1500,
        }
        with patch("server.graph_post", fake_post), patch("server.upload_bytes", lambda *_args: {"success": True}), patch(
            "server.wait_ig_ready", return_value="FINISHED"
        ):
            server.publish_instagram(post, "page-token", "ig1")
        self.assertEqual(calls[0][1]["caption"], "Hey\nHello")
        self.assertEqual(calls[0][1]["thumb_offset"], 1500)
        self.assertNotIn("cover_url", calls[0][1])
        self.assertNotIn("audio_id", calls[0][1])
        calls.clear()
        with patch("server.graph_post", fake_post), patch("server.upload_bytes", lambda *_args: {"success": True}), patch(
            "server.wait_fb_reel_ready", return_value="ready"
        ):
            server.publish_facebook(post, "page-token", "page1")
        finish = calls[1][1]
        self.assertEqual(finish["description"], "Hey\nHello")
        self.assertNotIn("thumb_offset", finish)
        self.assertIsNone(server.cover_offset({"caption": "Hello"}))
        self.assertEqual(server.cover_offset({"cover_ms": 0}), 0)
        self.assertEqual(server.outgoing_caption({"hook": "Hey", "caption": "Hello"}), "Hey\nHello")
        self.assertEqual(
            server.outgoing_caption({"hook": "Hey", "caption": "Hello", "tags": "sunny,loved"}),
            "Hey\nHello\n\n#sunny #loved",
        )
        self.assertEqual(
            server.outgoing_caption({"hook": "Hey", "caption": "Hello #sunny", "tags": "sunny,loved"}),
            "Hey\nHello #sunny\n\n#loved",
        )
        self.assertLessEqual(len(server.outgoing_caption({"caption": "a" * 2200, "tags": "sunny"})), 2200)
        self.assertTrue(server.client_disconnected(BrokenPipeError("gone")))
        self.assertTrue(server.client_disconnected(ssl.SSLError("bad length")))
        self.assertFalse(server.client_disconnected(RuntimeError("down")))
        try:
            raise BrokenPipeError("gone")
        except BrokenPipeError:
            server.Handler.handle_error(object())


def row_dict(row):
    return {key: row[key] for key in row.keys()}


class FeatureCoverageTests(unittest.TestCase):
    """Screens and flows the earlier tests do not drive. Nothing here calls Meta."""

    def test_clip_caption_keeps_short_text_and_trims_the_rest(self):
        self.assertEqual(server.clip_caption("Hi", "There"), ("Hi", "There"))
        self.assertEqual(server.clip_caption(None, None), ("", ""))
        self.assertEqual(server.clip_caption("  hi  ", " there "), ("  hi  ", " there "))
        hook = "H" * 100
        caption = "C" * 3000
        kept_hook, kept_caption = server.clip_caption(hook, caption)
        self.assertEqual(kept_hook, hook)
        self.assertEqual(len(kept_caption), 2200 - len(hook) - 1)
        self.assertEqual(len(server.combined_text(kept_hook, kept_caption)), 2200)
        trimmed_hook, dropped = server.clip_caption("H" * 2300, "still here")
        self.assertEqual(trimmed_hook, "H" * 2200)
        self.assertEqual(dropped, "")
        self.assertEqual(server.clip_caption("", "C" * 2300), ("", "C" * 2200))
        self.assertEqual(server.clip_caption("H" * 2300, ""), ("H" * 2200, ""))
        self.assertEqual(server.chosen_index("2", 3), 2)
        self.assertEqual(server.chosen_index("9", 3), 0)
        self.assertEqual(server.chosen_index("nope", 3), 0)
        self.assertEqual(server.merge_tags(["Sun!", "sunny"], ["loved"]), ["sun", "sunny", "loved"])
        self.assertEqual(server.parse_model_json({"frame": 1}), {"frame": 1})
        self.assertEqual(server.parse_model_json('note {"frame": 2}'), {"frame": 2})
        with self.assertRaises(RuntimeError):
            server.parse_model_json("nope")
        with self.assertRaises(RuntimeError):
            server.parse_model_json("[1]")
        voice = server.caption_prompt(" warm \n short ", ["sunny"])
        self.assertIn("warm short", voice)
        self.assertIn("#sunny", voice)
        self.assertIn("3", server.cover_prompt(3))
        self.assertEqual(server.insight_number({"total_value": {"value": 7}}), 7)
        self.assertEqual(server.insight_number({"values": [{"value": 2}, {"value": 3}]}), 5)
        self.assertIsNone(server.insight_number({}))

    def test_saved_files_list_only_the_newest_eight(self):
        with temp_media() as media:
            for index in range(1, 10):
                path = media / f"{index:016x}.mp4"
                path.write_bytes(b"clip")
                os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
            (media / "notes.txt").write_bytes(b"no")
            os.utime(media / "notes.txt", (1_700_000_100, 1_700_000_100))
            upper = media / "ABCDEF0123456789.mp4"
            upper.write_bytes(b"no")
            os.utime(upper, (1_700_000_100, 1_700_000_100))
            (media / "aaaaaaaaaaaaaaaa.mp4.bak").write_bytes(b"no")
            (media / "bbbbbbbbbbbbbbbb.mp4").mkdir()
            found = server.list_library()
        self.assertEqual(found, [f"{index:016x}.mp4" for index in range(9, 1, -1)])

    def test_saved_files_follow_the_account_workspace_without_a_request_scope(self):
        with isolated_app():
            db = server.connect_db()
            try:
                server.clear_request_scope()
                moment = server.now_iso()
                db.execute(
                    "INSERT OR IGNORE INTO workspace (id, name, settings_json, created_at, updated_at) VALUES (2, 'Two', '{}', ?, ?)",
                    (moment, moment),
                )
                server.set_request_scope(2, None, "owner")
                try:
                    account_id = server.save_connection(
                        db,
                        {"id": "page2", "name": "Two", "access_token": "token2"},
                        "user2", None,
                    )
                finally:
                    server.clear_request_scope()
                name = "1234567890abcdef.mp4"
                (server.MEDIA_DIR / name).write_bytes(b"clip")
                db.execute(
                    "INSERT INTO media_file (name, account_id, workspace_id, kind, size, created_at) VALUES (?, ?, 2, 'video', 4, ?)",
                    (name, account_id, moment),
                )
                db.commit()
                found = server.list_library(db, account_id)
            finally:
                db.close()
            self.assertEqual(found, [name])

    def test_a_stopped_prepare_is_marked_done_unless_one_is_running(self):
        self.assertFalse(server.PREPARE_LOCK.locked())
        with isolated_app():
            server.clear_stale_prepare()
            db = server.connect_db()
            try:
                self.assertIsNone(server.load_prepare_status(db))
                server.state_set(db, "prepare_status", json.dumps({"stage": "done", "skipped": []}))
            finally:
                db.close()
            server.clear_stale_prepare()
            db = server.connect_db()
            try:
                self.assertEqual(server.load_prepare_status(db)["skipped"], [])
                server.state_set(db, "prepare_status", json.dumps({
                    "stage": "prepare",
                    "skipped": [{"file": "a.mp4", "error": "bad"}],
                }))
            finally:
                db.close()
            server.PREPARE_LOCK.acquire()
            try:
                server.clear_stale_prepare()
                db = server.connect_db()
                try:
                    held = server.load_prepare_status(db)
                finally:
                    db.close()
                self.assertEqual(held["stage"], "prepare")
                self.assertEqual(held["skipped"], [{"file": "a.mp4", "error": "bad"}])
            finally:
                if server.PREPARE_LOCK.locked():
                    server.PREPARE_LOCK.release()
            db = server.connect_db()
            try:
                server.state_set(db, "prepare_status", json.dumps({
                    "stage": "fill",
                    "skipped": [{"file": "a.mp4", "error": "bad"}],
                }))
            finally:
                db.close()
            server.clear_stale_prepare()
            db = server.connect_db()
            try:
                stopped = server.load_prepare_status(db)
            finally:
                db.close()
        self.assertEqual(stopped["stage"], "done")
        self.assertEqual(stopped["skipped"][0]["file"], "a.mp4")
        self.assertEqual(stopped["skipped"][-1]["error"], "The prepare stopped. Run it again.")
        self.assertFalse(server.PREPARE_LOCK.locked())

    def test_home_shows_a_small_page_note_and_recent_posts(self):
        soon = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        soon_row = {
            "page_name": "Aanya Shetty",
            "ig_username": "aanyashetty97",
            "updated_at": soon,
            "user_token_expires_at": soon,
        }
        soon_page = server.render_home(soon_row, None, None)
        self.assertIn("renew", soon_page)
        empty_login = dict(soon_row, user_token_expires_at=None)
        self.assertNotIn("renew", server.render_home(empty_login, None, None))
        self.assertNotIn("valid until", server.render_home(empty_login, None, None))
        bare = {"page_name": "Aanya Shetty", "ig_user_id": None, "ig_username": None}
        disconnected = server.render_compose(bare)
        self.assertIn("disabled", disconnected)
        self.assertIn('value="facebook" checked', disconnected)
        self.assertNotIn('value="instagram" checked', disconnected)

        payload = {
            "facebook": {
                "followers": 4,
                "views": None,
                "interactions": None,
                "views_label": "Views",
                "interactions_label": "Interactions",
                "note": "Facebook only returns view and interaction totals for Pages with at least 100 likes. Recent posts are still listed.",
                "errors": ["page said <no>"],
                "posts": [{
                    "caption": "Hello <b>",
                    "when": "21 Oct 2026, 18:00 IST",
                    "likes": 2,
                    "comments": 1,
                    "link": "https://example.com/a?q=<x>",
                }],
            },
            "instagram": {
                "followers": 20,
                "views": 9,
                "interactions": 4,
                "reach": 3,
                "views_label": "Views",
                "interactions_label": "Interactions",
                "errors": [],
                "posts": [{
                    "caption": "Reel",
                    "when": "21 Oct 2026, 18:00 IST",
                    "likes": 5,
                    "comments": 1,
                    "link": "https://example.com/ig",
                }],
            },
            "errors": ["shared <err>"],
        }
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db, expiry="2099-01-01T00:00:00+00:00")
                server.state_set(db, "token_notice", "<script>alert(1)</script>")
                server.store_analytics(db, payload)
            finally:
                db.close()
            fake = FakeHandler()
            server.Handler.handle_home(fake)
        self.assertEqual(fake.status, 200)
        self.assertIn("@aanyashetty97", fake.html)
        self.assertIn("valid until", fake.html)
        self.assertIn('action="/analytics/refresh"', fake.html)
        self.assertNotIn('href="/auth/meta/start"', fake.html)
        self.assertIn("at least 100 likes", fake.html)
        self.assertIn("Hello &lt;b&gt;", fake.html)
        self.assertIn("https://example.com/a?q=&lt;x&gt;", fake.html)
        self.assertIn("page said &lt;no&gt;", fake.html)
        self.assertIn("shared &lt;err&gt;", fake.html)
        self.assertIn("&lt;script&gt;", fake.html)
        self.assertNotIn("<script>", fake.html)
        self.assertNotIn("Better recent Instagram times", fake.html)
        self.assertIn("<strong>—</strong>", fake.html)
        self.assertIn("<strong>20</strong>", fake.html)
        self.assertIn("<strong>3</strong>", fake.html)

    def test_analytics_fetch_uses_a_fake_graph(self):
        db = memory_db()
        save_sample_connection(db)
        row = row_dict(server.load_connection(db))
        db.close()

        def page_profile(path, params):
            self.assertEqual(params.get("access_token"), "page-token")
            if path == row["page_id"]:
                return {"followers_count": 4, "name": "Aanya Shetty"}, None
            if path == row["ig_user_id"]:
                return {"username": "aanyashetty97", "followers_count": 20}, None
            return None, "unexpected path"

        def totals(path, token, metric, since, until, extra=None):
            self.assertEqual(token, "page-token")
            if str(path).startswith(row["page_id"]):
                return None, None
            self.assertEqual(extra, {"metric_type": "total_value"})
            return {"reach": 3, "views": 9, "total_interactions": 4}[metric], None

        with patch("server.graph_optional", side_effect=page_profile), patch("server.summed_metric", side_effect=totals), patch(
            "server.recent_facebook_posts", return_value=([{"caption": "Hi <b>", "likes": 1}], None)
        ), patch("server.recent_instagram_posts", return_value=([{"caption": "Reel", "likes": 2}], None)):
            payload = server.fetch_analytics(row)
        self.assertIn("at least 100 likes", payload["facebook"]["note"])
        self.assertEqual(payload["facebook"]["followers"], 4)
        self.assertEqual(payload["facebook"]["posts"][0]["caption"], "Hi <b>")
        self.assertEqual(payload["instagram"]["followers"], 20)
        self.assertEqual(payload["instagram"]["reach"], 3)
        self.assertEqual(payload["instagram"]["views"], 9)
        self.assertEqual(payload["instagram"]["interactions"], 4)
        self.assertEqual(payload["errors"], [])

        def views_present(path, token, metric, since, until, extra=None):
            if str(path).startswith(row["page_id"]) and metric == "page_media_view":
                return 0, None
            if str(path).startswith(row["page_id"]):
                return None, None
            return {"reach": 1, "views": 1, "total_interactions": 1}[metric], None

        with patch("server.graph_optional", side_effect=page_profile), patch("server.summed_metric", side_effect=views_present), patch(
            "server.recent_facebook_posts", return_value=([], None)
        ), patch("server.recent_instagram_posts", return_value=([], None)):
            counted = server.fetch_analytics(row)
        self.assertNotIn("note", counted["facebook"])

        def failed(path, params):
            return None, "connection refused"

        def failed_totals(*_args, **_kwargs):
            return None, "timed out"

        def failed_posts(*_args, **_kwargs):
            return [], "temporary failure in name resolution"

        with patch("server.graph_optional", side_effect=failed), patch("server.summed_metric", side_effect=failed_totals), patch(
            "server.recent_facebook_posts", side_effect=failed_posts
        ), patch("server.recent_instagram_posts", side_effect=failed_posts):
            broken = server.fetch_analytics(row)
        self.assertTrue(server.transient_failure(broken))
        self.assertIn("connection refused", server.snapshot_messages(broken))
        broken["facebook"]["errors"].append("permission denied")
        self.assertFalse(server.transient_failure(broken))
        self.assertFalse(server.transient_failure({"facebook": {"errors": []}, "errors": []}))
        alone = dict(row)
        alone["ig_user_id"] = None
        with patch("server.graph_optional", side_effect=page_profile), patch("server.summed_metric", side_effect=totals), patch(
            "server.recent_facebook_posts", return_value=([], None)
        ):
            facebook_only = server.fetch_analytics(alone)
        self.assertIsNone(facebook_only["instagram"])

    def test_analytics_shows_movement_best_posts_and_audience(self):
        self.assertEqual(server.post_score({"likes": 1, "comments": 2, "saves": 3, "shares": 4}), 10)
        stats = server.render_post_stats({
            "likes": 0, "comments": 0, "views": 12, "reach": 0, "saves": 1, "shares": 0,
        })
        self.assertIn('class="stat views"', stats)
        self.assertIn(">Views</span><strong>12</strong>", stats)
        self.assertIn(">Saves</span><strong>1</strong>", stats)
        self.assertIn(">Likes</span><strong>0</strong>", stats)
        self.assertNotIn(">Reach<", stats)
        self.assertNotIn(">Shares<", stats)
        best, rest = server.split_best([
            {"caption": "Quiet", "likes": 0, "comments": 0},
            {"caption": "Strong #Fit", "likes": 9, "comments": 1, "saves": 2, "shares": 1},
            {"caption": "Also", "likes": 3},
        ])
        self.assertEqual(best["caption"], "Strong #Fit")
        self.assertEqual([item["caption"] for item in rest], ["Quiet", "Also"])
        self.assertEqual(
            server.stronger_hashtags([
                {"caption": "Weak #Skip", "likes": 1},
                {"caption": "Top #Fit #Night", "likes": 12},
                {"caption": "Mid #Daily", "likes": 4},
            ]),
            ["#Fit", "#Night"],
        )
        self.assertEqual(server.stronger_hashtags([{"caption": "Quiet #Nope", "likes": 0}]), [])
        cities = {
            "data": [{
                "total_value": {
                    "breakdowns": [{
                        "results": [
                            {"dimension_values": ["Mumbai"], "value": 10},
                            {"dimension_values": ["Delhi"], "value": 4},
                        ]
                    }]
                }
            }]
        }
        ages = {"data": [{"values": [{"value": {"F.25-34": 5, "M.25-34": 3, "F.18-24": 1}}]}]}
        self.assertEqual(server.top_labels(server.breakdown_pairs(cities), 3), ["Mumbai", "Delhi"])
        self.assertEqual(server.top_labels(server.age_pairs(server.breakdown_pairs(ages)), 1), ["25-34"])
        with patch("server.graph_optional", return_value=(None, "missing")):
            self.assertIsNone(server.read_audience("ignored", "page-token"))

        series = {
            "data": [{
                "values": [
                    {"end_time": "2026-10-17T00:00:00+00:00", "value": 10},
                    {"end_time": "2026-10-24T00:00:00+00:00", "value": 14},
                ]
            }]
        }
        with patch("server.graph_optional", return_value=(series, None)):
            self.assertEqual(server.series_delta("ig/insights", "page-token", "follower_count"), 4)
        distant = {
            "data": [{
                "values": [
                    {"end_time": "2026-10-01T00:00:00+00:00", "value": 10},
                    {"end_time": "2026-10-24T00:00:00+00:00", "value": 14},
                ]
            }]
        }
        with patch("server.graph_optional", return_value=(distant, None)):
            self.assertIsNone(server.series_delta("ig/insights", "page-token", "follower_count"))

        posts = [{"id": "ig1", "likes": 1}]

        def insights(path, params):
            self.assertEqual(params.get("access_token"), "page-token")
            if path == "ig1/insights" and params.get("metric") == "reach,saved,shares":
                return {
                    "data": [
                        {"name": "reach", "values": [{"value": 80}]},
                        {"name": "saved", "total_value": {"value": 3}},
                        {"name": "shares", "values": [{"value": 2}]},
                    ]
                }, None
            if path == "ig1/insights" and params.get("metric") == "views":
                return {"data": [{"name": "views", "values": [{"value": 140}]}]}, None
            return None, "missing"

        with patch("server.graph_optional", side_effect=insights):
            server.attach_post_results(posts, "instagram", "page-token")
        self.assertEqual(posts[0]["reach"], 80)
        self.assertEqual(posts[0]["saves"], 3)
        self.assertEqual(posts[0]["shares"], 2)
        self.assertEqual(posts[0]["views"], 140)

        display = {
            "facebook": {
                "followers": 104,
                "views": 10,
                "interactions": 6,
                "deltas": {"followers": 4, "views": -2, "interactions": 0},
                "audience": {"cities": ["Mumbai <b>"], "ages": ["25-34"]},
                "errors": [],
                "posts": [
                    {"caption": "Quiet", "likes": 0, "comments": 0, "when": "20 Oct 2026, 10:00 IST"},
                    {
                        "caption": "Winner",
                        "likes": 8,
                        "comments": 2,
                        "views": 120,
                        "reach": 90,
                        "saves": 1,
                        "shares": 3,
                        "when": "21 Oct 2026, 18:00 IST",
                        "thread": [{
                            "id": "c1",
                            "author": "Sam",
                            "text": "Nice <i>",
                            "at": "2026-10-21T12:00:00+00:00",
                            "own": False,
                        }],
                    },
                ],
            },
            "instagram": {
                "followers": 30,
                "views": 11,
                "interactions": 7,
                "reach": 15,
                "deltas": {"interactions": 5},
                "errors": [],
                "posts": [
                    {"caption": "Small #skip", "likes": 1, "comments": 0, "when": "20 Oct 2026, 10:00 IST"},
                    {
                        "caption": "Big #Fit #Daily",
                        "likes": 6,
                        "comments": 4,
                        "views": 70,
                        "reach": 40,
                        "saves": 2,
                        "shares": 1,
                        "when": "21 Oct 2026, 18:00 IST",
                    },
                ],
            },
            "errors": [],
        }
        view = {
            "page_name": "Aanya Shetty",
            "ig_username": "aanyashetty97",
            "updated_at": "2026-10-24T00:00:00+00:00",
            "user_token_expires_at": None,
        }
        snapshot = {"payload_json": json.dumps(display), "fetched_at": "2026-10-24T00:00:00+00:00"}
        page = server.render_home(view, snapshot, None)
        self.assertNotIn("<script>", page)
        self.assertIn("+4 vs last week", page)
        self.assertIn("-2 vs last week", page)
        self.assertIn("0 vs last week", page)
        self.assertIn("Audience · Mumbai &lt;b&gt; · 25-34", page)
        tags = page.split("Hashtags on stronger posts", 1)[1].split("</div>", 1)[0]
        self.assertIn("#Fit", tags)
        self.assertIn("#Daily", tags)
        self.assertNotIn("#skip", tags)
        facebook = page.split('<section class="panel facebook">', 1)[1].split("<section", 1)[0]
        instagram = page.split('<section class="panel instagram">', 1)[1].split("<section", 1)[0]
        self.assertLess(facebook.find("Best recent"), facebook.find("Recent posts"))
        self.assertLess(facebook.find("Nice &lt;i&gt;"), facebook.find("Quiet"))
        self.assertEqual(facebook.count("Winner"), 1)
        self.assertIn(">Sam<", facebook)
        self.assertIn("Nice &lt;i&gt;", facebook)
        self.assertIn(">Views</span><strong>120</strong>", facebook)
        self.assertIn(">Reach</span><strong>90</strong>", facebook)
        self.assertIn(">Saves</span><strong>1</strong>", facebook)
        self.assertIn(">Shares</span><strong>3</strong>", facebook)
        self.assertLess(facebook.find("Winner"), facebook.find("Quiet"))
        self.assertIn(">Views</span><strong>70</strong>", instagram)
        self.assertIn(">Reach</span><strong>40</strong>", instagram)
        self.assertIn(">Saves</span><strong>2</strong>", instagram)
        self.assertEqual(instagram.count("Big #Fit #Daily"), 1)
        self.assertNotIn("Audience", instagram)

        grown = json.loads(json.dumps(display))
        grown["instagram"]["deltas"] = {}
        grown["instagram"]["followers"] = 30
        history = [{
            "fetched_at": "2026-10-17T00:00:00+00:00",
            "network": "instagram",
            "followers": 22,
        }]
        compared = server.render_home(
            view,
            {"payload_json": json.dumps(grown), "fetched_at": "2026-10-24T00:00:00+00:00"},
            None,
            None,
            None,
            history,
        )
        self.assertIn("+8 vs last week", compared)

        with isolated_app():
            db = server.connect_db()
            try:
                server.store_analytics(db, display)
                rows = db.execute("SELECT network, followers FROM metric_point ORDER BY network").fetchall()
            finally:
                db.close()
        self.assertEqual([(row["network"], row["followers"]) for row in rows], [("facebook", 104), ("instagram", 30)])

    def test_newest_comment_and_thank_you_lead_every_post(self):
        older = "2026-10-29T10:00:00+00:00"
        middle = "2026-10-30T10:00:00+00:00"
        newer = "2026-10-31T10:00:00+00:00"
        display = {
            "facebook": {"errors": [], "posts": []},
            "instagram": {
                "errors": [],
                "posts": [
                    {"caption": "Quiet middle", "likes": 5},
                    {
                        "caption": "Low score",
                        "likes": 1,
                        "thread": [
                            {"id": "new", "author": "cy", "text": "newest note", "at": newer, "own": False},
                        ],
                    },
                    {
                        "caption": "High score",
                        "likes": 40,
                        "thread": [
                            {"id": "old", "author": "ada", "text": "older note", "at": older, "own": False},
                            {"id": "mid", "author": "bea", "text": "middle note", "at": middle, "own": False},
                        ],
                    },
                ],
            },
            "errors": [],
        }
        view = {
            "page_name": "Aanya Shetty",
            "ig_username": "aanyashetty97",
            "updated_at": newer,
            "user_token_expires_at": None,
        }
        page = server.render_home(
            view, {"payload_json": json.dumps(display), "fetched_at": newer}, None, None, {"new": "fresh thanks"}
        )
        instagram = page.split('<section class="panel instagram">', 1)[1].split("<section", 1)[0]
        self.assertLess(instagram.find("Best recent"), instagram.find("Recent posts"))
        self.assertLess(instagram.find("High score"), instagram.find("Quiet middle"))
        self.assertLess(instagram.find("Quiet middle"), instagram.find("Low score"))
        self.assertLess(instagram.find("middle note"), instagram.find("older note"))
        self.assertLess(instagram.find("older note"), instagram.find("newest note"))
        self.assertLess(instagram.find("newest note"), instagram.find("fresh thanks"))

        lifted = server.render_home(
            view,
            {"payload_json": json.dumps(display), "fetched_at": newer},
            None,
            None,
            {"old": {"message": "late thanks", "at": "2026-10-31T12:00:00+00:00"}},
        )
        instagram = lifted.split('<section class="panel instagram">', 1)[1].split("<section", 1)[0]
        self.assertLess(instagram.find("High score"), instagram.find("Quiet middle"))
        self.assertLess(instagram.find("Quiet middle"), instagram.find("Low score"))
        self.assertLess(instagram.find("middle note"), instagram.find("older note"))
        self.assertLess(instagram.find("older note"), instagram.find("late thanks"))
        self.assertLess(instagram.find("late thanks"), instagram.find("newest note"))

    def test_refresh_saves_counts_for_published_posts_only(self):
        with isolated_app():
            missing = FakeHandler()
            with patch("server.fetch_analytics", side_effect=AssertionError("fetch")):
                server.Handler.handle_refresh(missing)
            self.assertEqual(missing.location, "/insights")
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Live #outfit", None, None, None, ["instagram", "facebook"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-remote")
                server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb-remote")
                quiet = server.insert_post(
                    db, "Wait", None, None, None, ["facebook"], "2099-02-01T00:00:00+00:00"
                )
                db.execute(
                    "UPDATE delivery SET likes = 1 WHERE remote_id = ?",
                    ("ig-remote",),
                )
                db.execute(
                    "UPDATE delivery SET likes = 9, remote_id = ? WHERE post_id = ?",
                    ("leave-me", quiet),
                )
                db.commit()
                liked = server.liked_tags(db)
            finally:
                db.close()
            self.assertEqual(liked, ["outfit"])

            def fake_graph(path, _params):
                if path == "ig-remote":
                    return {"like_count": 12, "comments_count": 1}, None
                if path == "fb-remote":
                    return {
                        "likes": {"summary": {"total_count": 3}},
                        "comments": {"summary": {"total_count": 2}},
                    }, None
                return None, "temporary failure"

            db = server.connect_db()
            try:
                account = row_dict(server.load_connection(db))
                with patch("server.graph_optional", side_effect=fake_graph), patch(
                    "server.network_picture", side_effect=OSError("down")
                ):
                    server.refresh_delivery_counts(db, account)
                ig = db.execute(
                    "SELECT likes, comments FROM delivery WHERE remote_id = ?",
                    ("ig-remote",),
                ).fetchone()
                fb = db.execute(
                    "SELECT likes, comments FROM delivery WHERE remote_id = ?",
                    ("fb-remote",),
                ).fetchone()
                left = db.execute(
                    "SELECT likes FROM delivery WHERE post_id = ?",
                    (quiet,),
                ).fetchone()
                self.assertEqual(server.liked_tags(db), ["outfit"])
            finally:
                db.close()
            self.assertEqual(ig["likes"], 12)
            self.assertEqual(ig["comments"], 1)
            self.assertEqual(fb["likes"], 3)
            self.assertEqual(fb["comments"], 2)
            self.assertEqual(left["likes"], 9)

            fake = FakeHandler()
            def fetch(account_row):
                self.assertEqual(account_row["page_id"], "page1")
                return {"facebook": {"followers": 4, "errors": []}, "instagram": {"errors": []}, "errors": []}

            with patch("server.fetch_analytics", side_effect=fetch), patch("server.refresh_delivery_counts"), patch(
                "server.graph", side_effect=AssertionError("graph")
            ):
                server.Handler.handle_refresh(fake)
            self.assertEqual(fake.location, "/insights")
            db = server.connect_db()
            try:
                stored = json.loads(db.execute("SELECT payload_json FROM metric_snapshot WHERE id = 1").fetchone()["payload_json"])
            finally:
                db.close()
        self.assertEqual(stored["facebook"]["followers"], 4)

    def test_compose_opens_a_day_a_saved_file_and_an_editable_draft(self):
        with isolated_app():
            closed = FakeHandler(path="/compose")
            server.Handler.do_GET(closed)
            self.assertEqual(closed.status, 200)
            self.assertIn('href="/connections"', closed.html)
            self.assertNotIn("/auth/meta/start", closed.html)
            self.assertNotIn("<script>", closed.html)

            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.state_set(db, "slots", "10:00,18:00")
                db.execute(
                    "INSERT INTO hashtag_set (name, body, created_at) VALUES (?, ?, ?)",
                    ("Outfit", "#sun <b>", server.now_iso()),
                )
                db.commit()
                media_name = "0123456789abcdef.jpg"
                (server.MEDIA_DIR / media_name).write_bytes(b"\xff\xd8jpeg")
                future = "2099-06-02T12:30:00+00:00"
                draft_id = server.insert_post(
                    db, "Keep me", media_name, "image", None, ["instagram"], future, status="draft", hook="Hi", tags="sunny"
                )
                queued_id = server.insert_post(
                    db, "Queued line", None, None, None, ["facebook"], future, status="queued"
                )
                past_id = server.insert_post(
                    db, "Old draft", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00", status="draft"
                )
                published_id = server.insert_post(
                    db, "Live", None, None, None, ["facebook"], future, status="queued"
                )
                db.execute("UPDATE post SET status = 'published' WHERE id = ?", (published_id,))
                db.commit()
            finally:
                db.close()

            day = FakeHandler(path="/compose?day=2027-06-02")
            server.Handler.do_GET(day)
            self.assertIn('value="2027-06-02T10:00"', day.html)
            self.assertIn('name="when" value="schedule"', day.html)
            self.assertIn("<script>", day.html)
            self.assertIn('class="pill hash-insert"', day.html)
            self.assertIn("#sun &lt;b&gt;", day.html)
            self.assertIn(f'href="/compose?media={media_name}"', day.html)
            self.assertIn('value="instagram" checked', day.html)

            moment = datetime(2027, 6, 3, 18, 0, tzinfo=server.IST)
            slot = FakeHandler(path="/compose?slot=next")
            with patch("server.next_slot", return_value=moment):
                server.Handler.do_GET(slot)
            self.assertIn('value="2027-06-03T18:00"', slot.html)

            reused = FakeHandler(path=f"/compose?media={media_name}")
            server.Handler.do_GET(reused)
            self.assertIn(f'name="reuse_media" value="{media_name}"', reused.html)
            skipped = FakeHandler(path="/compose?media=../secret.jpg")
            server.Handler.do_GET(skipped)
            self.assertNotIn("reuse_media", skipped.html)

            edit = FakeHandler(path=f"/compose?id={draft_id}")
            server.Handler.do_GET(edit)
            self.assertIn("Keep me", edit.html)
            self.assertIn('value="Hi"', edit.html)
            self.assertIn('value="2099-06-02T18:00"', edit.html)
            self.assertIn(f'name="post_id" value="{draft_id}"', edit.html)

            queued = FakeHandler(path=f"/compose?id={queued_id}")
            server.Handler.do_GET(queued)
            self.assertIn("Queued line", queued.html)
            self.assertIn('value="2099-06-02T18:00"', queued.html)

            past = FakeHandler(path=f"/compose?id={past_id}")
            server.Handler.do_GET(past)
            self.assertIn('name="publish_local" value=""', past.html)

            blocked = FakeHandler(path=f"/compose?id={published_id}")
            server.Handler.do_GET(blocked)
            self.assertEqual(blocked.status, 400)
            self.assertIn("Only a draft or a queued post can be edited.", blocked.html)

    def test_compose_saves_a_draft_and_queues_a_future_post(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            draft = FakeHandler()
            server.Handler.handle_compose_post(
                draft,
                {
                    "caption": ["Draft text"],
                    "networks": ["facebook", "instagram"],
                    "when": ["now"],
                    "intent": ["draft"],
                },
                None,
            )
            self.assertEqual(draft.status, 302)
            video = FakeHandler()
            server.Handler.handle_compose_post(
                video,
                {
                    "caption": ["Hello"],
                    "networks": ["facebook", "instagram"],
                    "when": ["schedule"],
                    "intent": ["schedule"],
                    "publish_local": ["2099-06-02T18:00"],
                },
                {"filename": "clip.mp4", "data": b"\x00\x00\x00\x18ftypmp42" + b"0" * 8, "type": "video/mp4"},
            )
            self.assertEqual(video.status, 302)
            photo = FakeHandler()
            server.Handler.handle_compose_post(
                photo,
                {
                    "caption": ["Pic"],
                    "networks": ["facebook"],
                    "when": ["now"],
                    "intent": ["schedule"],
                },
                {"filename": "pic.jpg", "data": b"\xff\xd8\xff\xe0" + b"0" * 20, "type": "image/jpeg"},
            )
            db = server.connect_db()
            try:
                rows = db.execute(
                    "SELECT id, caption, status, media_kind, publish_at FROM post ORDER BY id"
                ).fetchall()
                deliveries = db.execute("SELECT post_id, network, status FROM delivery ORDER BY id").fetchall()
                saved_files = sorted(
                    (path.suffix, path.stat().st_mode & 0o777, path.read_bytes())
                    for path in server.MEDIA_DIR.iterdir()
                )
            finally:
                db.close()
            self.assertEqual([row["caption"] for row in rows], ["Draft text", "Hello", "Pic"])
            self.assertEqual(rows[0]["status"], "draft")
            self.assertEqual(rows[1]["status"], "queued")
            self.assertEqual(rows[1]["media_kind"], "video")
            self.assertEqual(rows[1]["publish_at"], "2099-06-02T12:30:00+00:00")
            self.assertEqual(rows[2]["status"], "queued")
            self.assertEqual(rows[2]["media_kind"], "image")
            self.assertEqual([(item["post_id"], item["network"]) for item in deliveries if item["post_id"] == rows[1]["id"]], [
                (rows[1]["id"], "facebook"),
                (rows[1]["id"], "instagram"),
            ])
            self.assertEqual(draft.location, f"/schedule?post={rows[0]['id']}")
            self.assertEqual(video.location, f"/schedule?post={rows[1]['id']}")
            self.assertEqual(photo.location, f"/schedule?post={rows[2]['id']}")
            self.assertEqual(
                saved_files,
                [
                    (".jpg", 0o600, b"\xff\xd8\xff\xe0" + b"0" * 20),
                    (".mp4", 0o600, b"\x00\x00\x00\x18ftypmp42" + b"0" * 8),
                ],
            )

    def test_compose_rejects_a_missing_time_a_bad_file_and_a_closed_login(self):
        with isolated_app():
            closed = FakeHandler()
            server.Handler.handle_compose_post(closed, {"caption": ["Hello"], "intent": ["schedule"]}, None)
            self.assertEqual(closed.status, 400)
            self.assertIn("Add a Facebook login on Connections first.", closed.html)

            db = server.connect_db()
            try:
                save_sample_connection(db)
                published_id = server.insert_post(
                    db, "Live", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00"
                )
                db.execute("UPDATE post SET status = 'published' WHERE id = ?", (published_id,))
                db.commit()
            finally:
                db.close()

            missing_time = FakeHandler()
            server.Handler.handle_compose_post(
                missing_time,
                {"caption": ["Hello"], "networks": ["facebook"], "when": ["schedule"], "intent": ["schedule"]},
                None,
            )
            self.assertEqual(missing_time.status, 400)
            self.assertIn("Pick a date and time.", missing_time.html)

            past = FakeHandler()
            server.Handler.handle_compose_post(
                past,
                {
                    "caption": ["Hello"],
                    "networks": ["facebook"],
                    "when": ["schedule"],
                    "intent": ["schedule"],
                    "publish_local": ["2020-01-01T10:00"],
                },
                None,
            )
            self.assertEqual(past.status, 400)
            self.assertIn("already in the past", past.html)

            empty = FakeHandler()
            server.Handler.handle_compose_post(empty, {"caption": [""], "intent": ["draft"], "when": ["now"]}, None)
            self.assertEqual(empty.status, 400)
            self.assertIn("Add a caption", empty.html)

            bad_file = FakeHandler()
            server.Handler.handle_compose_post(
                bad_file,
                {"caption": ["Hello"], "networks": ["facebook"], "when": ["now"], "intent": ["schedule"]},
                {"filename": "notes.txt", "data": b"hi", "type": "text/plain"},
            )
            self.assertEqual(bad_file.status, 400)
            self.assertIn("jpg, png, or webp", bad_file.html)

            text_only = FakeHandler()
            server.Handler.handle_compose_post(
                text_only,
                {"caption": ["Hello"], "networks": ["instagram"], "when": ["now"], "intent": ["schedule"]},
                None,
            )
            self.assertEqual(text_only.status, 400)
            self.assertIn("text-only", text_only.html)

            photo = FakeHandler()
            server.Handler.handle_compose_post(
                photo,
                {"caption": ["Hello"], "networks": ["instagram"], "when": ["now"], "intent": ["schedule"]},
                {"filename": "pic.jpg", "data": b"jpeg", "type": "image/jpeg"},
            )
            self.assertEqual(photo.status, 400)
            self.assertIn("public https", photo.html)

            locked = FakeHandler()
            server.Handler.handle_compose_post(
                locked,
                {
                    "caption": ["Changed"],
                    "networks": ["facebook"],
                    "when": ["now"],
                    "intent": ["schedule"],
                    "post_id": [str(published_id)],
                },
                None,
            )
            self.assertEqual(locked.status, 400)
            self.assertIn("Only a draft or a queued post can be edited.", locked.html)

            huge = FakeHandler(path="/compose", body=b"")
            huge.headers["Content-Length"] = str(server.MAX_UPLOAD + 2_000_001)
            server.Handler.do_POST(huge)
            self.assertEqual(huge.status, 400)
            self.assertIn("larger than 100 MB", huge.html)

            db = server.connect_db()
            try:
                captions = [row["caption"] for row in db.execute("SELECT caption FROM post ORDER BY id")]
                names = [path.name for path in server.MEDIA_DIR.iterdir()]
            finally:
                db.close()
        self.assertEqual(captions, ["Live"])
        self.assertEqual(names, [])

    def test_login_start_and_callback_stay_on_this_computer(self):
        with isolated_app():
            start = FakeHandler()
            with patch("server.graph", side_effect=AssertionError("graph")):
                server.Handler.handle_start(start)
            self.assertEqual(start.status, 302)
            self.assertIn("https://www.facebook.com/", start.location)
            self.assertIn("/dialog/oauth?", start.location)
            self.assertIn("response_type=code", start.location)
            self.assertIn("instagram_content_publish", start.location)
            self.assertIn("business_management", start.location)
            self.assertNotIn("client_secret", start.location)
            cookie = dict(start.extra_headers)["Set-Cookie"]
            state = cookie.split("meta_state=", 1)[1].split(";", 1)[0]
            self.assertIn("state=" + state, start.location)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=Lax", cookie)
            self.assertIn("Max-Age=600", cookie)

            denied = FakeHandler()
            with patch("server.graph", side_effect=AssertionError("graph")):
                server.Handler.handle_callback(denied, {"error": ["access_denied"], "error_description": ["User cancelled <b>"]})
            self.assertEqual(denied.status, 400)
            self.assertIn("User cancelled &lt;b&gt;", denied.html)

            mismatch = FakeHandler(cookie="meta_state=saved")
            with patch("server.graph", side_effect=AssertionError("graph")):
                server.Handler.handle_callback(mismatch, {"state": ["other"], "code": ["abc"]})
            self.assertEqual(mismatch.status, 400)
            self.assertIn("did not match", mismatch.html)

            missing_code = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=AssertionError("graph")):
                server.Handler.handle_callback(missing_code, {"state": ["same"]})
            self.assertEqual(missing_code.status, 400)
            self.assertIn("did not return a login code", missing_code.html)

            failed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=RuntimeError("temporary failure")):
                server.Handler.handle_callback(failed, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(failed.status, 502)
            self.assertIn("temporary failure", failed.html)
            self.assertNotIn("client_secret", failed.html)

            def fake_graph(path, _params):
                if path == "me":
                    return {"id": "fb-owner", "name": "Owner"}
                self.assertEqual(path, "oauth/access_token")
                return {"access_token": "user-token", "expires_in": 5_184_000}

            empty = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[]):
                server.Handler.handle_callback(empty, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(empty.status, 200)
            self.assertIn("No Pages", empty.html)
            self.assertNotIn("user-token", empty.html)

            one = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[sample_page()]):
                server.Handler.handle_callback(one, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(one.location, "/connections")
            db = server.connect_db()
            try:
                saved = db.execute("SELECT page_name, ig_username, user_token FROM connection WHERE id = 1").fetchone()
                pending = db.execute("SELECT id FROM pending_login").fetchone()
            finally:
                db.close()
        self.assertEqual(saved["page_name"], "Aanya Shetty")
        self.assertEqual(saved["ig_username"], "aanyashetty97")
        self.assertEqual(saved["user_token"], "user-token")
        self.assertIsNone(pending)

    def test_page_choice_saves_only_the_selected_page(self):
        pages = [
            sample_page(),
            {"id": "page2", "name": "Other <b>", "access_token": "other-page-token"},
        ]

        def fake_graph(path, _params):
            if path == "me":
                return {"id": "fb-owner", "name": "Owner"}
            self.assertEqual(path, "oauth/access_token")
            return {"access_token": "user-token", "expires_in": 5_184_000}

        with isolated_app():
            listed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=pages):
                server.Handler.handle_callback(listed, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(listed.status, 200)
            self.assertIn("Choose the Page", listed.html)
            self.assertIn("Other &lt;b&gt;", listed.html)
            self.assertIn('value="page1"', listed.html)
            self.assertIn('value="page2"', listed.html)
            self.assertNotIn("user-token", listed.html)
            self.assertNotIn("other-page-token", listed.html)
            self.assertNotIn("page-token", listed.html)

            unknown = FakeHandler()
            server.Handler.handle_choose(unknown, "missing")
            self.assertEqual(unknown.status, 400)
            self.assertIn("was not in the list", unknown.html)

            chosen = FakeHandler()
            server.Handler.handle_choose(chosen, "page2")
            self.assertEqual(chosen.location, "/connections")
            db = server.connect_db()
            try:
                row = db.execute(
                    "SELECT page_id, page_name, page_token, ig_user_id FROM connection WHERE id = 1"
                ).fetchone()
                pending = db.execute("SELECT id FROM pending_login").fetchone()
            finally:
                db.close()
            self.assertEqual(row["page_id"], "page2")
            self.assertEqual(row["page_name"], "Other <b>")
            self.assertEqual(row["page_token"], "other-page-token")
            self.assertIsNone(row["ig_user_id"])
            self.assertIsNone(pending)

            expired = FakeHandler()
            server.Handler.handle_choose(expired, "page2")
            self.assertEqual(expired.status, 400)
            self.assertIn("expired", expired.html)

    def test_media_route_serves_a_saved_file_and_rejects_traversal(self):
        with isolated_app():
            name = "0123456789abcdef.mp4"
            (server.MEDIA_DIR / name).write_bytes(b"video-bytes")
            odd = "aaaaaaaaaaaaaaaa.bin"
            (server.MEDIA_DIR / odd).write_bytes(b"bin")
            good = FakeHandler(path=f"/media/{name}")
            server.Handler.do_GET(good)
            self.assertEqual(good.status, 200)
            self.assertEqual(good.file.name, name)
            self.assertEqual(good.content_type, "video/mp4")
            binary = FakeHandler()
            server.Handler.handle_media(binary, odd)
            self.assertEqual(binary.status, 200)
            self.assertEqual(binary.content_type, "application/octet-stream")
            escaped = FakeHandler(path=f"/media/../{name}")
            server.Handler.do_GET(escaped)
            self.assertEqual(escaped.status, 404)
            missing = FakeHandler()
            server.Handler.handle_media(missing, "ffffffffffffffff.mp4")
            self.assertEqual(missing.status, 404)
            thumb = FakeHandler(path="/thumbs/not-a-thumb.jpg")
            server.Handler.do_GET(thumb)
            self.assertEqual(thumb.status, 404)

    def test_unknown_routes_and_actions_are_rejected(self):
        with isolated_app():
            missing = FakeHandler(path="/nope")
            server.Handler.do_GET(missing)
            self.assertEqual(missing.status, 404)
            self.assertIn("does not exist", missing.html)
            posted = FakeHandler(path="/nope", body=b"")
            server.Handler.do_POST(posted)
            self.assertEqual(posted.status, 404)
            week = FakeHandler(path="/schedule")
            server.Handler.do_GET(week)
            self.assertEqual(week.status, 200)
            self.assertIn(">This week</h2>", week.html)
            self.assertNotIn("<script>", week.html)
            month = FakeHandler(path="/schedule?view=month")
            server.Handler.do_GET(month)
            self.assertIn(">This month</h2>", month.html)
            self.assertEqual(month.html.count('<div class="week">'), 4)

            planner = FakeHandler()
            server.Handler.handle_planner_settings(planner, {"action": ["nope"]})
            self.assertEqual(planner.status, 400)
            self.assertIn("That setting is not recognised.", planner.html)
            tags = FakeHandler()
            server.Handler.handle_hashtags(tags, {"action": ["nope"]})
            self.assertEqual(tags.status, 400)
            self.assertIn("That hashtag action is not recognised.", tags.html)
            lost = FakeHandler()
            server.Handler.handle_action(lost, {"action": ["cancel"]})
            self.assertEqual(lost.status, 400)
            self.assertIn("Missing post.", lost.html)
            unknown = FakeHandler()
            server.Handler.handle_action(unknown, {"action": ["nope"], "post_id": ["4"]})
            self.assertEqual(unknown.status, 400)
            self.assertIn("can no longer be changed", unknown.html)

    def test_maintenance_does_not_call_the_model_or_meta(self):
        with isolated_app():
            with patch("server.run_due") as due, patch("server.fetch_analytics", side_effect=AssertionError("fetch")), patch(
                "server.ollama_chat", side_effect=AssertionError("ollama")
            ), patch("server.graph", side_effect=AssertionError("graph")):
                server.maintenance_cycle()
            due.assert_called_once()

            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.store_analytics(db, {"facebook": {"errors": []}, "instagram": {"errors": []}, "errors": []})
            finally:
                db.close()
            with patch("server.run_due"), patch("server.fetch_analytics", side_effect=AssertionError("fetch")), patch(
                "server.ollama_chat", side_effect=AssertionError("ollama")
            ), patch("server.graph", side_effect=AssertionError("graph")):
                server.maintenance_cycle()

            db = server.connect_db()
            try:
                db.execute("DELETE FROM metric_snapshot")
                db.commit()
            finally:
                db.close()

            def fetch(account):
                self.assertEqual(account["page_id"], "page1")
                return {"facebook": {"followers": 4, "errors": []}, "instagram": {"errors": []}, "errors": []}

            with patch("server.run_due"), patch("server.fetch_analytics", side_effect=fetch), patch(
                "server.ollama_chat", side_effect=AssertionError("ollama")
            ), patch("server.graph", side_effect=AssertionError("graph")):
                server.maintenance_cycle()
                db = server.connect_db()
                try:
                    jobs.run_once(db, server.JOB_HANDLERS, owner="test")
                    stored = json.loads(db.execute("SELECT payload_json FROM metric_snapshot WHERE id = 1").fetchone()["payload_json"])
                finally:
                    db.close()
        self.assertEqual(stored["facebook"]["followers"], 4)


    def test_the_month_reel_chart_tags_and_week_lines(self):
        self.assertEqual(server.watch_label(3200), "3.2s")
        self.assertEqual(server.watch_label(90000), "1m 30s")
        self.assertEqual(server.skip_label(0.25), "25%")
        self.assertEqual(server.skip_label(40), "40%")
        self.assertEqual(server.skip_label(0), "0%")
        stats = server.render_post_stats({
            "views": 10,
            "likes": 1,
            "comments": 0,
            "avg_watch_ms": 3200,
            "watch_ms": 90000,
            "skip_rate": 0.25,
            "follows": 4,
        })
        self.assertIn(">Avg watch</span><strong>3.2s</strong>", stats)
        self.assertIn(">Watch time</span><strong>1m 30s</strong>", stats)
        self.assertIn(">Skip</span><strong>25%</strong>", stats)
        self.assertIn(">Follows</span><strong>4</strong>", stats)

        best, rest = server.display_split({
            "posts": [
                {"id": "new", "caption": "New", "likes": 1, "comments": 0},
                {"id": "quiet", "caption": "Quiet", "likes": 0, "comments": 0},
            ],
            "month": [
                {"id": "new", "caption": "New", "likes": 1},
                {"id": "old", "caption": "Older winner", "likes": 9, "comments": 3, "views": 200},
                {"id": "quiet", "caption": "Quiet", "likes": 0},
            ],
        })
        self.assertEqual(best["caption"], "Older winner")
        self.assertEqual([item["caption"] for item in rest], ["New", "Quiet"])

        calls = []

        def paged(path, params):
            calls.append(params.get("after"))
            if params.get("after"):
                return {"data": [{
                    "id": "old",
                    "caption": "Old",
                    "timestamp": "2020-01-01T00:00:00+00:00",
                    "like_count": 1,
                    "comments_count": 0,
                }]}, None
            return {
                "data": [{
                    "id": "new",
                    "caption": "New reel",
                    "media_type": "VIDEO",
                    "media_product_type": "REELS",
                    "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                    "like_count": 2,
                    "comments_count": 1,
                    "permalink": "https://example.com/reel",
                }],
                "paging": {"cursors": {"after": "next"}},
            }, None

        with patch("server.graph_optional", side_effect=paged), patch("server.cache_picture", return_value=None):
            posts, error = server.recent_instagram_posts("ig1", "page-token")
        self.assertIsNone(error)
        self.assertEqual([item["id"] for item in posts], ["new"])
        self.assertEqual(posts[0]["media_kind"], "reel")
        self.assertEqual(calls, [None, "next"])

        reel = {"id": "reel1", "media_kind": "reel", "likes": 1, "comments": 0}

        def reel_insights(path, params):
            metric = params.get("metric")
            if metric == "views":
                return {"data": [{"name": "views", "values": [{"value": 80}]}]}, None
            if metric == "ig_reels_avg_watch_time,ig_reels_video_view_total_time,follows":
                return {"data": [
                    {"name": "ig_reels_avg_watch_time", "values": [{"value": 4200}]},
                    {"name": "ig_reels_video_view_total_time", "values": [{"value": 50000}]},
                    {"name": "follows", "values": [{"value": 3}]},
                ]}, None
            if metric == "reels_skip_rate":
                return {"data": [{"name": "reels_skip_rate", "total_value": {"value": 0.2}}]}, None
            return None, "missing"

        with patch("server.graph_optional", side_effect=reel_insights):
            server.attach_post_results([reel], "instagram", "page-token")
        self.assertEqual(reel["views"], 80)
        self.assertEqual(reel["avg_watch_ms"], 4200)
        self.assertEqual(reel["watch_ms"], 50000)
        self.assertEqual(reel["follows"], 3)
        self.assertEqual(reel["skip_rate"], 0.2)

        hours = {
            "data": [{
                "values": [{"value": {"18": 30, "9": 5, "21": 12, "3": 0}}],
            }]
        }
        with patch("server.graph_optional", return_value=(hours, None)):
            self.assertEqual(server.read_online_hours("ig/insights", "page-token"), ["18:00", "21:00", "09:00"])

        db = memory_db()
        save_sample_connection(db)
        first = dict(server.load_connection(db))
        other_id = server.save_connection(
            db,
            {"id": "page2", "name": "Other Page", "access_token": "other-token"},
            "user-token",
            None,
        )
        posted = datetime.now(timezone.utc).replace(hour=12, minute=30, second=0, microsecond=0)
        while posted.weekday() != 2 or posted > datetime.now(timezone.utc):
            posted -= timedelta(days=1)
        posted_at = posted.isoformat()
        post_id = server.insert_post(
            db, "Hello", None, "video", None, ["instagram"], posted_at,
            tags="fit daily", account_id=first["id"],
        )
        server.mark_delivery(db, post_id, "instagram", "published", remote_id="reel1")
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (post_id,))
        db.commit()
        reel_row = {
            "id": "reel1",
            "caption": "Hello",
            "at": posted_at,
            "likes": 6,
            "comments": 4,
            "saves": 2,
            "shares": 1,
            "views": 80,
            "media_kind": "reel",
            "avg_watch_ms": 4200,
            "skip_rate": 0.2,
            "follows": 3,
        }
        server.store_analytics(db, {
            "facebook": {"followers": 10, "views": 4, "posts": []},
            "instagram": {"followers": 20, "views": 8, "month": [reel_row], "posts": []},
        }, first["id"])
        kept = server.store_analytics
        server.store_analytics(db, {
            "instagram": {"month": [{"id": "reel1", "caption": "Hello", "at": posted_at, "views": 90}]},
        }, first["id"])
        row = db.execute("SELECT views, avg_watch_ms, follows, skip_rate FROM post_stat WHERE remote_id = 'reel1'").fetchone()
        self.assertEqual(row["views"], 90)
        self.assertEqual(row["avg_watch_ms"], 4200)
        self.assertEqual(row["follows"], 3)
        self.assertAlmostEqual(row["skip_rate"], 0.2)
        self.assertEqual(server.own_hashtag_ranks(db, first["id"])[:2], [("fit", 13), ("daily", 13)])
        labels, weekdays = server.stored_reel_hours(db, first["id"])
        self.assertTrue(labels)
        self.assertIn(2, weekdays)
        db.execute("DELETE FROM metric_point")
        early = "2026-10-14T00:00:00+00:00"
        late = "2026-10-21T00:00:00+00:00"
        db.execute(
            "INSERT INTO metric_point (fetched_at, network, followers, views, account_id) VALUES (?, 'instagram', ?, ?, ?)",
            (early, 10, 5, first["id"]),
        )
        db.execute(
            "INSERT INTO metric_point (fetched_at, network, followers, views, account_id) VALUES (?, 'instagram', ?, ?, ?)",
            (late, 18, 9, first["id"]),
        )
        db.execute(
            "INSERT INTO metric_point (fetched_at, network, followers, views, account_id) VALUES (?, 'facebook', ?, ?, ?)",
            (early, 3, 1, other_id),
        )
        db.execute(
            "INSERT INTO metric_point (fetched_at, network, followers, views, account_id) VALUES (?, 'facebook', ?, ?, ?)",
            (late, 4, 1, other_id),
        )
        db.commit()
        lines = {item["label"]: item["text"] for item in server.account_week_lines(db)}
        self.assertEqual(lines["Aanya Shetty · @aanyashetty97"], "+8 followers · +4 views")
        self.assertEqual(lines["Other Page"], "+1 followers · +0 views")
        page = server.render_home(
            first,
            {"payload_json": json.dumps({"instagram": {"posts": [], "online_hours": ["18:00"]}, "facebook": {"posts": []}}), "fetched_at": late},
            None,
            history=[
                {"fetched_at": early, "network": "instagram", "followers": 10, "views": 5},
                {"fetched_at": late, "network": "instagram", "followers": 18, "views": 9},
            ],
            weeks=server.account_week_lines(db),
            reel_hours=server.stored_reel_hours(db, first["id"]),
            own_tags=server.own_hashtag_ranks(db, first["id"]),
        )
        self.assertIn("last 90 days", page)
        self.assertIn("Followers 10 to 18", page)
        self.assertIn("Views 5 to 9", page)
        self.assertIn("This week", page)
        self.assertIn("Other Page", page)
        self.assertIn("+1 followers", page)
        self.assertIn("Your hashtags", page)
        self.assertIn("#fit · 13", page)
        self.assertNotIn("Online 18:00", page)
        self.assertNotIn("views on reels saved over the last 30 days", page)
        self.assertNotIn("Hashtags on stronger posts", page)
        db.close()
        self.assertIs(kept, server.store_analytics)


class CommentThanksTests(unittest.TestCase):
    def test_thankful_replies_go_out_on_their_own(self):
        when = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
        self.assertIn("instagram_manage_comments", server.SCOPES)
        self.assertIn("instagram_manage_engagement", server.SCOPES)
        self.assertIn("pages_manage_engagement", server.SCOPES)
        self.assertIn("pages_read_user_content", server.SCOPES)

        def fake_graph(path, params):
            self.assertEqual(params.get("access_token"), "page-token")
            if path == "ig-post/comments":
                return {
                    "data": [
                        {"id": "own", "text": "my post", "username": "aanyashetty97", "timestamp": when},
                        {"id": "old", "text": "old", "username": "friend", "timestamp": "2020-01-01T00:00:00+00:00"},
                        {"id": "c1", "text": "So pretty", "username": "friend", "timestamp": when},
                    ]
                }, None
            if path == "fb-post/comments":
                return {
                    "data": [
                        {"id": "page-note", "message": "ours", "from": {"id": "page1"}, "created_time": when},
                        {"id": "c3", "message": "Loved it", "from": {"id": "person", "name": "Sam"}, "created_time": when},
                    ]
                }, None
            return None, "unexpected"

        with patch("server.graph_optional", side_effect=fake_graph):
            instagram, instagram_error = server.fetch_post_comments("instagram", "ig-post", "page-token", "page1", "aanyashetty97")
            facebook, facebook_error = server.fetch_post_comments("facebook", "fb-post", "page-token", "page1", "aanyashetty97")
        self.assertIsNone(instagram_error)
        self.assertIsNone(facebook_error)
        self.assertEqual([item["id"] for item in instagram], ["c1"])
        self.assertEqual([item["id"] for item in facebook], ["c3"])
        self.assertEqual(instagram[0]["author"], "friend")
        self.assertEqual(facebook[0]["author"], "Sam")
        self.assertEqual(server.thankful_reply(""), server.THANK_FALLBACK)
        with patch("server.ollama_chat", return_value={"reply": "love you babe"}):
            blocked = server.thankful_reply("hi", "friend", "instagram")
        self.assertEqual(blocked, "@friend, okay you win, this comment made my whole day 😂")
        self.assertNotIn("babe", blocked.split(", ", 1)[1].lower())
        with patch("server.ollama_chat", side_effect=RuntimeError("down")):
            missed = server.thankful_reply("hi", "Sam <b>", "facebook")
        self.assertIsNone(missed)
        with patch("server.ollama_chat", return_value={"reply": "Okay this one got me 😂"}) as model:
            warm = server.thankful_reply("Nice", "priya.posts", "instagram")
        self.assertEqual(warm, "@priya.posts, okay this one got me 😂")
        self.assertIn("casual", model.call_args.args[0])
        self.assertIn("Do not flirt", model.call_args.args[0])
        self.assertIn("Name: @priya.posts", model.call_args.args[0])
        with patch("server.ollama_chat", return_value={"reply": "Thank you so much for the kind words."}):
            stiff = server.thankful_reply("Nice", "priya.posts", "instagram")
        self.assertEqual(stiff, "@priya.posts, okay you win, this comment made my whole day 😂")
        with patch("server.ollama_chat", return_value={"reply": "Wait this comment is undefeated"}):
            plain = server.thankful_reply("Nice", "", "")
        self.assertEqual(plain, "Wait this comment is undefeated 😄")
        with patch("server.ollama_chat", return_value={"reply": ""}):
            unnamed = server.thankful_reply("hi", "not a handle", "instagram")
        self.assertEqual(unnamed, server.THANK_FALLBACK)

        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram", "facebook"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb-post")
                quiet = server.thank_new_comments()
            finally:
                db.close()
            self.assertEqual(quiet, 0)

            db = server.connect_db()
            try:
                server.state_set(db, "comment_thanks", "1")
                db.execute(
                    "INSERT INTO comment_reply (comment_id, network, remote_id, message, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("c1", "instagram", "ig-post", "Thank you!", server.now_iso()),
                )
                db.commit()
            finally:
                db.close()

            sent = []

            def fake_fetch(network, remote_id, token, page_id, ig_username):
                if network != "instagram":
                    return [], None
                return [
                    {"id": "c1", "text": "So pretty", "network": "instagram", "remote_id": remote_id, "author": "friend"},
                    {"id": "c2", "text": "Again", "network": "instagram", "remote_id": remote_id, "author": "friend"},
                ] + [
                    {"id": f"extra-{index}", "text": "Thanks", "network": "instagram", "remote_id": remote_id}
                    for index in range(5)
                ], None

            def fake_send(network, comment_id, token, message):
                self.assertEqual(token, "page-token")
                self.assertNotIn("babe", message.lower())
                sent.append((network, comment_id, message))
                return {"id": "reply"}

            def fake_model(prompt, _images):
                self.assertIn("casual", prompt)
                if "So pretty" in prompt:
                    return {"reply": "Thanks, glad you liked it"}
                if "Loved it" in prompt:
                    return {"reply": "love you babe"}
                return {"reply": ""}

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.ollama_chat", side_effect=fake_model):
                count = server.thank_new_comments()
            self.assertEqual(count, 5)
            self.assertEqual(len(sent), 5)
            self.assertNotIn("c1", [item[1] for item in sent])
            self.assertEqual(
                sent[0],
                ("instagram", "c2", "@friend, okay you win, this comment made my whole day 😂"),
            )
            self.assertTrue(all(item[2] == server.THANK_FALLBACK for item in sent[1:]))
            self.assertNotIn("babe", " ".join(item[2] for item in sent).lower())

            db = server.connect_db()
            try:
                stored = db.execute("SELECT comment_id, message FROM comment_reply ORDER BY id").fetchall()
                server.state_set(db, "comment_thanks", "0")
            finally:
                db.close()
            self.assertEqual(len(stored), 6)
            self.assertEqual(stored[0]["comment_id"], "c1")

            home = FakeHandler()
            server.Handler.handle_home(home)
            self.assertNotIn(">Thank comments</h2>", home.html)
            self.assertNotIn("No thanks sent yet", home.html)
            self.assertIn("Send thank-you replies", home.html)
            self.assertIn("Like comments", home.html)
            self.assertIn('action="/analytics/likes"', home.html)
            self.assertNotIn('value="1" checked', home.html)
            self.assertNotIn("<script>", home.html)

            saved = FakeHandler()
            with patch("server.start_comment_thanks", return_value=True) as started:
                server.Handler.handle_thanks(saved, {"enabled": ["0", "1"]})
            self.assertEqual(saved.location, "/insights")
            started.assert_called_once()
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "comment_thanks"), "1")
            finally:
                db.close()
            stopped = FakeHandler()
            with patch("server.start_comment_thanks", side_effect=AssertionError("start")):
                server.Handler.handle_thanks(stopped, {"enabled": ["0"]})
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "comment_thanks"), "0")
            finally:
                db.close()

            with patch("server.start_comment_thanks") as started, patch(
                "server.ollama_chat", side_effect=AssertionError("ollama")
            ), patch("server.graph", side_effect=AssertionError("graph")):
                db = server.connect_db()
                try:
                    server.store_analytics(db, {"facebook": {"errors": []}, "instagram": {"errors": []}, "errors": []})
                    server.state_set(db, "comment_thanks", "1")
                finally:
                    db.close()
                server.maintenance_cycle()
            started.assert_called_once()

    def test_thanks_cover_older_posts_not_only_the_newest(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.state_set(db, "comment_thanks", "1")
                for index in range(25):
                    when = f"2099-01-{(25 - index):02d}T00:00:00+00:00"
                    if index == 0:
                        remote = "new-post"
                    elif index == 24:
                        remote = "old-post"
                    else:
                        remote = f"mid-{index}"
                    post_id = server.insert_post(db, "Hello", None, None, None, ["instagram"], when)
                    server.mark_delivery(db, post_id, "instagram", "published", remote_id=remote)
            finally:
                db.close()

            seen = []
            sent = []

            def fake_fetch(network, remote_id, token, page_id, ig_username):
                seen.append(remote_id)
                if remote_id in {"new-post", "old-post"}:
                    return [
                        {
                            "id": remote_id + "-c",
                            "text": "Nice",
                            "network": "instagram",
                            "remote_id": remote_id,
                            "author": "friend",
                        }
                    ], None
                return [], None

            def fake_send(network, comment_id, token, message):
                sent.append(comment_id)
                return {"id": "reply"}

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.ollama_chat", return_value={"reply": "Okay this one got me 😂"}):
                first = server.thank_new_comments()
            self.assertEqual(first, 1)
            self.assertIn("new-post", seen)
            self.assertNotIn("old-post", seen)
            self.assertEqual(sent, ["new-post-c"])

            seen.clear()
            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.ollama_chat", return_value={"reply": "Okay this one got me 😂"}):
                second = server.thank_new_comments()
            self.assertEqual(second, 1)
            self.assertIn("old-post", seen)
            self.assertEqual(sent[-1], "old-post-c")

    def test_likes_cover_old_comments_and_a_missing_permission_stops(self):
        old = "2020-01-01T00:00:00+00:00"

        def fake_graph(path, params):
            self.assertEqual(params.get("access_token"), "page-token")
            if path == "ig-post/comments":
                return {
                    "data": [
                        {"id": "old-ig", "text": "then", "username": "friend", "timestamp": old},
                        {"id": "mine", "text": "us", "username": "aanyashetty97", "timestamp": old},
                    ]
                }, None
            if path == "fb-post/comments":
                return {
                    "data": [
                        {"id": "old-fb", "message": "then", "from": {"id": "person", "name": "Sam"}, "created_time": old},
                        {"id": "page-note", "message": "ours", "from": {"id": "page1"}, "created_time": old},
                    ]
                }, None
            return None, "unexpected"

        with patch("server.graph_optional", side_effect=fake_graph):
            instagram, instagram_error = server.fetch_post_comments(
                "instagram", "ig-post", "page-token", "page1", "aanyashetty97", recent_only=False
            )
            facebook, facebook_error = server.fetch_post_comments(
                "facebook", "fb-post", "page-token", "page1", "aanyashetty97", recent_only=False
            )
            recent, recent_error = server.fetch_post_comments(
                "instagram", "ig-post", "page-token", "page1", "aanyashetty97"
            )
        self.assertIsNone(instagram_error)
        self.assertIsNone(facebook_error)
        self.assertIsNone(recent_error)
        self.assertEqual([item["id"] for item in instagram], ["old-ig"])
        self.assertEqual([item["id"] for item in facebook], ["old-fb"])
        self.assertEqual(recent, [])

        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram", "facebook"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb-post")
            finally:
                db.close()
            self.assertEqual(server.like_new_comments(), 0)

            calls = []

            def fake_fetch(network, remote_id, token, page_id, ig_username, recent_only=True):
                self.assertFalse(recent_only)
                if network == "instagram":
                    return [{"id": "old-ig", "text": "then", "network": "instagram", "remote_id": remote_id, "author": "friend"}], None
                return [{"id": "old-fb", "text": "then", "network": "facebook", "remote_id": remote_id, "author": "Sam"}], None

            def fake_post(path, token, fields):
                calls.append((path, token, fields.get("comment_id")))
                return {"success": True}

            db = server.connect_db()
            try:
                server.state_set(db, "comment_likes", "1")
            finally:
                db.close()
            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.graph_post", side_effect=fake_post
            ), patch("server.ollama_chat", side_effect=AssertionError("ollama")):
                self.assertEqual(server.like_new_comments(), 2)
            self.assertIn(("ig1/likes", "user-token", "old-ig"), calls)
            self.assertIn(("old-fb/likes", "page-token", None), calls)

            calls.clear()
            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.graph_post", side_effect=fake_post
            ):
                self.assertEqual(server.like_new_comments(), 0)
            self.assertEqual(calls, [])

            db = server.connect_db()
            try:
                db.execute("DELETE FROM comment_like")
                db.commit()
            finally:
                db.close()

            def refuse(path, token, fields):
                raise RuntimeError("(#200) Permissions error")

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.graph_post", side_effect=refuse
            ), patch("server.ollama_chat", return_value={"kind": "compliment", "reply": "nice"}):
                self.assertEqual(server.like_new_comments(), 0)
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_like_notice")
            finally:
                db.close()
            self.assertNotIn("Reconnect", notice)
            self.assertIn("not allowed to like", notice)

            saved = FakeHandler()
            with patch("server.start_comment_thanks", return_value=True) as started:
                server.Handler.handle_likes(saved, {"enabled": ["0", "1"]})
            self.assertEqual(saved.location, "/insights")
            started.assert_called_once()

    def test_a_down_reply_model_waits_instead_of_repeating_one_line(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.state_set(db, "comment_thanks", "1")
            finally:
                db.close()

            def fake_fetch(network, remote_id, token, page_id, ig_username):
                return [
                    {"id": "c9", "text": "Nice reel", "network": "instagram", "remote_id": remote_id, "author": "friend"}
                ], None

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=AssertionError("no reply")
            ), patch("server.ollama_chat", side_effect=RuntimeError("down")):
                self.assertEqual(server.thank_new_comments(), 0)
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_notice")
                stored = db.execute("SELECT COUNT(*) FROM comment_reply").fetchone()[0]
            finally:
                db.close()
            self.assertEqual(notice, server.REPLY_WAITING)
            self.assertEqual(stored, 0)

            sent = []

            def fake_send(network, comment_id, token, message):
                sent.append(message)
                return {"id": "reply"}

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.ollama_chat", return_value={"reply": "Okay this one got me 😂"}):
                self.assertEqual(server.thank_new_comments(), 1)
            self.assertEqual(sent, ["@friend, okay this one got me 😂"])
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_notice")
            finally:
                db.close()
            self.assertEqual(notice, "Thanked 1 comment.")

    def test_a_missing_reply_permission_does_not_ask_for_reconnect(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.state_set(db, "comment_thanks", "1")
            finally:
                db.close()

            def fake_fetch(network, remote_id, token, page_id, ig_username):
                return [{"id": "c9", "text": "Nice", "network": "instagram", "remote_id": remote_id}], None

            def fake_send(network, comment_id, token, message):
                raise RuntimeError("(#100) Missing Permission")

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.ollama_chat", return_value={"reply": "Thank you!"}):
                self.assertEqual(server.thank_new_comments(), 0)
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_notice")
            finally:
                db.close()
        self.assertNotIn("Reconnect", notice)
        self.assertIn("not allowed to reply", notice)

    def test_a_missing_post_does_not_count_as_a_reply_refusal(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="gone-post")
                server.state_set(db, "comment_thanks", "1")
                server.state_set(db, "comment_notice", server.REPLY_REFUSED)
            finally:
                db.close()

            def fake_fetch(network, remote_id, token, page_id, ig_username):
                return [], "Unsupported get request. Object with ID '99' does not exist, cannot be loaded due to missing permissions"

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=AssertionError("no reply")
            ):
                self.assertEqual(server.thank_new_comments(), 0)
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_notice")
            finally:
                db.close()
        self.assertEqual(notice, "")
        self.assertFalse(server.permission_refused(
            "Unsupported get request. Object with ID '99' does not exist, cannot be loaded due to missing permissions"
        ))

    def test_an_instagram_like_refusal_still_likes_facebook(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram", "facebook"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb-post")
                server.state_set(db, "comment_likes", "1")
            finally:
                db.close()

            def fake_fetch(network, remote_id, token, page_id, ig_username, recent_only=True):
                if network == "instagram":
                    return [{"id": "old-ig", "text": "then", "network": "instagram", "remote_id": remote_id, "author": "friend"}], None
                return [{"id": "old-fb", "text": "then", "network": "facebook", "remote_id": remote_id, "author": "Sam"}], None

            calls = []

            def fake_post(path, token, fields):
                calls.append(path)
                if path == "ig1/likes":
                    raise RuntimeError("(#200) Permissions error")
                return {"success": True}

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.graph_post", side_effect=fake_post
            ), patch("server.ollama_chat", return_value={"kind": "compliment", "reply": "nice"}):
                self.assertEqual(server.like_new_comments(), 1)
            self.assertIn("ig1/likes", calls)
            self.assertIn("old-fb/likes", calls)
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_like_notice")
            finally:
                db.close()
        self.assertIn("Liked 1 comment.", notice)
        self.assertIn("Instagram likes are not allowed", notice)
        self.assertNotIn("Reconnect", notice)
        self.assertTrue(server.permission_refused("Authorization Error"))
        self.assertFalse(server.permission_refused("timed out"))

    def test_an_instagram_like_server_error_is_not_a_refusal(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram"], "2099-01-01T00:00:00+00:00"
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.state_set(db, "comment_likes", "1")
                server.state_set(db, "comment_like_notice", server.LIKE_REFUSED_IG)
            finally:
                db.close()

            def fake_fetch(network, remote_id, token, page_id, ig_username, recent_only=True):
                return [{"id": "c1", "text": "Nice", "network": "instagram", "remote_id": remote_id, "author": "friend"}], None

            def fake_post(path, token, fields):
                raise RuntimeError("(#2) Internal Server Error")

            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.graph_post", side_effect=fake_post
            ), patch("server.ollama_chat", return_value={"kind": "compliment", "reply": "nice"}):
                self.assertEqual(server.like_new_comments(), 0)
            db = server.connect_db()
            try:
                notice = server.state_get(db, "comment_like_notice")
            finally:
                db.close()
        self.assertEqual(notice, server.LIKE_FAILED_IG)
        self.assertNotIn("Reconnect", notice)
        self.assertFalse(server.permission_refused("(#2) Internal Server Error"))

    def test_analytics_shows_who_commented(self):
        older = "2026-10-20T12:00:00+00:00"
        newer = "2026-10-24T15:00:00+00:00"

        def fake_graph(path, params):
            self.assertEqual(params.get("access_token"), "page-token")
            if path == "ig-post/comments":
                return {
                    "data": [
                        {"id": "mine", "text": "my note", "username": "AanyaShetty97", "timestamp": newer},
                        {"id": "blank", "text": "  ", "username": "skip", "timestamp": newer},
                        {"id": "c1", "text": "So <script>pretty", "username": "friend", "timestamp": older},
                    ]
                }, None
            if path == "fb-post/comments":
                return {
                    "data": [
                        {
                            "id": "c3",
                            "message": "Loved <b>it",
                            "from": {"id": "person", "name": "Sam"},
                            "created_time": newer,
                        }
                    ]
                }, None
            if path == "broken/comments":
                return None, "permission denied"
            return None, "unexpected"

        with patch("server.graph_optional", side_effect=fake_graph):
            instagram, instagram_error = server.visible_comments("instagram", "ig-post", "page-token", "page1", "aanyashetty97")
            facebook, facebook_error = server.visible_comments("facebook", "fb-post", "page-token", "page1", "aanyashetty97")
            broken, broken_error = server.visible_comments("facebook", "broken", "page-token", "page1", "aanyashetty97")
        self.assertIsNone(instagram_error)
        self.assertIsNone(facebook_error)
        self.assertEqual(broken, [])
        self.assertEqual(broken_error, "permission denied")
        self.assertEqual([item["id"] for item in instagram], ["mine", "c1"])
        self.assertTrue(instagram[0]["own"])
        self.assertFalse(instagram[1]["own"])
        self.assertEqual(instagram[1]["author"], "friend")
        self.assertEqual(facebook[0]["author"], "Sam")
        self.assertNotIn("person", facebook[0].values())

        db = memory_db()
        save_sample_connection(db)
        row = row_dict(server.load_connection(db))
        db.close()

        def optional(path, params):
            self.assertEqual(params.get("access_token"), "page-token")
            if path == "fb1/comments":
                return {
                    "data": [
                        {
                            "id": "c3",
                            "message": "Loved <b>it",
                            "from": {"id": "person", "name": "Sam"},
                            "created_time": newer,
                        }
                    ]
                }, None
            if path == "ig1/comments":
                return None, "permission denied"
            if path == row["page_id"]:
                return {"followers_count": 4, "name": "Aanya Shetty"}, None
            if path == row["ig_user_id"]:
                return {"username": "aanyashetty97", "followers_count": 20}, None
            return None, "unexpected path"

        with patch("server.graph_optional", side_effect=optional), patch(
            "server.summed_metric", return_value=(None, None)
        ), patch(
            "server.recent_facebook_posts",
            return_value=([{"id": "fb1", "caption": "Hello", "link": "https://example.com/fb"}], None),
        ), patch(
            "server.recent_instagram_posts",
            return_value=([{"caption": "no id"}, {"id": "ig1", "caption": "Reel"}], None),
        ):
            loaded = server.fetch_analytics(row)
        self.assertEqual(loaded["facebook"]["posts"][0]["thread"][0]["text"], "Loved <b>it")
        self.assertNotIn("comment_note", loaded["facebook"])
        self.assertEqual(loaded["instagram"]["posts"][0]["thread"], [])
        self.assertEqual(loaded["instagram"]["posts"][1]["thread"], [])
        self.assertEqual(loaded["instagram"]["comment_note"], "Comments could not be read for Instagram.")
        self.assertNotIn("Reconnect", loaded["instagram"]["comment_note"])

        display = {
            "facebook": {
                "followers": 4,
                "errors": [],
                "posts": [
                    {
                        "id": "fb1",
                        "caption": "Hello",
                        "when": "24 Oct 2026, 18:00 IST",
                        "link": "https://example.com/fb?q=<x>",
                        "thread": [
                            {"id": "c3", "author": "Sam", "text": "Loved <b>it", "at": newer, "own": False}
                        ],
                    }
                ],
            },
            "instagram": {
                "followers": 20,
                "errors": [],
                "comment_note": "Comments could not be read for Instagram.",
                "posts": [
                    {
                        "id": "ig1",
                        "caption": "Reel <i>",
                        "when": "20 Oct 2026, 18:00 IST",
                        "link": "javascript:alert(1)",
                        "thread": [
                            {"id": "c1", "author": "friend", "text": "So <script>pretty", "at": older, "own": False},
                            {"id": "mine", "author": "aanyashetty97", "text": "my note", "at": newer, "own": True},
                        ],
                    }
                ],
            },
            "errors": [],
        }
        snapshot = {"payload_json": json.dumps(display), "fetched_at": newer}
        view = {
            "page_name": "Aanya Shetty",
            "ig_username": "aanyashetty97",
            "updated_at": newer,
            "user_token_expires_at": None,
        }
        page = server.render_home(view, snapshot, None, None, {"c1": "Thank you <3>"})
        self.assertIn("So &lt;script&gt;pretty", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn(">Comments</h2>", page)
        self.assertNotIn('href="/?comments=', page)
        facebook = page.split('<section class="panel facebook">', 1)[1].split("<section", 1)[0]
        instagram = page.split('<section class="panel instagram">', 1)[1].split("<section", 1)[0]
        self.assertIn(">Sam<", facebook)
        self.assertIn("https://example.com/fb?q=&lt;x&gt;", facebook)
        self.assertNotIn(">friend<", facebook)
        self.assertIn('class="thread"', facebook)
        self.assertEqual(facebook.count("Hello"), 1)
        self.assertIn(">friend<", instagram)
        self.assertIn(">You<", instagram)
        self.assertIn(">Thanked<", instagram)
        self.assertIn("Thank you &lt;3&gt;", instagram)
        self.assertEqual(instagram.count("Reel &lt;i&gt;"), 1)
        self.assertIn('class="thread"', instagram)
        self.assertNotIn("javascript:", instagram.split('class="thread"', 1)[1])
        self.assertIn("Comments could not be read for Instagram.", instagram)
        self.assertNotIn("Comments could not be read", facebook)
        self.assertLess(page.find('<section class="panel instagram">'), page.find('<section class="panel facebook">'))
        self.assertLess(page.find(">friend<"), page.find(">Sam<"))
        pending = {
            "facebook": {"errors": [], "posts": [{"caption": "Hello", "likes": 1}]},
            "instagram": {"errors": [], "posts": []},
            "errors": [],
        }
        waiting = server.render_home(
            view, {"payload_json": json.dumps(pending), "fetched_at": newer}, None
        )
        self.assertIn("Refresh to show who wrote", waiting)
        self.assertNotIn('class="thread"', waiting)

        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.store_analytics(db, display)
                db.execute(
                    "INSERT INTO comment_reply (comment_id, network, remote_id, message, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("c1", "instagram", "ig1", "Thank you <3>", newer),
                )
                db.commit()
            finally:
                db.close()
            listed = FakeHandler(path="/?comments=instagram")
            server.Handler.do_GET(listed)
        self.assertEqual(listed.status, 200)
        self.assertIn(">friend<", listed.html)
        self.assertIn(">Sam<", listed.html)
        self.assertNotIn(">Comments</h2>", listed.html)
        self.assertNotIn("<script>", listed.html)


class ReplySuggestionTests(unittest.TestCase):
    """ENG-003 suggests replies for waiting comments and never sends them."""

    def test_suggestion_is_scoped_sensitive_and_never_sent(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                other_id = server.save_connection(
                    db, {"id": "page2", "name": "Other", "access_token": "token2"},
                    "user2", None,
                )
                server.store_hold(
                    db, account_id,
                    {"id": "c1", "network": "instagram", "remote_id": "r1",
                     "text": "Will this cure my illness?", "author": "Riya"},
                    "question",
                )
                server.save_brand_profile(db, 1, account_id, {"brand_name": "Jeevan Mantra", "tone": "calm"})
                server.write_setting(db, "reply_tone", "warm and careful", account_id)
                server.save_brand_source(
                    db, 1, account_id, "Health policy", "faq",
                    "We do not promise a cure or medical outcomes.",
                )
                hold = db.execute(
                    "SELECT comment_id, kind, body, author FROM comment_hold WHERE comment_id = 'c1'"
                ).fetchone()
                seen = []

                def asker(prompt, images):
                    seen.append(prompt)
                    return {
                        "sentiment": "negative",
                        "sensitive": False,
                        "reason": "Health claim",
                        "reply": "Please talk to a qualified doctor about this.",
                    }

                suggestion, error = server.suggest_comment_reply(db, account_id, dict(hold), asker)
                self.assertIsNone(error)
                self.assertTrue(suggestion["sensitive"])
                self.assertIn("warm and careful", seen[0])
                self.assertIn("Jeevan Mantra", seen[0])
                self.assertIn("Approved brand sources:", seen[0])
                self.assertIn("cure or medical outcomes", seen[0])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM comment_reply").fetchone()[0], 0)
                stored = server.list_comment_suggestions(db, 1, account_id)
                self.assertIn("c1", stored)
                self.assertEqual(server.list_comment_suggestions(db, 1, other_id), {})
                self.assertEqual(db.execute("SELECT COUNT(*) FROM comment_suggestion").fetchone()[0], 1)
            finally:
                db.close()

    def test_sensitive_complaint_escalates_even_when_the_model_disagrees(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.store_hold(
                    db, account_id,
                    {"id": "c2", "network": "facebook", "remote_id": "r2",
                     "text": "I was charged twice and want a refund.", "author": "Sam"},
                    "complaint",
                )
                hold = db.execute(
                    "SELECT comment_id, kind, body, author FROM comment_hold WHERE comment_id = 'c2'"
                ).fetchone()
                suggestion, error = server.suggest_comment_reply(
                    db, account_id, dict(hold),
                    lambda prompt, images: {
                        "sentiment": "negative", "sensitive": False,
                        "reason": "Billing", "reply": "Please contact support.",
                    },
                )
                self.assertIsNone(error)
                self.assertTrue(suggestion["sensitive"])
                self.assertIn("Sensitive case", server.render_holds(
                    [dict(hold)], {"c2": suggestion}
                ))
                self.assertIn("Not sent.", server.render_holds(
                    [dict(hold)], {"c2": suggestion}
                ))
                self.assertIn("Suggested reply", server.render_holds(
                    [dict(hold)], {"c2": suggestion}
                ))
                self.assertIn('action="/analytics/reply-save"', server.render_holds(
                    [dict(hold)], {"c2": suggestion}
                ))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM comment_reply").fetchone()[0], 0)
            finally:
                db.close()

    def test_suggestion_handlers_generate_and_edit_reviewed_reply(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.store_hold(
                    db, account_id,
                    {"id": "c4", "network": "instagram", "remote_id": "r4",
                     "text": "When will this ship?", "author": "Asha"},
                    "question",
                )
            finally:
                db.close()
            body = urlencode([("comment_id", "c4")]).encode()
            handler = FakeHandler(path="/analytics/reply-suggest", body=body)
            with patch("server.ollama_chat", return_value={
                "sentiment": "neutral", "sensitive": False,
                "reason": "Shipping question", "reply": "It ships in two days.",
            }):
                server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            db = server.connect_db()
            try:
                saved = server.list_comment_suggestions(db, 1, account_id)["c4"]
                self.assertEqual(saved["body"], "It ships in two days.")
            finally:
                db.close()
            body = urlencode([
                ("comment_id", "c4"),
                ("body", "It ships in two working days."),
                ("sentiment", "neutral"),
                ("sensitive", "0"),
                ("reason", "Shipping question"),
            ]).encode()
            handler = FakeHandler(path="/analytics/reply-save", body=body)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            db = server.connect_db()
            try:
                saved = server.list_comment_suggestions(db, 1, account_id)["c4"]
                self.assertEqual(saved["body"], "It ships in two working days.")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM comment_reply").fetchone()[0], 0)
            finally:
                db.close()

    def test_suggestion_edit_is_scoped(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                other_id = server.save_connection(
                    db, {"id": "page2", "name": "Other", "access_token": "token2"},
                    "user2", None,
                )
                server.save_comment_suggestion(db, 1, account_id, "c3", "First reply.", "neutral", False, "")
                server.save_comment_suggestion(db, 2, other_id, "c3", "Other workspace reply.", "neutral", False, "")
                self.assertEqual(server.list_comment_suggestions(db, 1, account_id)["c3"]["body"], "First reply.")
                server.save_comment_suggestion(db, 1, account_id, "c3", "Edited reply.", "positive", False, "clear")
                self.assertEqual(server.list_comment_suggestions(db, 1, account_id)["c3"]["body"], "Edited reply.")
                self.assertEqual(server.list_comment_suggestions(db, 2, other_id)["c3"]["body"], "Other workspace reply.")
            finally:
                db.close()


class AccountTests(unittest.TestCase):
    def test_two_accounts_keep_separate_pages_settings_and_queues(self):
        raw = sqlite3.connect(":memory:")
        raw.row_factory = sqlite3.Row
        raw.execute(
            """
            CREATE TABLE connection (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                page_id TEXT NOT NULL,
                page_name TEXT NOT NULL
            )
            """
        )
        raw.execute("INSERT INTO connection (id, page_id, page_name) VALUES (1, 'p', 'One')")
        server.ensure_column(raw, "connection", "active", "INTEGER NOT NULL DEFAULT 1")
        server.relax_single_row(raw, "connection")
        raw.execute("INSERT INTO connection (page_id, page_name) VALUES ('q', 'Two')")
        self.assertEqual(raw.execute("SELECT COUNT(*) AS n FROM connection").fetchone()["n"], 2)
        self.assertEqual(raw.execute("SELECT active FROM connection WHERE id = 1").fetchone()["active"], 1)
        raw.close()

        north = {
            "id": "page-north",
            "name": "North",
            "access_token": "token-north",
            "instagram_business_account": {"id": "ig-north", "username": "north"},
        }
        south = {
            "id": "page-south",
            "name": "South",
            "access_token": "token-south",
            "instagram_business_account": {"id": "ig-south", "username": "south"},
        }

        def fake_graph(path, _params):
            if path == "me":
                return {"id": "fb-owner", "name": "Owner"}
            self.assertEqual(path, "oauth/access_token")
            return {"access_token": "user-token", "expires_in": 5_000_000}

        with isolated_app():
            listed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[north, south]):
                server.Handler.handle_callback(listed, {"state": ["same"], "code": ["abc"]})
            self.assertIn("Choose the Page", listed.html)
            self.assertIn('type="checkbox"', listed.html)
            self.assertIn('value="page-north"', listed.html)
            self.assertIn('value="page-south"', listed.html)
            self.assertNotIn("token-north", listed.html)
            self.assertNotIn("user-token", listed.html)

            chosen = FakeHandler()
            server.Handler.handle_choose(chosen, ["page-north", "page-south"])
            self.assertEqual(chosen.location, "/connections")
            db = server.connect_db()
            try:
                rows = db.execute("SELECT id, page_id, active FROM connection ORDER BY id").fetchall()
                self.assertEqual([(row["id"], row["page_id"], row["active"]) for row in rows], [(1, "page-north", 1), (2, "page-south", 1)])
                self.assertEqual(server.state_get(db, "legacy_account"), "1")
                self.assertEqual(server.selected_account_id(db), 1)
            finally:
                db.close()

            with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as north_dir, tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as south_dir:
                saved = Recorder()
                server.Handler.handle_planner_settings(saved, {"action": ["inbox"], "reel_inbox": [north_dir], "next": ["/studio"]})
                self.assertEqual(saved.location, "/studio")
                same = Recorder()
                server.Handler.handle_planner_settings(
                    same,
                    {"action": ["music"], "music_dir": [north_dir], "music_volume": ["80"], "video_volume": ["40"], "next": ["/studio"]},
                )
                self.assertEqual(same.location, "/studio")
                db = server.connect_db()
                try:
                    server.state_set(db, "account_id", "2")
                finally:
                    db.close()
                rejected = Recorder()
                server.Handler.handle_planner_settings(rejected, {"action": ["inbox"], "reel_inbox": [north_dir]})
                self.assertEqual(rejected.status, 400)
                self.assertIn("already uses", rejected.html)
                other = Recorder()
                server.Handler.handle_planner_settings(other, {"action": ["inbox"], "reel_inbox": [south_dir], "next": ["/studio"]})
                self.assertEqual(other.location, "/studio")
                cleared = Recorder()
                server.Handler.handle_planner_settings(
                    cleared,
                    {"action": ["music"], "music_dir": [""], "music_volume": ["80"], "video_volume": ["40"], "next": ["/studio"]},
                )
                self.assertEqual(cleared.location, "/studio")

            db = server.connect_db()
            try:
                server.write_setting(db, "slots", "09:00", 2)
                server.write_setting(db, "slots", "11:00", 1)
                server.write_setting(db, "caption_prompt", "south caption", 2)
                self.assertEqual(server.read_setting(db, "slots", 1), "11:00")
                self.assertEqual(server.read_setting(db, "slots", 2), "09:00")
                self.assertEqual(server.read_setting(db, "caption_prompt", 2), "south caption")
                self.assertNotEqual(server.read_setting(db, "caption_prompt", 1), "south caption")
                server.state_set(db, "account_id", "1")
                north_post = server.insert_post(db, "Only north", None, None, None, ["facebook"], (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat(), account_id=1)
                south_post = server.insert_post(db, "Only south", None, None, None, ["facebook"], (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat(), account_id=2)
                server.store_analytics(db, {"facebook": {"followers": 4242, "errors": []}, "instagram": {"errors": []}, "errors": []}, 1)
                server.store_analytics(db, {"facebook": {"followers": 5151, "errors": []}, "instagram": {"errors": []}, "errors": []}, 2)
                server.write_setting(
                    db,
                    "prepare_status",
                    json.dumps({"stage": "prepare", "file": "north-only.mp4", "done": 0, "total": 1, "created": [], "skipped": []}),
                    1,
                )
                for account_id, remote in ((1, "remote-north"), (2, "remote-south")):
                    post_id = server.insert_post(
                        db, "Published", None, None, None, ["facebook"], "2099-03-01T00:00:00+00:00", account_id=account_id,
                    )
                    db.execute("UPDATE post SET status = 'published' WHERE id = ?", (post_id,))
                    db.execute(
                        "UPDATE delivery SET status = 'published', remote_id = ? WHERE post_id = ?",
                        (remote, post_id),
                    )
                server.write_setting(db, "comment_thanks", "0", 1)
                server.write_setting(db, "comment_thanks", "1", 2)
                db.commit()
            finally:
                db.close()

            home = FakeHandler()
            server.Handler.handle_home(home)
            self.assertIn("4,242", home.html)
            self.assertNotIn("5,151", home.html)
            server.bind_account_bar(
                [{"id": 1, "page_name": "North", "ig_username": "north"}, {"id": 2, "page_name": "South", "ig_username": "south"}],
                1,
            )
            try:
                menu = server.page_shell("Create post", "<p>Hi</p>")
                self.assertIn('action="/account"', menu)
                self.assertIn('onchange="this.form.submit()"', menu)
                self.assertNotIn(">Use</button>", menu)
                self.assertIn('name="next" value="/schedule"', menu)
                self.assertIn("North", menu)
                self.assertIn("@north", menu)
                self.assertNotIn("<script>", menu)
                analytics = server.page_shell("Analytics", "<p>Hi</p>")
                self.assertIn('name="next" value="/"', analytics)
            finally:
                server.clear_account_bar()

            south_home = FakeHandler()
            db = server.connect_db()
            try:
                server.state_set(db, "account_id", "2")
            finally:
                db.close()
            server.Handler.handle_home(south_home)
            self.assertIn("5,151", south_home.html)
            self.assertNotIn("4,242", south_home.html)
            quiet = FakeHandler()
            server.Handler.handle_studio(quiet, {})
            self.assertNotIn("north-only.mp4", quiet.html)
            quiet_plan = FakeHandler()
            server.Handler.handle_schedule(quiet_plan, {"view": ["month"]})
            self.assertNotIn("Only north", quiet_plan.html)
            self.assertIn("Only south", quiet_plan.html)
            db = server.connect_db()
            try:
                server.state_set(db, "account_id", "1")
            finally:
                db.close()
            shown_plan = FakeHandler()
            server.Handler.handle_schedule(shown_plan, {"view": ["month"]})
            self.assertIn("Only north", shown_plan.html)
            self.assertNotIn("Only south", shown_plan.html)
            shown = FakeHandler()
            server.Handler.handle_studio(shown, {})
            self.assertIn("north-only.mp4", shown.html)

            seen = []
            with patch("server.fetch_post_comments", side_effect=lambda *args, **_kwargs: seen.append(args[3]) or ([], None)):
                self.assertEqual(server.thank_new_comments(), 0)
            self.assertEqual(seen, ["page-south"])

            db = server.connect_db()
            try:
                server.state_set(db, "account_id", "2")
                due = server.insert_post(
                    db, "North due", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00", account_id=1,
                )
            finally:
                db.close()
            tokens = []

            def fake_post(path, token, _fields):
                tokens.append((path, token))
                return {"id": "made-it"}

            with patch("server.graph_post", side_effect=fake_post):
                held = server.connect_db()
                try:
                    server.publish_claimed(held, due)
                finally:
                    held.close()
            self.assertEqual(tokens, [("page-north/feed", "token-north")])
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (due,)).fetchone()["status"], "published")
                db.execute("UPDATE connection SET active = 0 WHERE id = 1")
                db.commit()
                hidden = server.insert_post(
                    db, "Hidden due", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00", account_id=1,
                )
            finally:
                db.close()
            with patch("server.graph_post", side_effect=AssertionError("publish")):
                db = server.connect_db()
                try:
                    server.run_due(db)
                    status = db.execute("SELECT status FROM post WHERE id = ?", (hidden,)).fetchone()["status"]
                finally:
                    db.close()
            self.assertEqual(status, "queued")
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT id, active FROM connection WHERE page_id = 'page-north'").fetchone()["id"], 1)
                self.assertEqual(server.selected_account_id(db), 2)
                server.bind_account_bar(server.list_accounts(db), server.selected_account_id(db))
                single = server.page_shell("Analytics", "<p>Hi</p>")
                self.assertIn("South", single)
                self.assertIn('action="/account"', single)
                self.assertNotIn("North", single)
            finally:
                server.clear_account_bar()
                db.close()


class LocalModelTests(unittest.TestCase):
    def test_quiet_edges_stay_in_the_middle(self):
        both = "silence_start: 0\nsilence_end: 1.2\nsilence_start: 4\nsilence_end: 5\nsilence_start: 8.5\nsilence_end: 10\n"
        self.assertEqual(server.parse_silence_edges(both, 10), (1.2, 1.5))
        middle = "silence_start: 3\nsilence_end: 4\n"
        self.assertEqual(server.parse_silence_edges(middle, 10), (0.0, 0.0))
        short = "silence_start: 0\nsilence_end: 0.2\n"
        self.assertEqual(server.parse_silence_edges(short, 10), (0.0, 0.0))
        too_short = "silence_start: 0\nsilence_end: 5\nsilence_start: 5.2\nsilence_end: 10\n"
        self.assertEqual(server.parse_silence_edges(too_short, 10), (0.0, 0.0))
        self.assertEqual(server.parse_silence_edges(both, "nope"), (0.0, 0.0))

    def test_a_duplicate_reel_is_skipped(self):
        db = memory_db()
        base = int("aaaaaaaaaaaaaaaa", 16)
        close = f"{base ^ 1:016x}"
        far = f"{base ^ ((1 << 64) - 1):016x}"
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp, temp_media():
            reels = Path(tmp) / "reels"
            reels.mkdir()
            clip = reels / "clip.mp4"
            clip.write_bytes(b"copied-video")
            server.state_set(db, "reel_inbox", str(reels))
            kept = server.insert_post(
                db, "Old", None, None, None, ["instagram"], server.now_iso(), status="draft", account_id=1,
            )
            db.execute("UPDATE post SET frame_hash = ? WHERE id = ?", ("aaaaaaaaaaaaaaaa", kept))
            db.commit()
            with patch("server.reel_frame_hash", return_value="aaaaaaaaaaaaaaaa"):
                same_id, same_error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(same_id)
            self.assertEqual(same_error, "Duplicate reel.")
            with patch("server.reel_frame_hash", return_value=close):
                near_id, near_error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(near_id)
            self.assertEqual(near_error, "Duplicate reel.")
            self.assertEqual(clip.read_bytes(), b"copied-video")
            db.execute("UPDATE post SET status = 'cancelled' WHERE id = ?", (kept,))
            db.commit()
            with patch("server.reel_frame_hash", return_value="aaaaaaaaaaaaaaaa"):
                again_id, again_error = server.make_reel_draft(db, "clip.mp4")
            self.assertIsNone(again_error)
            self.assertIsNotNone(again_id)
            (reels / "again.mp4").write_bytes(b"again")
            with patch("server.reel_frame_hash", return_value=""):
                blank_id, blank_error = server.make_reel_draft(db, "again.mp4")
            self.assertIsNone(blank_error)
            self.assertIsNotNone(blank_id)
            db.execute("UPDATE post SET frame_hash = ? WHERE id = ?", (far, again_id))
            db.commit()
            (reels / "other.mp4").write_bytes(b"other")
            with patch("server.reel_frame_hash", return_value=far):
                far_id, far_error = server.make_reel_draft(db, "other.mp4")
            self.assertIsNone(far_id)
            self.assertEqual(far_error, "Duplicate reel.")

    def test_one_clear_face_skips_the_cover_model(self):
        frames = [(1000, b"a"), (2500, b"b"), (4000, b"c")]

        def kinds(data):
            return {b"a": "odd", b"b": "clear", b"c": "odd"}[data]

        with patch("server.jpeg_face_kind", side_effect=kinds):
            picked = server.pick_cover_index(frames, lambda prompt, images: (_ for _ in ()).throw(AssertionError("cover")))
        self.assertEqual(picked, 1)

        def two(data):
            return "clear" if data in {b"a", b"c"} else "odd"

        seen = []

        def asker(prompt, images):
            seen.append(list(images))
            self.assertIn("clearest", prompt)
            return {"frame": 1}

        with patch("server.jpeg_face_kind", side_effect=two):
            tied = server.pick_cover_index(frames, asker)
        self.assertEqual(tied, 2)
        self.assertEqual(seen, [[b"a", b"c"]])

        def none(_data):
            return "odd"

        with patch("server.jpeg_face_kind", side_effect=none):
            whole = server.pick_cover_index(frames, asker)
        self.assertEqual(whole, 1)
        self.assertEqual(seen[1], [b"a", b"b", b"c"])

    def test_a_mismatched_caption_is_noted_and_kept(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]

        def run(name, asker):
            post_id = server.insert_post(
                db, "", name, "video", None, ["instagram"], future, status="draft",
            )
            (server.MEDIA_DIR / name).write_bytes(b"video")
            with patch("server.inspect_reel", return_value=pass_report()), patch(
                "server.trim_edge_silence", return_value=""
            ), patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                note = server.prepare_draft(db, post_id, asker=asker)
            row = db.execute("SELECT hook, caption, prepare_note FROM post WHERE id = ?", (post_id,)).fetchone()
            return note, row

        def mismatch(prompt, _images):
            if "checking an Instagram caption" in prompt:
                return {"matches": False}
            return {"hook": "Watch this", "caption": "A beach at night", "tags": ["sunny"]}

        def missing(prompt, _images):
            return {"hook": "Stay", "caption": "Here", "tags": []}

        def broken(prompt, _images):
            if "checking an Instagram caption" in prompt:
                raise RuntimeError("down")
            return {"hook": "Hi", "caption": "Kept", "tags": []}

        with isolated_app():
            note, row = run("aaaaaaaaaaaaaaaa.mp4", mismatch)
            self.assertIn("The caption may not match this reel.", note)
            self.assertEqual(row["hook"], "Watch this")
            self.assertEqual(row["caption"], "A beach at night")
            self.assertIn("The caption may not match this reel.", row["prepare_note"])
            note, row = run("bbbbbbbbbbbbbbbb.mp4", missing)
            self.assertFalse(note)
            self.assertEqual(row["hook"], "Stay")
            self.assertNotIn("may not match", row["prepare_note"])
            note, row = run("cccccccccccccccc.mp4", broken)
            self.assertEqual(row["hook"], "Hi")
            self.assertEqual(row["caption"], "Kept")
            self.assertNotIn("may not match", note or "")

    def test_spoken_words_join_the_caption_prompt(self):
        self.assertNotIn("Words spoken", server.caption_prompt("warm", ["loved"]))
        self.assertIn("Words spoken in the reel: namaste yaar", server.caption_prompt("", [], "namaste yaar"))
        with patch("server.subprocess.run", side_effect=AssertionError("whisper")):
            self.assertEqual(server.transcribe_speech(b"RIFF" + b"\x00" * 20), "")
        with tempfile.NamedTemporaryFile() as handle:
            handle.write(b"partial-model")
            handle.flush()
            partial = Path(handle.name)
            with patch("server.WHISPER_BIN", partial), patch("server.WHISPER_MODEL", partial), patch(
                "server.subprocess.run", side_effect=AssertionError("whisper")
            ):
                self.assertEqual(server.transcribe_speech(b"RIFF" + b"\x00" * 9000), "")
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]
        seen = []

        def asker(prompt, images):
            seen.append((prompt, list(images)))
            if "checking an Instagram caption" in prompt:
                return {"matches": True}
            return {"hook": "Hi", "caption": "There", "tags": []}

        wav = b"RIFF" + b"\x00" * 40 + b"WAVEbody"
        with isolated_app():
            post_id = server.insert_post(
                db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future, status="draft",
            )
            (server.MEDIA_DIR / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.inspect_reel", return_value=pass_report()), patch(
                "server.trim_edge_silence", return_value=""
            ), patch("server.grab_frames", return_value=frames), patch(
                "server.speech_excerpt", return_value=wav
            ), patch("server.transcribe_speech", return_value="namaste yaar"):
                server.prepare_draft(db, post_id, asker=asker)
        self.assertIn("Words spoken in the reel: namaste yaar", seen[0][0])
        self.assertTrue(seen[0][1][1].startswith(b"RIFF"))

    def test_questions_wait_and_complaints_are_not_liked(self):
        with patch("server.ollama_chat", return_value={"kind": "question", "reply": "hidden"}) as model:
            plan = server.reply_plan("which song", "friend", "instagram", recent=["old line here"])
            quiet = server.thankful_reply("which song", "friend", "instagram")
        self.assertEqual(plan, {"kind": "question", "message": ""})
        self.assertEqual(quiet, "")
        prompt = model.call_args_list[0].args[0]
        self.assertIn("casual", prompt)
        self.assertIn("Do not flirt", prompt)
        self.assertIn("Reply in the language of the comment", prompt)
        self.assertIn("Do not repeat these replies:", prompt)
        self.assertIn("old line here", prompt)
        self.assertTrue(model.call_args.args[0])
        with patch("server.ollama_chat", return_value={"reply": "Okay this one got me 😂"}):
            warm = server.reply_plan("So pretty", "friend", "instagram")
        self.assertEqual(warm["kind"], "compliment")
        self.assertIn("okay this one got me", warm["message"])
        with patch("server.ollama_chat", side_effect=RuntimeError("down")):
            down = server.reply_plan("hello", "friend", "instagram")
            missed_line = server.thankful_reply("hello", "Sam", "facebook")
        self.assertEqual(down["kind"], "down")
        self.assertIsNone(down["message"])
        self.assertIsNone(missed_line)

        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = server.insert_post(
                    db, "Hello", None, None, None, ["instagram"], "2099-01-01T00:00:00+00:00",
                )
                server.mark_delivery(db, post_id, "instagram", "published", remote_id="ig-post")
                server.state_set(db, "comment_thanks", "1")
                server.state_set(db, "comment_likes", "1")
            finally:
                db.close()

            batch = []
            sent = []
            liked = []

            def fake_fetch(network, remote_id, token, page_id, ig_username, recent_only=True):
                return list(batch), None

            def fake_send(network, comment_id, token, message):
                sent.append((comment_id, message))
                return {"id": "reply"}

            def fake_like(network, comment_id, account):
                liked.append(comment_id)

            def fake_model(prompt, _images):
                self.assertTrue(getattr(server._REPLY_FIRST, "on", False))
                if "which song" in prompt:
                    return {"kind": "question", "reply": "should not send"}
                if "this is awful" in prompt or "audio is broken" in prompt:
                    return {"kind": "complaint", "reply": "sorry"}
                if "giveaway please" in prompt or "🔥" in prompt:
                    return {"kind": "skip", "reply": ""}
                if "please crash" in prompt:
                    raise RuntimeError("down")
                return {"kind": "compliment", "reply": "Okay this one got me 😂"}

            def comment(comment_id, text):
                return {
                    "id": comment_id,
                    "text": text,
                    "network": "instagram",
                    "remote_id": "ig-post",
                    "author": "friend",
                }

            batch[:] = [
                comment("q1", "which song is this"),
                comment("bad1", "this is awful"),
                comment("skip1", "giveaway please"),
                comment("nice1", "So pretty"),
            ]
            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.like_comment", side_effect=fake_like), patch(
                "server.ollama_chat", side_effect=fake_model
            ):
                thanked = server.thank_new_comments()
                liked_count = server.like_new_comments()
            self.assertEqual(thanked, 1)
            self.assertEqual(sent, [("nice1", "@friend, okay this one got me 😂")])
            self.assertEqual(liked_count, 3)
            self.assertEqual(liked, ["q1", "skip1", "nice1"])
            db = server.connect_db()
            try:
                holds = {
                    row["comment_id"]: row["kind"]
                    for row in db.execute("SELECT comment_id, kind FROM comment_hold")
                }
            finally:
                db.close()
            self.assertEqual(holds, {"q1": "question", "bad1": "complaint", "skip1": "skip"})
            home = FakeHandler()
            server.Handler.handle_home(home)
            self.assertIn("Waiting on you", home.html)
            self.assertIn("which song is this", home.html)
            self.assertIn("this is awful", home.html)
            self.assertNotIn("giveaway please", home.html)
            self.assertIn("A complaint is not liked.", home.html)
            self.assertNotIn("<script>", home.html)

            batch[:] = [comment("down1", "please crash")]
            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.send_comment_reply", side_effect=fake_send
            ), patch("server.ollama_chat", side_effect=fake_model):
                missed = server.thank_new_comments()
            self.assertEqual(missed, 0)
            self.assertEqual([item[0] for item in sent], ["nice1"])
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "comment_notice"), server.REPLY_WAITING)
                server.state_set(db, "comment_thanks", "0")
            finally:
                db.close()

            batch[:] = [
                comment("bad2", "the audio is broken"),
                comment("skip2", "🔥"),
                comment("nice2", "nice work"),
                comment("down2", "please crash"),
            ]
            liked.clear()
            with patch("server.fetch_post_comments", side_effect=fake_fetch), patch(
                "server.like_comment", side_effect=fake_like
            ), patch("server.ollama_chat", side_effect=fake_model):
                only_likes = server.like_new_comments()
            self.assertEqual(only_likes, 3)
            self.assertEqual(liked, ["skip2", "nice2", "down2"])

    def test_caption_prompt_sets_what_prepare_writes_and_stays_on_one_page(self):
        empty = server.caption_prompt("", ["loved"], "namaste yaar")
        self.assertIn("Write a short Instagram Reel.", empty)
        self.assertIn("#loved", empty)
        self.assertIn("Words spoken in the reel: namaste yaar", empty)
        self.assertIn('{"hook": "", "caption": "", "tags": ["tag"], "ask": ""}', empty)
        self.assertIn("ask is one short question", empty)
        custom = server.caption_prompt("  A flirty one-liner.\nNo hashtags in the caption.  ", ["loved"])
        self.assertIn("A flirty one-liner. No hashtags in the caption.", custom)
        self.assertIn("#loved", custom)
        self.assertNotIn("Write a short Instagram Reel.", custom)
        self.assertNotIn("Write in this voice", custom)
        shown = server.render_brand(None, {field: "" for field in server.BRAND_FIELDS}, [], "", "<script>")
        self.assertIn("Caption prompt", shown)
        self.assertIn('name="caption_prompt"', shown)
        self.assertIn("Save prompt", shown)
        self.assertIn("Clear prompt", shown)
        self.assertIn("&lt;script&gt;", shown)
        self.assertNotIn(">Voice note<", shown)
        self.assertNotIn("Write voice note", shown)
        self.assertNotIn("<script>", shown)

        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.write_setting(db, "caption_prompt", "Page two stays playful.", 2)
            finally:
                db.close()
            db = server.connect_db()
            try:
                self.assertEqual(server.stored_caption_prompt(db, 1), "")
            finally:
                db.close()
            legacy = server.render_brand(
                None, {field: "" for field in server.BRAND_FIELDS}, [], "", "",
            )
            self.assertNotIn("old voice note", legacy)
            self.assertNotIn(">Voice note<", legacy)
            self.assertIn("Caption prompt", legacy)
            self.assertNotIn("Page two stays playful.", legacy)
            self.assertNotIn("<script>", legacy)

            saved = Recorder()
            server.Handler.handle_planner_settings(saved, {
                "action": ["caption_prompt"],
                "caption_prompt": ["  Sound like a friend. <b>  " + ("x" * 900)],
                "next": ["/studio"],
            })
            self.assertEqual(saved.location, "/studio")
            db = server.connect_db()
            try:
                stored = server.read_setting(db, "caption_prompt", 1)
                self.assertTrue(stored.startswith("Sound like a friend. <b>"))
                self.assertEqual(len(stored), 800)
                self.assertEqual(server.read_setting(db, "caption_prompt", 2), "Page two stays playful.")
            finally:
                db.close()
            page = server.render_brand(
                None, {field: "" for field in server.BRAND_FIELDS}, [], "", stored,
            )
            self.assertIn("Sound like a friend. &lt;b&gt;", page)
            self.assertNotIn("old voice note", page)
            self.assertNotIn("Page two stays playful.", page)
            self.assertNotIn("<script>", page)

            cleared = Recorder()
            server.Handler.handle_planner_settings(cleared, {"action": ["caption_prompt"], "clear": ["1"]})
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "caption_prompt", 1), "")
                self.assertEqual(server.read_setting(db, "caption_prompt", 2), "Page two stays playful.")
                server.write_setting(db, "caption_prompt", "A flirty one-liner about the outfit.", 1)
                future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
                post_id = server.insert_post(
                    db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future, status="draft",
                )
            finally:
                db.close()
            seen = []

            def asker(prompt, images):
                seen.append(prompt)
                if "checking an Instagram caption" in prompt:
                    return {"matches": True}
                return {"hook": "Hi", "caption": "There", "tags": []}

            frames = [(1000, b"\xff\xd8" + b"a" * 40)]
            (server.MEDIA_DIR / "dddddddddddddddd.mp4").write_bytes(b"video")
            db = server.connect_db()
            try:
                with patch("server.inspect_reel", return_value=pass_report()), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.grab_frames", return_value=frames), patch(
                    "server.speech_excerpt", return_value=None
                ):
                    server.prepare_draft(db, post_id, asker=asker)
            finally:
                db.close()
            caption_calls = [prompt for prompt in seen if '"tags"' in prompt]
            self.assertTrue(caption_calls)
            self.assertIn("A flirty one-liner about the outfit.", caption_calls[0])
            self.assertNotIn("Write a short Instagram Reel.", caption_calls[0])

    def test_a_weekly_note_is_stored_and_shown(self):
        payload = {
            "instagram": {
                "posts": [{
                    "caption": "A sunny reel #loved",
                    "likes": 4,
                    "comments": 1,
                    "when": "02 Jan 2026, 18:00 IST",
                }]
            }
        }
        facts = server.weekly_facts(payload)
        self.assertIn("Better hours:", facts)
        self.assertIn("#loved", facts)
        self.assertIn("A sunny reel", facts)
        self.assertEqual(server.weekly_facts({"instagram": {"posts": []}}), "")
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.store_analytics(db, payload)
            finally:
                db.close()
            with patch("server.run_due"), patch("server.analytics_stale", return_value=False), patch(
                "server.start_weekly"
            ) as started, patch("server.ollama_chat", side_effect=AssertionError("ollama")):
                server.maintenance_cycle()
            started.assert_not_called()
            with patch("server.ollama_chat", side_effect=RuntimeError("down")):
                with self.assertRaises(RuntimeError):
                    server.write_weekly_note(1, facts)
            db = server.connect_db()
            try:
                self.assertFalse(server.read_setting(db, "weekly_note_on", 1))
            finally:
                db.close()
            with patch("server.ollama_chat", return_value={"note": ""}):
                self.assertFalse(server.write_weekly_note(1, facts))
            with patch("server.ollama_chat", return_value={"note": "Short lines are doing the work."}):
                self.assertTrue(server.write_weekly_note(1, facts))
            today = datetime.now(server.IST).date().isoformat()
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "weekly_note", 1), "Short lines are doing the work.")
                self.assertEqual(server.read_setting(db, "weekly_note_on", 1), today)
                self.assertEqual(server.weekly_needed(db), [])
            finally:
                db.close()
            with patch("server.run_due"), patch("server.analytics_stale", return_value=False), patch(
                "server.start_weekly"
            ) as again, patch("server.ollama_chat", side_effect=AssertionError("ollama")):
                server.maintenance_cycle()
            again.assert_not_called()
            home = FakeHandler()
            server.Handler.handle_home(home)
            self.assertIn("Reply tone", home.html)
            self.assertIn('name="reply_tone"', home.html)
            self.assertNotIn("A note on recent posts", home.html)
            self.assertNotIn("Short lines are doing the work.", home.html)
            self.assertNotIn("<script>", home.html)

    def test_reply_tone_is_saved_for_one_account_and_used_in_the_prompt(self):
        with patch("server.ollama_chat", return_value={"kind": "compliment", "reply": "Nice one 😂"}) as model:
            plan = server.reply_plan("So pretty", "friend", "instagram", tone="Warm, short, and plain.")
        self.assertEqual(plan["kind"], "compliment")
        prompt = model.call_args.args[0]
        self.assertIn("Follow this tone: Warm, short, and plain.", prompt)
        self.assertIn("Do not flirt", prompt)
        self.assertIn("Reply in the language of the comment", prompt)
        self.assertNotIn("Be casual, funny", prompt)
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                server.write_setting(db, "reply_tone", "Page two stays dry.", 2)
            finally:
                db.close()
            saved = FakeHandler()
            server.Handler.handle_tone(saved, {"reply_tone": ["  Sound like a friend. <b>  " + ("x" * 900)]})
            self.assertEqual(saved.location, "/insights")
            db = server.connect_db()
            try:
                stored = server.read_setting(db, "reply_tone", 1)
                self.assertTrue(stored.startswith("Sound like a friend. <b>"))
                self.assertEqual(len(stored), 800)
                self.assertEqual(server.read_setting(db, "reply_tone", 2), "Page two stays dry.")
            finally:
                db.close()
            home = FakeHandler()
            server.Handler.handle_home(home)
            self.assertIn("Sound like a friend. &lt;b&gt;", home.html)
            self.assertNotIn("Page two stays dry.", home.html)
            self.assertNotIn("<script>", home.html)
            cleared = FakeHandler()
            server.Handler.handle_tone(cleared, {"reply_tone": ["   "]})
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "reply_tone", 1), "")
                self.assertEqual(server.read_setting(db, "reply_tone", 2), "Page two stays dry.")
            finally:
                db.close()

    def test_instagram_hashtags_go_out_as_the_first_comment(self):
        post = {
            "hook": "Watch",
            "caption": "Hello",
            "tags": "sunny,loved",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
        }
        self.assertEqual(server.instagram_caption(post), "Watch\nHello")
        self.assertEqual(server.hashtag_comment(post), "#sunny #loved")
        self.assertIn("#sunny", server.outgoing_caption(post))
        calls = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            if path.endswith("/comments"):
                return {"id": "cmt"}
            if path.endswith("/media_publish"):
                return {"id": "pub1"}
            return {"id": "cont1", "uri": "https://rupload.example/ig"}

        with patch("server.graph_post", fake_post), patch("server.upload_bytes", return_value={"success": True}), patch(
            "server.wait_ig_ready", return_value="FINISHED"
        ):
            remote, container = server.publish_instagram(post, "page-token", "ig1")
        self.assertEqual((remote, container), ("pub1", "cont1"))
        self.assertEqual(calls[0][1]["caption"], "Watch\nHello")
        self.assertNotIn("#", calls[0][1]["caption"])
        self.assertEqual(calls[1], ("ig1/media_publish", {"creation_id": "cont1"}))
        self.assertEqual(calls[2], ("pub1/comments", {"message": "#sunny #loved"}))

        def fail_comment(path, _token, fields):
            if path.endswith("/comments"):
                raise RuntimeError("comment failed")
            return fake_post(path, _token, fields)

        calls.clear()
        with patch("server.graph_post", fail_comment), patch("server.upload_bytes", return_value={"success": True}), patch(
            "server.wait_ig_ready", return_value="FINISHED"
        ):
            remote, container = server.publish_instagram(post, "page-token", "ig1")
        self.assertEqual((remote, container), ("pub1", "cont1"))

        photo = {
            "hook": "",
            "caption": "Hello",
            "tags": "sunny",
            "media_kind": "image",
            "media_path": None,
            "public_image_url": "https://cdn.example/a.jpg",
        }
        calls.clear()
        with patch("server.graph_post", fake_post), patch("server.wait_ig_ready", return_value="FINISHED"):
            server.publish_instagram(photo, "page-token", "ig1")
        self.assertEqual(calls[0][1]["caption"], "Hello")
        self.assertEqual(calls[2][0], "pub1/comments")
        self.assertEqual(calls[2][1]["message"], "#sunny")

        facebook = []

        def fake_facebook(path, _token, fields):
            facebook.append((path, dict(fields)))
            if fields.get("upload_phase") == "start":
                return {"video_id": "vid1", "upload_url": "https://rupload.example/vid1"}
            return {"success": True}

        with patch("server.graph_post", fake_facebook), patch("server.upload_bytes", return_value={"success": True}), patch(
            "server.wait_fb_reel_ready", return_value="ready"
        ):
            self.assertEqual(server.publish_facebook(post, "page-token", "page1"), "vid1")
        self.assertIn("#sunny", facebook[1][1]["description"])
        self.assertIn("Hello", facebook[1][1]["description"])

    def test_a_captioned_draft_is_marked_ready(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "A sunny reel", None, None, None, ["instagram"], future, status="draft", hook="Watch",
        )
        rows = server.list_posts(db)
        drafts = [item for item in server.unique_posts(rows) if item["row"]["status"] == "draft"]

        def ready_page(rows_now):
            strip = server.render_workshop(
                None, [item for item in server.unique_posts(rows_now) if item["row"]["status"] == "draft"],
                [], None, [], None, False,
            )
            return strip + server.render_schedule(rows_now, selected_id=post_id)

        page = ready_page(rows)
        self.assertGreaterEqual(page.count(">Ready</span>"), 2)
        self.assertNotIn("<script>", page)
        db.execute(
            "UPDATE post SET prepare_note = ? WHERE id = ?",
            ("The caption may not match this reel.", post_id),
        )
        db.commit()
        flagged = ready_page(server.list_posts(db))
        self.assertNotIn(">Ready</span>", flagged)
        db.execute("UPDATE post SET prepare_note = ? WHERE id = ?", ("Cover frame updated.", post_id))
        db.commit()
        updated = ready_page(server.list_posts(db))
        self.assertGreaterEqual(updated.count(">Ready</span>"), 2)
        db.execute("UPDATE post SET status = 'queued' WHERE id = ?", (post_id,))
        db.commit()
        queued = ready_page(server.list_posts(db))
        self.assertNotIn(">Ready</span>", queued)

    def test_a_waiting_reply_runs_before_the_next_prepare(self):
        gate = server.ModelGate()
        order = []
        inside = threading.Event()
        release = threading.Event()

        def prepare():
            with gate.hold(reply=False):
                order.append("prepare")
                inside.set()
                self.assertTrue(release.wait(3))
                order.append("prepare-done")

        def reply():
            with gate.hold(reply=True):
                order.append("reply")

        def second():
            with gate.hold(reply=False):
                order.append("second")

        first = threading.Thread(target=prepare)
        waiter = threading.Thread(target=reply)
        later = threading.Thread(target=second)
        first.start()
        self.assertTrue(inside.wait(3))
        waiter.start()
        deadline = time.time() + 3
        while time.time() < deadline:
            with gate._cond:
                if gate._replies:
                    break
            time.sleep(0.01)
        else:
            release.set()
            first.join(1)
            self.fail("reply did not queue")
        later.start()
        time.sleep(0.05)
        release.set()
        first.join(3)
        waiter.join(3)
        later.join(3)
        self.assertEqual(order, ["prepare", "prepare-done", "reply", "second"])

    def test_browse_stays_inside_home_and_fills_the_folder_box(self):
        outside = server.browse_listing("/tmp", "reel")
        self.assertEqual(outside["current"], str(server.home_directory()))
        self.assertIn("home directory", outside["error"])
        spaced = server.schedule_href(pick="reel", at="/home/prateekdwivedi/my folder")
        self.assertIn("pick=reel", spaced)
        self.assertIn("at=/home/prateekdwivedi/my%20folder", spaced)
        with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
            root = Path(tmp)
            nested = root / "songs"
            nested.mkdir()
            (nested / "alpha.mp3").write_bytes(b"a")
            (nested / "take.mp4").write_bytes(b"t")
            (root / "clip.mp4").write_bytes(b"v")
            (root / ".hidden").mkdir()
            (root / "escape").symlink_to("/tmp")
            listed = server.browse_listing(str(root), "reel")
            names = [name for name, _path in listed["folders"]]
            self.assertEqual(listed["current"], str(root.resolve()))
            self.assertIn("songs", names)
            self.assertNotIn(".hidden", names)
            self.assertNotIn("escape", names)
            self.assertIn("clip.mp4", listed["files"])
            self.assertNotIn("alpha.mp3", listed["files"])
            music = server.browse_listing(str(nested), "music")
            self.assertIn("alpha.mp3", music["files"])
            page = server.render_workshop(
                None, [], [], None, [], None, False,
                reel_inbox=str(root.resolve()),
                pick="reel",
                listing=listed,
                saved_reel=str(root.resolve()),
            )
            self.assertIn(">Browse</button>", page)
            self.assertIn("Use this folder", page)
            self.assertIn("clip.mp4", page)
            self.assertIn('name="filename" value="clip.mp4"', page)
            self.assertIn(">Make draft</button>", page)
            self.assertNotIn("<script>", page)
            other = server.browse_listing(str(nested), "reel")
            unsaved = server.render_workshop(
                None, [], [], None, [], None, False,
                pick="reel",
                listing=other,
                saved_reel=str(root.resolve()),
            )
            self.assertIn("Save this folder to draft a video from it.", unsaved)
            self.assertNotIn("Make draft", unsaved)
            self.assertNotIn("<script>", unsaved)
            chosen = server.render_workshop(None, [], [], None, [], None, False, reel_inbox=str(nested.resolve()), music_dir=str(nested.resolve()))
            self.assertIn(f'name="reel_inbox" value="{nested.resolve()}"', chosen)
            self.assertIn(f'name="music_dir" value="{nested.resolve()}"', chosen)
            self.assertIn('action="/planner/browse"', chosen)
            self.assertIn('name="target" value="reel"', chosen)
            self.assertIn('name="target" value="music"', chosen)
            self.assertIn('form="reel-browse"', chosen)
            self.assertIn('form="music-browse"', chosen)
            self.assertNotIn("<script>", chosen)
            self.assertTrue(server.path_under_roots(Path("/mnt/clips/reels"), [server.home_directory(), Path("/mnt/clips")]))
            self.assertFalse(server.path_under_roots(Path("/tmp/nope"), [server.home_directory(), Path("/mnt/clips")]))
            nasty = dict(listed)
            nasty["folders"] = [("<script>", str(nested.resolve()))]
            escaped = server.render_workshop(None, [], [], None, [], None, False, pick="reel", listing=nasty, saved_reel="")
            self.assertIn("&lt;script&gt;", escaped)
            self.assertNotIn("<script>", escaped)

    def test_create_post_browses_for_a_file(self):
        page = server.render_compose({"page_name": "Page", "ig_user_id": "", "ig_username": ""})
        self.assertIn('action="/compose/browse"', page)
        self.assertIn('form="file-browse"', page)
        self.assertIn(">Browse", page)
        self.assertIn('id="file-name"', page)
        self.assertIn("No file chosen", page)
        self.assertIn("<script>", page)

    def test_the_folder_window_fills_the_box_and_a_cancel_does_not(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
                chosen = str(Path(tmp).resolve())
                calls = []

                def fake_picker(directory, start=""):
                    calls.append((directory, start))
                    return chosen, ""

                original = server.open_picker
                server.open_picker = fake_picker
                try:
                    opened = FakeHandler()
                    opened.handle_planner_browse({"target": ["reel"]})
                    self.assertEqual(opened.status, 302)
                    self.assertIn("use=reel", opened.location)
                    self.assertIn("path=", opened.location)
                    self.assertTrue(calls[0][0])

                    def cancel(directory, start=""):
                        return "", ""

                    server.open_picker = cancel
                    closed = FakeHandler()
                    closed.handle_planner_browse({"target": ["music"]})
                    self.assertEqual(closed.location, "/studio")

                    def broken(directory, start=""):
                        return "", "The folder window could not open."

                    server.open_picker = broken
                    failed = FakeHandler()
                    failed.handle_planner_browse({"target": ["reel"]})
                    self.assertIn("notice=window", failed.location)
                finally:
                    server.open_picker = original


class UpdatesTests(unittest.TestCase):
    """GET /updates and the page poll. Read-only; no Meta calls."""

    def add_post(self, db, status="queued"):
        now = server.now_iso()
        cursor = db.execute(
            "INSERT INTO post (caption, networks, publish_at, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("hi", "facebook", now, status, now, now),
        )
        db.commit()
        return cursor.lastrowid

    def test_version_is_stable_and_changes_after_a_row_changes(self):
        db = memory_db()
        first = server.updates_version(db)
        self.assertIsInstance(first, str)
        self.assertEqual(first, server.updates_version(db))
        post_id = self.add_post(db)
        second = server.updates_version(db)
        self.assertNotEqual(first, second)
        db.execute("INSERT INTO delivery (post_id, network, status, updated_at) VALUES (?, ?, ?, ?)", (post_id, "facebook", "queued", "2099-01-01T00:00:00+00:00"))
        db.commit()
        third = server.updates_version(db)
        self.assertNotEqual(second, third)
        db.execute("INSERT INTO metric_point (fetched_at, network) VALUES (?, ?)", ("2099-01-02T00:00:00+00:00", "facebook"))
        db.commit()
        self.assertNotEqual(third, server.updates_version(db))

    def test_version_runs_only_selects(self):
        db = memory_db()
        self.add_post(db)
        statements = []
        db.set_trace_callback(statements.append)
        server.updates_version(db)
        db.set_trace_callback(None)
        self.assertTrue(statements)
        for sql in statements:
            self.assertTrue(sql.lstrip().upper().startswith("SELECT"), sql)

    def test_updates_endpoint_returns_json_version(self):
        with isolated_app():
            with server.db_session() as db:
                self.add_post(db)
            handler = FakeHandler("/updates")
            sent = {}
            handler.send_json = lambda status, payload: sent.update(status=status, payload=payload)
            with patch.object(server, "graph", side_effect=AssertionError("no Meta calls")), patch.object(server, "graph_post", side_effect=AssertionError("no Meta calls")):
                handler.handle_updates()
            self.assertEqual(sent["status"], 200)
            self.assertIn("version", sent["payload"])
            self.assertIsInstance(sent["payload"]["version"], str)

    def test_updates_without_a_database_does_not_create_one(self):
        with isolated_app():
            handler = FakeHandler("/updates")
            sent = {}
            handler.send_json = lambda status, payload: sent.update(status=status, payload=payload)
            handler.handle_updates()
            self.assertEqual(sent["status"], 200)
            self.assertFalse(server.DB_PATH.exists())

    def test_every_page_has_the_poll_script_once(self):
        for title in ("Home", "Compose", "Schedule", "Connections", "Not found"):
            page = server.page_shell(title, "<p>x</p>")
            self.assertEqual(page.count('fetch("/updates"'), 1, title)
            self.assertEqual(page.count("</body>"), 1)
            self.assertLess(page.index('fetch("/updates"'), page.index("</body>"))

    def test_poll_interval_and_guards(self):
        script = server.UPDATES_SCRIPT
        self.assertTrue(30 <= server.UPDATES_POLL_SECONDS <= 60)
        self.assertIn(str(server.UPDATES_POLL_SECONDS * 1000), script)
        self.assertIn("document.hidden", script)
        self.assertIn("document.activeElement", script)
        self.assertIn("prepare-progress", script)
        self.assertIn("dirty", script)
        for tag in ("INPUT", "TEXTAREA", "SELECT"):
            self.assertIn(tag, script)


class ProgressTests(unittest.TestCase):
    """The prepare and scheduled-reel banner. Read-only progress; no Meta calls."""

    def test_the_progress_bar_moves_through_the_current_reel(self):
        self.assertEqual(server.job_phases("fill", {}), [])
        self.assertEqual(
            server.job_phases("prepare", {"qc_face": False, "qc_quiet": False, "qc_caption": False}),
            ["frames", "cover", "caption"],
        )
        self.assertEqual(
            server.job_phases("recheck", {"qc_duplicate": False, "qc_face": True, "qc_quiet": False, "qc_caption": True}),
            ["face", "match"],
        )
        self.assertEqual(server.face_sample_step(["clear", "odd", "odd", "clear"]), "One face, 1 odd stretch.")
        self.assertEqual(server.face_sample_step(["odd", "odd"]), "1 odd stretch to check.")
        self.assertEqual(server.face_sample_step(["bad", "bad"]), "Another face is in this reel.")
        self.assertEqual(
            server.progress_ratio({"stage": "fill", "done": 3, "total": 7, "phase": 2, "phases": 4}),
            3 / 7,
        )
        face = {
            "stage": "recheck",
            "done": 1,
            "total": 4,
            "phases": 4,
            "phase": 1,
            "phase_name": "face",
            "look": 3,
            "looks": 8,
        }
        self.assertAlmostEqual(server.progress_ratio(face), (1 + (1 + 3 / 8) / 4) / 4)
        quiet = dict(face, phase=2, phase_name="quiet", look=3, looks=8)
        self.assertAlmostEqual(server.progress_ratio(quiet), (1 + 2 / 4) / 4)
        html = server.prepare_banner({
            "stage": "recheck",
            "kind": "recheck",
            "file": "clip.mp4",
            "done": 1,
            "total": 4,
            "step": "Looking at frame 3 of 8.",
            "log": ["Checking for a duplicate reel.", "Looking at frame 3 of 8."],
            **{key: face[key] for key in ("phases", "phase", "phase_name", "look", "looks")},
        })
        self.assertIn("Checking scheduled reels 2 of 4", html)
        self.assertIn("Looking at frame 3 of 8.", html)
        self.assertIn("Checking for a duplicate reel.", html)
        self.assertEqual(html.count("Looking at frame 3 of 8."), 1)
        self.assertIn('style="width:34%"', html)
        self.assertIn('aria-valuenow="34"', html)
        self.assertIn('fetch("/planner/progress"', html)
        self.assertIn(str(server.PROGRESS_POLL_SECONDS * 1000), html)

    def test_note_progress_keeps_a_short_trail(self):
        db = memory_db()
        server.set_prepare_status(db, {
            "stage": "recheck",
            "file": "a.mp4",
            "done": 0,
            "total": 1,
            "log": [],
        })
        for index in range(12):
            server.note_progress(db, None, f"Step {index}")
        status = server.load_prepare_status(db)
        self.assertEqual(status["step"], "Step 11")
        self.assertEqual(status["file"], "a.mp4")
        self.assertEqual(status["log"], [f"Step {index}" for index in range(4, 12)])
        server.note_progress(db, None, "Step 11")
        self.assertEqual(server.load_prepare_status(db)["log"].count("Step 11"), 1)
        server.set_prepare_status(db, {"stage": "done", "log": []})
        server.note_progress(db, None, "Too late")
        self.assertEqual(server.load_prepare_status(db)["stage"], "done")
        self.assertNotIn("step", server.load_prepare_status(db))

    def test_prepare_and_recheck_name_each_phase(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]
        steps = []

        def remember(step, phase=None, phase_name="", look=None, looks=None, phases=None):
            steps.append(phase_name)

        def check(path, ask=None, progress=None, **kwargs):
            if progress:
                progress("Sampling frames.")
                progress("Looking at frame 1 of 1.", look=1, looks=1)
            return pass_report()

        def asker(prompt, _images):
            if "checking an Instagram caption" in prompt:
                return {"matches": True}
            return {"hook": "Hi", "caption": "There", "tags": []}

        with temp_media() as media:
            (media / "eeeeeeeeeeeeeeee.mp4").write_bytes(b"video")
            post_id = server.insert_post(
                db, "", "eeeeeeeeeeeeeeee.mp4", "video", None, ["instagram"], future,
                status="draft", hook="Hi",
            )
            with patch("server.inspect_reel", side_effect=check), patch(
                "server.trim_edge_silence", return_value=""
            ), patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                server.prepare_draft(db, post_id, asker=asker, progress=remember)
        self.assertEqual(steps, ["face", "face", "quiet", "quiet", "frames", "cover", "caption", "match", "match"])

        steps.clear()
        with temp_media() as media:
            name = "ffffffffffffffff.mp4"
            (media / name).write_bytes(b"video")
            queued = server.insert_post(
                db, "Keep", name, "video", None, ["instagram"], future,
                status="queued", hook="Keep this hook", account_id=1, source_name="clip.mp4",
            )
            with patch("server.reel_frame_hash", return_value="1234567890abcdef"), patch(
                "server.inspect_reel", side_effect=check
            ), patch("server.trim_edge_silence", return_value=""), patch(
                "server.grab_frames", return_value=frames
            ):
                outcome, note = server.recheck_queued_post(db, queued, asker=asker, progress=remember)
        self.assertEqual(outcome, "checked")
        self.assertEqual(note, "")
        self.assertEqual(steps, [
            "duplicate", "duplicate",
            "face", "face",
            "quiet", "quiet",
            "match", "match",
        ])

    def test_planner_progress_is_read_only(self):
        db = memory_db()
        statements = []
        db.set_trace_callback(statements.append)
        self.assertEqual(server.planner_progress_payload(db), {"running": False})
        server.set_prepare_status(db, {
            "stage": "prepare",
            "file": "clip.mp4",
            "done": 0,
            "total": 1,
            "step": "Sampling frames.",
            "log": ["Sampling frames."],
        })
        statements.clear()
        payload = server.planner_progress_payload(db)
        db.set_trace_callback(None)
        self.assertTrue(payload["running"])
        self.assertIn("Sampling frames.", payload["html"])
        self.assertNotIn("<script>", payload["html"])
        self.assertTrue(statements)
        for sql in statements:
            self.assertTrue(sql.lstrip().upper().startswith("SELECT"), sql)

        with isolated_app():
            handler = FakeHandler("/planner/progress")
            sent = {}
            handler.send_json = lambda status, payload: sent.update(status=status, payload=payload)
            with patch.object(server, "graph", side_effect=AssertionError("no Meta calls")), patch.object(
                server, "graph_post", side_effect=AssertionError("no Meta calls")
            ):
                handler.handle_planner_progress()
            self.assertEqual(sent["status"], 200)
            self.assertFalse(sent["payload"]["running"])
            self.assertFalse(server.DB_PATH.exists())


class TrialReelTests(unittest.TestCase):
    def test_trial_and_comment_prompt(self):
        prompt = server.caption_prompt("Write it short.", ["loved"])
        self.assertIn('{"hook": "", "caption": "", "tags": ["tag"], "ask": ""}', prompt)
        self.assertIn("ask is one short question people can answer in a comment", prompt)
        self.assertIn("It is not a hashtag.", prompt)

        db = memory_db()
        for key in ("qc_face", "qc_quiet", "qc_caption", "qc_duplicate"):
            server.write_setting(db, key, "0", 1)
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "", "dddddddddddddddd.mp4", "video", None, ["instagram"], future,
            status="draft", source_name="clip.mp4", account_id=1,
        )
        frames = [(1000, b"\xff\xd8" + b"a" * 40)]
        seen = []

        def asker(text, _images):
            seen.append(text)
            if "Keep mine" in text:
                return {"hook": "Other", "caption": "Other caption", "tags": ["nope"], "ask": "Replace me?"}
            return {"hook": "Watch", "caption": "A sunny reel", "tags": ["sunny"], "ask": "  What #song?  "}

        root = Path(tempfile.mkdtemp())
        media = root / "media"
        thumbs = root / "thumbs"
        media.mkdir()
        thumbs.mkdir()
        original = (server.MEDIA_DIR, server.THUMB_DIR)
        server.MEDIA_DIR = media
        server.THUMB_DIR = thumbs
        try:
            (media / "dddddddddddddddd.mp4").write_bytes(b"video")
            with patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                note = server.prepare_draft(db, post_id, asker=asker)
            self.assertFalse(note)
            self.assertIn('"ask": ""', seen[0])
            row = db.execute("SELECT hook, caption, comment_ask FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(row["hook"], "Watch")
            self.assertEqual(row["caption"], "A sunny reel")
            self.assertEqual(row["comment_ask"], "What song?")
            db.execute(
                "UPDATE post SET comment_ask = ?, caption = ? WHERE id = ?",
                ("Keep mine?", "Leave this", post_id),
            )
            db.commit()

            def typed(_text, _images):
                return {"hook": "Other", "caption": "Other caption", "tags": ["nope"], "ask": "Replace me?"}

            with patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                server.prepare_draft(db, post_id, asker=typed)
            kept = db.execute("SELECT caption, comment_ask FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(kept["caption"], "Leave this")
            self.assertEqual(kept["comment_ask"], "Keep mine?")

            def down(_text, _images):
                raise RuntimeError("down")

            with patch("server.grab_frames", return_value=frames), patch("server.speech_excerpt", return_value=None):
                failed = server.prepare_draft(db, post_id, asker=down)
            self.assertIn("usable", failed)
            still = db.execute("SELECT comment_ask, caption FROM post WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(still["comment_ask"], "Keep mine?")
            self.assertEqual(still["caption"], "Leave this")
            self.assertTrue(server.store_prepare_fields(db, post_id, "", "", "", None, "", "recheck note"))
            rechecked = db.execute(
                "SELECT comment_ask, prepare_note FROM post WHERE id = ?",
                (post_id,),
            ).fetchone()
            self.assertEqual(rechecked["comment_ask"], "Keep mine?")
            self.assertEqual(rechecked["prepare_note"], "recheck note")
        finally:
            server.MEDIA_DIR, server.THUMB_DIR = original
            import shutil
            shutil.rmtree(root, ignore_errors=True)

        monday = server.planner_monday()
        queued_at = (monday + timedelta(hours=12)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        now = datetime.now(server.IST)
        week_end = server.planner_monday(now) + timedelta(days=7)
        draft_moment = now + timedelta(hours=2)
        if not now < draft_moment < week_end:
            draft_moment = week_end - timedelta(minutes=20)
        draft_at = draft_moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        manual = server.insert_post(
            db, "Hello there", "eeeeeeeeeeeeeeee.mp4", "video", None, ["instagram", "facebook"], draft_at,
            status="draft", hook="Watch", source_name="fresh.mp4", account_id=1,
        )
        shared = server.insert_post(
            db, "Shared reel", "ffffffffffffffff.mp4", "video", None, ["instagram"], queued_at,
            status="queued", source_name="shared.mp4", account_id=1,
        )
        db.execute(
            "UPDATE post SET trial = 'manual', ask_comment = 1, comment_ask = ? WHERE id = ?",
            ("What would you do?", manual),
        )
        db.execute("UPDATE post SET trial = 'performance' WHERE id = ?", (shared,))
        db.commit()
        def trial_page(rows_now, prepare_status=None):
            drafts = [item for item in server.unique_posts(rows_now) if item["row"]["status"] == "draft"]
            return server.render_workshop(
                None, drafts, [], None, [], prepare_status, False,
            ) + server.render_schedule(rows_now, selected_id=manual)

        page = trial_page(server.list_posts(db))
        self.assertIn('<span class="mini">Trial</span>', page)
        self.assertIn('<span class="mini">Trial · shares if it does well</span>', page)
        self.assertIn('<span class="mini">Asks for a comment</span>', page)
        self.assertIn("What would you do?", page)
        self.assertIn("Trial on Instagram, until you share it in the app.", page)
        self.assertIn('value="trial_keep"', page)
        self.assertIn(">Trial, keep it</button>", page)
        self.assertIn('value="trial_share"', page)
        self.assertIn(">Trial, share if it does well</button>", page)
        self.assertIn('value="trial_clear"', page)
        self.assertIn(">Not a trial</button>", page)
        self.assertIn('value="ask_on"', page)
        self.assertIn(">Ask for a comment</button>", page)
        self.assertIn('value="ask_off"', page)
        self.assertIn(">Don't ask</button>", page)
        self.assertIn(">Schedule</button>", page)
        self.assertNotIn("<script>", page)
        running = trial_page(
            server.list_posts(db),
            {"stage": "prepare", "file": "a.mp4", "done": 0, "total": 1, "created": [], "skipped": []},
        )
        self.assertNotIn('value="trial_keep"', running)
        self.assertNotIn('value="ask_on"', running)
        self.assertNotIn(">Trial, keep it</button>", running)
        self.assertNotIn(">Don't ask</button>", running)
        self.assertIn("Queue stays off", running)

        photo = server.insert_post(
            db, "Pic", None, "image", "https://cdn.example/a.jpg", ["instagram"], future, status="draft", account_id=1,
        )
        facebook_only = server.insert_post(
            db, "Page", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["facebook"], future, status="draft", account_id=1,
        )
        posted = server.insert_post(
            db, "Old", "bbbbbbbbbbbbbbbb.mp4", "video", None, ["instagram"], server.now_iso(),
            status="queued", source_name="used.mp4", account_id=1,
        )
        server.mark_delivery(db, posted, "instagram", "published", remote_id="remote-used")
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (posted,))
        db.commit()
        repeat = server.insert_post(
            db, "Again", "cccccccccccccccc.mp4", "video", None, ["instagram"], future,
            status="draft", source_name="used.mp4", account_id=1,
        )
        other_page = server.insert_post(
            db, "Other page", "9999999999999999.mp4", "video", None, ["instagram"], server.now_iso(),
            status="queued", source_name="fresh.mp4", account_id=2,
        )
        server.mark_delivery(db, other_page, "instagram", "published", remote_id="remote-other")
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (other_page,))
        blank = server.insert_post(
            db, "Blank", "1212121212121212.mp4", "video", None, ["instagram"], server.now_iso(),
            status="queued", source_name="", account_id=1,
        )
        server.mark_delivery(db, blank, "instagram", "published", remote_id="remote-blank")
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (blank,))
        blank_draft = server.insert_post(
            db, "Blank draft", "3434343434343434.mp4", "video", None, ["instagram"], future,
            status="draft", source_name="", account_id=1,
        )
        db.commit()

        marked, skipped = server.mark_drafts(db, [photo], "trial_keep", account_id=1)
        self.assertEqual(marked, [])
        self.assertEqual(skipped[0]["error"], "A trial has to be a video.")
        marked, skipped = server.mark_drafts(db, [facebook_only], "trial_keep", account_id=1)
        self.assertEqual(skipped[0]["error"], "Choose Instagram before marking a trial.")
        marked, skipped = server.mark_drafts(db, [repeat], "trial_share", account_id=1)
        self.assertEqual(skipped[0]["error"], "A trial has to be a new video. This one was already posted.")
        marked, skipped = server.mark_drafts(db, [facebook_only], "ask_on", account_id=1)
        self.assertEqual(skipped[0]["error"], "A comment prompt goes to Instagram.")
        marked, skipped = server.mark_drafts(db, [shared], "trial_clear", account_id=1)
        self.assertEqual(skipped[0]["error"], "Only a draft can be marked.")
        self.assertEqual(db.execute("SELECT trial FROM post WHERE id = ?", (shared,)).fetchone()["trial"], "performance")
        marked, skipped = server.mark_drafts(db, [manual], "trial_keep", account_id=2)
        self.assertEqual(skipped[0]["error"], "Only a draft can be marked.")
        marked, skipped = server.mark_drafts(db, [blank_draft, photo], "trial_keep", account_id=1)
        self.assertEqual(marked, [blank_draft])
        self.assertEqual(skipped[0]["error"], "A trial has to be a video.")
        self.assertEqual(db.execute("SELECT trial FROM post WHERE id = ?", (blank_draft,)).fetchone()["trial"], "manual")
        marked, skipped = server.mark_drafts(db, [manual], "trial_share", account_id=1)
        self.assertEqual(marked, [manual])
        self.assertEqual(db.execute("SELECT trial FROM post WHERE id = ?", (manual,)).fetchone()["trial"], "performance")
        marked, skipped = server.mark_drafts(db, [manual], "trial_clear", account_id=1)
        self.assertEqual(marked, [manual])
        self.assertEqual(db.execute("SELECT trial FROM post WHERE id = ?", (manual,)).fetchone()["trial"], "")
        marked, skipped = server.mark_drafts(db, [photo], "ask_on", account_id=1)
        self.assertEqual(marked, [photo])
        self.assertEqual(db.execute("SELECT ask_comment FROM post WHERE id = ?", (photo,)).fetchone()["ask_comment"], 1)
        marked, skipped = server.mark_drafts(db, [photo], "ask_off", account_id=1)
        self.assertEqual(db.execute("SELECT ask_comment FROM post WHERE id = ?", (photo,)).fetchone()["ask_comment"], 0)
        self.assertEqual(server.mark_sentence(1, "trial_keep"), "Marked 1 draft as a trial. It stays a trial until you share it in the Instagram app.")
        self.assertEqual(server.mark_sentence(2, "trial_share"), "Marked 2 drafts as a trial. Instagram can share them if they do well.")

        calls = []
        uploaded = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            if path.endswith("/comments"):
                return {"id": "cmt"}
            if path.endswith("/media_publish"):
                return {"id": "pub1"}
            return {"id": "cont-new", "uri": "https://rupload.example/ig"}

        def fatal_container(*_args, **_kwargs):
            return {"status_code": "ERROR", "status": "Invalid aspect ratio"}

        trial_post = {
            "id": manual,
            "caption": "Hello",
            "hook": "",
            "tags": "sunny",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
            "trial": "manual",
            "ask_comment": 1,
            "comment_ask": "What would you do?",
            "source_name": "fresh.mp4",
            "account_id": 1,
        }
        with patch("server.graph", fatal_container), patch("server.graph_post", fake_post), patch(
            "server.upload_bytes", lambda *_args: uploaded.append("upload")
        ), patch("server.wait_ig_ready", return_value="FINISHED"):
            remote, container = server.publish_instagram(trial_post, "page-token", "ig1", container_id="old", db=db)
        self.assertEqual((remote, container), ("pub1", "cont-new"))
        self.assertEqual(uploaded, ["upload"])
        self.assertEqual(calls[0][1]["trial_params"], '{"graduation_strategy":"MANUAL"}')
        self.assertEqual(calls[0][1]["is_comment_prompt_used"], "true")
        self.assertEqual(calls[0][1]["caption"], "Hello\nWhat would you do?")
        self.assertEqual(calls[2], ("pub1/comments", {"message": "#sunny"}))
        self.assertNotIn("What would you do?", calls[2][1]["message"])

        calls.clear()
        uploaded.clear()
        trial_post["trial"] = "performance"
        trial_post["caption"] = "Hello\nWhat would you do?"
        with patch("server.graph", fatal_container), patch("server.graph_post", fake_post), patch(
            "server.upload_bytes", lambda *_args: uploaded.append("upload")
        ), patch("server.wait_ig_ready", return_value="FINISHED"):
            server.publish_instagram(trial_post, "page-token", "ig1", container_id="old", db=db)
        self.assertEqual(calls[0][1]["trial_params"], '{"graduation_strategy":"SS_PERFORMANCE"}')
        self.assertEqual(calls[0][1]["caption"], "Hello\nWhat would you do?")
        self.assertEqual(calls[0][1]["caption"].lower().count("what would you do?"), 1)

        calls.clear()
        asking = {
            "caption": "Hello",
            "hook": "",
            "tags": "",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
            "ask_comment": 1,
            "comment_ask": "",
        }
        with patch("server.graph_post", fake_post), patch("server.upload_bytes", lambda *_args: None), patch(
            "server.wait_ig_ready", return_value="FINISHED"
        ):
            server.publish_instagram(asking, "page-token", "ig1")
        self.assertEqual(calls[0][1]["caption"], "Hello")
        self.assertEqual(calls[0][1]["is_comment_prompt_used"], "true")
        self.assertNotIn("trial_params", calls[0][1])

        empty = {
            "caption": "",
            "hook": "",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
            "ask_comment": 1,
            "comment_ask": "",
        }
        with patch("server.graph_post") as mocked:
            with self.assertRaisesRegex(RuntimeError, "needs caption text"):
                server.publish_instagram(empty, "page-token", "ig1")
            mocked.assert_not_called()

        photo_post = {
            "caption": "Hello",
            "hook": "",
            "media_kind": "image",
            "media_path": None,
            "public_image_url": "https://cdn.example/a.jpg",
            "trial": "manual",
            "ask_comment": 1,
            "comment_ask": "Really?",
        }
        with patch("server.graph_post") as mocked, patch("server.graph") as looked:
            with self.assertRaisesRegex(RuntimeError, "has to be a video"):
                server.publish_instagram(photo_post, "page-token", "ig1")
            mocked.assert_not_called()
            looked.assert_not_called()
        photo_post["trial"] = ""
        calls.clear()
        with patch("server.graph", fatal_container), patch("server.graph_post", fake_post), patch(
            "server.wait_ig_ready", return_value="FINISHED"
        ):
            server.publish_instagram(photo_post, "page-token", "ig1", container_id="old-photo")
        self.assertEqual(calls[0][1]["image_url"], "https://cdn.example/a.jpg")
        self.assertEqual(calls[0][1]["is_comment_prompt_used"], "true")
        self.assertEqual(calls[0][1]["caption"], "Hello\nReally?")
        self.assertNotIn("trial_params", calls[0][1])
        self.assertNotEqual(calls[1][1].get("creation_id"), "old-photo")

        repeat_post = {
            "id": repeat,
            "caption": "Again",
            "hook": "",
            "media_kind": "video",
            "media_path": "clip.mp4",
            "public_image_url": None,
            "trial": "manual",
            "source_name": "used.mp4",
            "account_id": 1,
        }
        with patch("server.graph_post") as mocked, patch("server.graph") as looked:
            with self.assertRaisesRegex(RuntimeError, "already posted"):
                server.publish_instagram(repeat_post, "page-token", "ig1", db=db)
            mocked.assert_not_called()
            looked.assert_not_called()

        facebook = []

        def fake_facebook(path, _token, fields):
            facebook.append(dict(fields))
            if fields.get("upload_phase") == "start":
                return {"video_id": "vid1", "upload_url": "https://rupload.example/vid1"}
            return {"success": True}

        trial_post["caption"] = "Hello"
        trial_post["tags"] = ""
        trial_post["hook"] = ""
        with patch("server.graph_post", fake_facebook), patch("server.upload_bytes", lambda *_args: None), patch(
            "server.wait_fb_reel_ready", return_value="ready"
        ):
            server.publish_facebook(trial_post, "page-token", "page1")
        self.assertNotIn("trial_params", facebook[1])
        self.assertNotIn("is_comment_prompt_used", facebook[1])
        self.assertEqual(facebook[1]["description"], "Hello")

        db.execute("UPDATE post SET trial = 'manual' WHERE id = ?", (manual,))
        db.commit()
        copied = server.duplicate_post(db, manual)
        copy = db.execute("SELECT trial, comment_ask, ask_comment, status FROM post WHERE id = ?", (copied,)).fetchone()
        self.assertEqual(copy["status"], "draft")
        self.assertEqual(copy["trial"], "")
        self.assertEqual(copy["comment_ask"], "What would you do?")
        self.assertEqual(copy["ask_comment"], 1)
        self.assertEqual(db.execute("SELECT trial FROM post WHERE id = ?", (manual,)).fetchone()["trial"], "manual")

        with isolated_app():
            app_db = server.connect_db()
            try:
                one = server.insert_post(
                    app_db, "One", "aaaaaaaaaaaaaaaa.mp4", "video", None, ["instagram"], future,
                    status="draft", source_name="one.mp4",
                )
                two = server.insert_post(
                    app_db, "Two", None, "image", "https://cdn.example/b.jpg", ["instagram"], future, status="draft",
                )
            finally:
                app_db.close()
            fake = Recorder()
            with patch.object(server.WAKE, "set") as woken:
                server.Handler.handle_planner_settings(fake, {"action": ["trial_keep"], "post_id": [str(one), str(two)], "next": ["/studio"]})
                woken.assert_not_called()
            self.assertEqual(fake.location, "/studio")
            app_db = server.connect_db()
            try:
                notice = server.state_get(app_db, "planner_notice")
                self.assertEqual(
                    notice,
                    "Marked 1 draft as a trial. It stays a trial until you share it in the Instagram app. A trial has to be a video.",
                )
                self.assertEqual(app_db.execute("SELECT status, trial FROM post WHERE id = ?", (one,)).fetchone()["status"], "draft")
                self.assertEqual(app_db.execute("SELECT trial FROM post WHERE id = ?", (one,)).fetchone()["trial"], "manual")
            finally:
                app_db.close()
            empty_choice = Recorder()
            server.Handler.handle_planner_settings(empty_choice, {"action": ["ask_on"]})
            app_db = server.connect_db()
            try:
                self.assertEqual(server.state_get(app_db, "planner_notice"), "Choose a draft first.")
            finally:
                app_db.close()


class StoryTests(unittest.TestCase):
    def test_instagram_story_goes_out_with_a_reel(self):
        db = memory_db()
        save_sample_connection(db)
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        media_name = "abcdabcdabcdabcd.mp4"
        page = server.render_workshop(None, [], [], None, [], None, False)
        self.assertIn(
            "An Instagram Reel also goes out as a Story when the video is 3 to 60 seconds and 100 MB or smaller. A trial Reel does not.",
            page,
        )

        def add_video(**updates):
            post_id = server.insert_post(
                db, "Hello", media_name, "video", None, ["instagram"], future,
                status="draft", hook="Watch", tags="sunny", account_id=1,
            )
            if updates:
                columns = ", ".join(f"{key} = ?" for key in updates)
                db.execute(
                    f"UPDATE post SET {columns} WHERE id = ?",
                    (*updates.values(), post_id),
                )
                db.commit()
            return dict(db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone())

        calls = []
        uploaded = []

        def fake_post(path, _token, fields):
            calls.append((path, dict(fields)))
            if fields.get("media_type") == "STORIES":
                return {"id": "story-cont", "uri": "https://rupload.example/story"}
            if path.endswith("/comments"):
                return {"id": "cmt"}
            if path.endswith("/media_publish"):
                if fields.get("creation_id") == "story-cont":
                    return {"id": "story-pub"}
                return {"id": "pub1"}
            return {"id": "cont1", "uri": "https://rupload.example/ig"}

        def fake_upload(url, _token, _path):
            uploaded.append(url)
            return {"success": True}

        def story_fields():
            return [fields for _path, fields in calls if fields.get("media_type") == "STORIES"]

        with temp_media() as media:
            (media / media_name).write_bytes(b"video")
            eligible = add_video(ask_comment=1, comment_ask="What song?")
            with patch("server.graph_post", fake_post), patch("server.upload_bytes", fake_upload), patch(
                "server.wait_ig_ready", return_value="FINISHED"
            ), patch("server.media_seconds", return_value=15):
                remote, container = server.publish_instagram(eligible, "page-token", "ig1", db=db)
            self.assertEqual((remote, container), ("pub1", "cont1"))
            self.assertEqual(uploaded, ["https://rupload.example/ig", "https://rupload.example/story"])
            self.assertEqual(calls[0][1]["media_type"], "REELS")
            self.assertEqual(calls[0][1]["is_comment_prompt_used"], "true")
            self.assertEqual(calls[0][1]["caption"], "Watch\nHello\nWhat song?")
            self.assertEqual(calls[2], ("pub1/comments", {"message": "#sunny"}))
            self.assertEqual(story_fields(), [{"media_type": "STORIES", "upload_type": "resumable"}])
            self.assertEqual(calls[-1], ("ig1/media_publish", {"creation_id": "story-cont"}))
            story = db.execute(
                "SELECT status, remote_id, error FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                (eligible["id"],),
            ).fetchone()
            self.assertEqual(story["status"], "published")
            self.assertEqual(story["remote_id"], "story-pub")
            self.assertIsNone(story["error"])
            calls.clear()
            uploaded.clear()
            with patch("server.graph_post", fake_post), patch("server.upload_bytes", fake_upload), patch(
                "server.media_seconds", return_value=15
            ):
                server.publish_instagram_story(eligible, "page-token", "ig1", db)
            self.assertEqual(calls, [])
            self.assertEqual(uploaded, [])

            calls.clear()
            uploaded.clear()
            trial = add_video(trial="manual")
            with patch("server.graph_post", fake_post), patch("server.upload_bytes", fake_upload), patch(
                "server.wait_ig_ready", return_value="FINISHED"
            ), patch("server.media_seconds", return_value=15):
                server.publish_instagram(trial, "page-token", "ig1", db=db)
            self.assertEqual(uploaded, ["https://rupload.example/ig"])
            self.assertEqual(story_fields(), [])
            skipped = db.execute(
                "SELECT status, error FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                (trial["id"],),
            ).fetchone()
            self.assertEqual(skipped["status"], "skipped")
            self.assertEqual(skipped["error"], "A trial Reel is not posted as a Story.")

            def refuse_story(*_args, **_kwargs):
                raise AssertionError("story request")

            missing = add_video()
            missing["media_path"] = "missing.mp4"
            with patch("server.graph_post", refuse_story), patch("server.upload_bytes", refuse_story):
                server.publish_instagram_story(missing, "page-token", "ig1", db)
            self.assertEqual(
                db.execute(
                    "SELECT error FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                    (missing["id"],),
                ).fetchone()["error"],
                "The video file is missing.",
            )

            limits = [
                (61, 1000, "A story has to be 60 seconds or less."),
                (2.5, 1000, "A story has to be at least 3 seconds."),
                (10, server.STORY_MAX_BYTES + 1, "A story has to be 100 MB or smaller."),
                (None, 1000, "The video length could not be read, so no Story was posted."),
            ]
            limited_ids = []
            for seconds, size, reason in limits:
                post = add_video()
                limited_ids.append(post["id"])
                with patch("server.graph_post", refuse_story), patch("server.upload_bytes", refuse_story), patch(
                    "server.media_seconds", return_value=seconds
                ), patch("server.story_file_size", return_value=size):
                    server.publish_instagram_story(post, "page-token", "ig1", db)
                row = db.execute(
                    "SELECT status, error FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                    (post["id"],),
                ).fetchone()
                self.assertEqual(row["status"], "skipped")
                self.assertEqual(row["error"], reason)

            for seconds, size in ((3, 1000), (60, server.STORY_MAX_BYTES), (10, server.STORY_MAX_BYTES)):
                post = add_video()
                with patch("server.media_seconds", return_value=seconds), patch("server.story_file_size", return_value=size):
                    self.assertIsNone(server.story_skip_reason(post))

            calls.clear()
            uploaded.clear()
            boundary = add_video()
            with patch("server.graph_post", fake_post), patch("server.upload_bytes", fake_upload), patch(
                "server.wait_ig_ready", return_value="FINISHED"
            ), patch("server.media_seconds", return_value=60), patch(
                "server.story_file_size", return_value=server.STORY_MAX_BYTES
            ):
                server.publish_instagram_story(boundary, "page-token", "ig1", db)
            self.assertEqual(story_fields(), [{"media_type": "STORIES", "upload_type": "resumable"}])
            self.assertEqual(uploaded, ["https://rupload.example/story"])
            self.assertEqual(
                db.execute(
                    "SELECT status FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                    (boundary["id"],),
                ).fetchone()["status"],
                "published",
            )

            offline = add_video()
            with patch("server.graph_post", refuse_story), patch("server.media_seconds", return_value=15):
                server.publish_instagram_story(offline, "page-token", "", db)
            offline_row = db.execute(
                "SELECT status, error FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                (offline["id"],),
            ).fetchone()
            self.assertEqual(offline_row["status"], "failed")
            self.assertEqual(offline_row["error"], "Instagram is not connected.")

            photo_id = server.insert_post(
                db, "Hello", None, "image", "https://cdn.example/a.jpg", ["instagram"], future, status="draft", account_id=1,
            )
            photo = dict(db.execute("SELECT * FROM post WHERE id = ?", (photo_id,)).fetchone())
            calls.clear()
            with patch("server.graph_post", fake_post), patch("server.wait_ig_ready", return_value="FINISHED"):
                server.publish_instagram(photo, "page-token", "ig1", db=db)
            self.assertEqual(story_fields(), [])
            self.assertIsNone(
                db.execute(
                    "SELECT id FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                    (photo_id,),
                ).fetchone()
            )

            facebook_calls = []

            def fake_facebook(path, _token, fields):
                facebook_calls.append((path, dict(fields)))
                if fields.get("upload_phase") == "start":
                    return {"video_id": "vid1", "upload_url": "https://rupload.example/vid1"}
                return {"success": True}

            with patch("server.graph_post", fake_facebook), patch("server.upload_bytes", return_value={"success": True}), patch(
                "server.wait_fb_reel_ready", return_value="ready"
            ):
                self.assertEqual(server.publish_facebook(eligible, "page-token", "page1"), "vid1")
            self.assertTrue(facebook_calls)
            self.assertFalse(any(fields.get("media_type") == "STORIES" for _path, fields in facebook_calls))

            broken_id = server.insert_post(
                db, "Hello", media_name, "video", None, ["instagram"], future,
                status="queued", hook="Watch", account_id=1,
            )
            errors = io.StringIO()

            def broken_post(path, _token, fields):
                if fields.get("media_type") == "STORIES":
                    raise RuntimeError("story broke")
                return fake_post(path, _token, fields)

            with patch("server.graph_post", broken_post), patch("server.upload_bytes", fake_upload), patch(
                "server.wait_ig_ready", return_value="FINISHED"
            ), patch("server.media_seconds", return_value=15), contextlib.redirect_stderr(errors):
                server.publish_claimed(db, broken_id)
            self.assertIn("instagram:", errors.getvalue())
            self.assertIn("story broke", errors.getvalue())
            broken = db.execute("SELECT status, error FROM post WHERE id = ?", (broken_id,)).fetchone()
            self.assertEqual(broken["status"], "published")
            self.assertIsNone(broken["error"])
            self.assertEqual(
                db.execute(
                    "SELECT status FROM delivery WHERE post_id = ? AND network = 'instagram'",
                    (broken_id,),
                ).fetchone()["status"],
                "published",
            )
            failed_story = db.execute(
                "SELECT status, error FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                (broken_id,),
            ).fetchone()
            self.assertEqual(failed_story["status"], "failed")
            self.assertEqual(failed_story["error"], "story broke")

            retry_id = server.insert_post(
                db, "Hello", media_name, "video", None, ["facebook", "instagram"], future,
                status="queued", hook="Watch", account_id=1,
            )
            facebook_state = {"fail": True}

            def flaky_facebook(*_args):
                if facebook_state["fail"]:
                    raise RuntimeError("facebook down")
                return "fb1"

            def flaky_story(path, _token, fields):
                if fields.get("media_type") == "STORIES" and facebook_state["fail"]:
                    raise RuntimeError("story broke")
                return fake_post(path, _token, fields)

            with patch("server.publish_facebook", flaky_facebook), patch("server.graph_post", flaky_story), patch(
                "server.upload_bytes", fake_upload
            ), patch("server.wait_ig_ready", return_value="FINISHED"), patch(
                "server.media_seconds", return_value=15
            ), contextlib.redirect_stderr(io.StringIO()):
                server.publish_claimed(db, retry_id)
            self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (retry_id,)).fetchone()["status"], "failed")
            self.assertNotIn(
                "story broke",
                db.execute("SELECT error FROM post WHERE id = ?", (retry_id,)).fetchone()["error"],
            )
            self.assertTrue(server.retry_post(db, retry_id))
            self.assertEqual(
                db.execute(
                    "SELECT status FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                    (retry_id,),
                ).fetchone()["status"],
                "queued",
            )
            facebook_state["fail"] = False
            calls.clear()
            with patch("server.publish_facebook", flaky_facebook), patch("server.graph_post", flaky_story), patch(
                "server.upload_bytes", fake_upload
            ), patch("server.wait_ig_ready", return_value="FINISHED"), patch("server.media_seconds", return_value=15):
                server.publish_claimed(db, retry_id)
            self.assertEqual(story_fields(), [{"media_type": "STORIES", "upload_type": "resumable"}])
            self.assertFalse(any(fields.get("media_type") == "REELS" for _path, fields in calls))
            self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (retry_id,)).fetchone()["status"], "published")
            self.assertEqual(
                db.execute(
                    "SELECT status, remote_id FROM delivery WHERE post_id = ? AND network = 'instagram_story'",
                    (retry_id,),
                ).fetchone()["status"],
                "published",
            )
            self.assertEqual(
                db.execute(
                    "SELECT status FROM delivery WHERE post_id = ? AND network = 'facebook'",
                    (retry_id,),
                ).fetchone()["status"],
                "published",
            )

            db.execute("UPDATE post SET status = 'published' WHERE id IN (?, ?)", (eligible["id"], limited_ids[0]))
            db.commit()
            rows = server.list_posts(db)
            shown = server.render_schedule(rows, selected_id=eligible["id"])
            self.assertIn("Instagram story published", shown)
            skipped_shown = server.render_schedule(rows, selected_id=limited_ids[0])
            self.assertIn("Instagram story skipped: A story has to be 60 seconds or less.", skipped_shown)
            failed_shown = server.render_schedule(rows, selected_id=broken_id)
            self.assertIn("Instagram story failed: story broke", failed_shown)


class DragRescheduleTests(unittest.TestCase):
    def test_unscheduled_draft_drawer_is_draggable_and_filterable(self):
        db = memory_db()
        save_sample_connection(db)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        unscheduled = server.insert_post(
            db, "Unscheduled draft", None, "video", None, ["instagram"],
            now.isoformat(), status="draft", account_id=1,
        )
        scheduled = server.insert_post(
            db, "Scheduled draft", None, "video", None, ["instagram"],
            (now + timedelta(days=3)).isoformat(), status="draft", account_id=1,
        )
        drafts = [item for item in server.unique_posts(server.list_posts(db)) if item["row"]["status"] == "draft"]
        html = server.render_workshop(None, drafts, [], None, [], None, False)
        self.assertIn(f'data-post="{unscheduled}"', html)
        self.assertIn(f'data-post="{scheduled}"', html)
        self.assertIn('data-scheduled="0"', html)
        self.assertIn('data-scheduled="1"', html)
        self.assertIn("1 unscheduled", html)
        self.assertIn('id="draft-filter"', html)
        self.assertIn('id="draft-unscheduled"', html)
        self.assertIn("draggable=\"true\"", html)

    def test_a_drag_moves_the_day_and_keeps_the_clock(self):
        db = memory_db()
        save_sample_connection(db)
        when = "2027-06-02T13:00:00+00:00"
        queued = server.insert_post(
            db, "Keep me", None, "video", None, ["instagram"], when, status="queued", account_id=1,
        )
        draft = server.insert_post(
            db, "Draft me", None, "video", None, ["instagram"], when, status="draft", account_id=1,
        )
        other = server.insert_post(
            db, "Other page", None, "video", None, ["instagram"], "2027-06-04T13:00:00+00:00",
            status="queued", account_id=2,
        )
        blocked = server.insert_post(
            db, "Same minute", None, "video", None, ["instagram"], "2027-06-05T13:00:00+00:00",
            status="queued", account_id=1,
        )
        published = server.insert_post(
            db, "Already out", None, "video", None, ["instagram"], when, status="queued", account_id=1,
        )
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (published,))
        db.commit()

        self.assertIsNone(server.move_post(db, queued, "2027-06-04", 1))
        moved = db.execute("SELECT status, caption, publish_at FROM post WHERE id = ?", (queued,)).fetchone()
        self.assertEqual(moved["status"], "queued")
        self.assertEqual(moved["caption"], "Keep me")
        self.assertEqual(moved["publish_at"], "2027-06-04T13:00:00+00:00")
        self.assertEqual(server.format_ist(moved["publish_at"]), "04 Jun 2027, 18:30 IST")
        self.assertEqual(
            db.execute("SELECT publish_at FROM post WHERE id = ?", (other,)).fetchone()["publish_at"],
            "2027-06-04T13:00:00+00:00",
        )

        self.assertIsNone(server.move_post(db, draft, "2027-06-03", 1))
        self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (draft,)).fetchone()["status"], "draft")
        self.assertEqual(
            db.execute("SELECT publish_at FROM post WHERE id = ?", (draft,)).fetchone()["publish_at"],
            "2027-06-03T13:00:00+00:00",
        )

        self.assertEqual(server.move_post(db, queued, "2027-06-05", 1), "That minute is already used.")
        self.assertEqual(
            db.execute("SELECT publish_at FROM post WHERE id = ?", (queued,)).fetchone()["publish_at"],
            "2027-06-04T13:00:00+00:00",
        )
        self.assertEqual(server.move_post(db, queued, "2020-01-02", 1), "Pick a time that is still ahead.")
        self.assertEqual(server.move_post(db, published, "2027-06-08", 1), "Only a draft or a queued post can be moved.")
        self.assertEqual(server.move_post(db, queued, "2027-06-08", 2), "That post can no longer be changed.")
        self.assertEqual(server.move_post(db, queued, "soon", 1), "Pick a day on the calendar.")
        self.assertEqual(
            db.execute("SELECT publish_at FROM post WHERE id = ?", (queued,)).fetchone()["publish_at"],
            "2027-06-04T13:00:00+00:00",
        )
        self.assertEqual(
            db.execute("SELECT publish_at FROM post WHERE id = ?", (blocked,)).fetchone()["publish_at"],
            "2027-06-05T13:00:00+00:00",
        )

        visible = (datetime.now(server.IST) + timedelta(days=2)).replace(hour=18, minute=30, second=0, microsecond=0)
        visible_at = visible.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        on_calendar = server.insert_post(
            db, "On the calendar", None, "video", None, ["instagram"], visible_at, status="queued", account_id=1,
        )
        gone = server.insert_post(
            db, "Already out", None, "video", None, ["instagram"], visible_at, status="queued", account_id=1,
        )
        db.execute("UPDATE post SET status = 'published' WHERE id = ?", (gone,))
        db.commit()
        shown = server.render_schedule(server.list_posts(db), month=True)
        self.assertIn("Drag a draft or a queued post onto another day", shown)
        self.assertIn('data-poll="drag"', shown)
        self.assertIn('draggable="true"', shown)
        self.assertIn(f'data-post="{on_calendar}"', shown)
        self.assertNotIn(f'data-post="{gone}"', shown)
        self.assertNotIn(f'data-post="{published}"', shown)
        self.assertIn(f'data-day="{visible.date().isoformat()}"', shown)
        self.assertIn('view=month', shown)
        self.assertNotIn("<script>", shown)

        with isolated_app():
            app_db = server.connect_db()
            try:
                save_sample_connection(app_db)
                held = server.insert_post(
                    app_db, "Keep me", None, "video", None, ["instagram"], when, status="queued", account_id=1,
                )
            finally:
                app_db.close()
            fake = Recorder()
            with patch.object(server.WAKE, "set") as woken:
                server.Handler.handle_planner_settings(
                    fake, {"action": ["move"], "post_id": [str(held)], "day": ["2027-06-04"], "view": ["month"]},
                )
                woken.assert_not_called()
            self.assertEqual(fake.status, 302)
            self.assertEqual(fake.location, f"/schedule?post={held}&view=month")
            app_db = server.connect_db()
            try:
                row = app_db.execute("SELECT status, publish_at FROM post WHERE id = ?", (held,)).fetchone()
                self.assertEqual(row["status"], "queued")
                self.assertEqual(row["publish_at"], "2027-06-04T13:00:00+00:00")
                self.assertFalse(server.state_get(app_db, "planner_notice"))
            finally:
                app_db.close()
            refused = Recorder()
            server.Handler.handle_planner_settings(
                refused, {"action": ["move"], "post_id": [str(held)], "day": ["2020-01-02"]},
            )
            self.assertEqual(refused.location, f"/schedule?post={held}")
            app_db = server.connect_db()
            try:
                self.assertEqual(server.state_get(app_db, "planner_notice"), "Pick a time that is still ahead.")
                self.assertEqual(
                    app_db.execute("SELECT publish_at FROM post WHERE id = ?", (held,)).fetchone()["publish_at"],
                    "2027-06-04T13:00:00+00:00",
                )
            finally:
                app_db.close()


class FacebookLoginTests(unittest.TestCase):
    def page(self, page_id, name, token, username):
        return {
            "id": page_id,
            "name": name,
            "access_token": token,
            "instagram_business_account": {"id": "ig-" + page_id, "username": username},
        }

    def tokens(self, db):
        return {
            row["page_id"]: (row["user_token"], row["page_token"], row["fb_user_id"], int(row["active"]))
            for row in db.execute("SELECT page_id, user_token, page_token, fb_user_id, active FROM connection")
        }

    def test_a_page_saved_before_ids_can_be_claimed_by_its_login(self):
        north = self.page("page-north", "North", "page-north", "north")
        south = self.page("page-south", "South", "page-south", "south")
        fresh = self.page("page-north", "North", "page-north-new", "north")

        def fake_graph(path, _params):
            if path == "oauth/access_token":
                return {"access_token": "token-north-new", "expires_in": 5_000_000}
            if path == "me":
                return {"id": "111", "name": "Ada North"}
            raise AssertionError(path)

        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None)
                server.save_connection(db, south, "token-south", None, fb_user_id="222", fb_user_name="Bea South")
            finally:
                db.close()
            listed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[fresh, south]):
                server.Handler.handle_callback(listed, {"state": ["same"], "code": ["abc"]})
            self.assertIn('value="page-north" checked', listed.html)
            self.assertNotIn('value="page-south"', listed.html)
            chosen = FakeHandler()
            server.Handler.handle_choose(chosen, ["page-north"])
            db = server.connect_db()
            try:
                saved = self.tokens(db)
            finally:
                db.close()
        self.assertEqual(saved["page-north"], ("token-north-new", "page-north-new", "111", 1))
        self.assertEqual(saved["page-south"], ("token-south", "page-south", "222", 1))

    def test_one_returned_page_does_not_spread_its_token(self):
        north = self.page("page-north", "North", "page-north", "north")
        south = self.page("page-south", "South", "page-south", "south")

        def fake_graph(path, _params):
            if path == "oauth/access_token":
                return {"access_token": "token-south", "expires_in": 5_000_000}
            if path == "me":
                return {"id": "222", "name": "Bea South"}
            raise AssertionError(path)

        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
            finally:
                db.close()
            one = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[south]):
                server.Handler.handle_callback(one, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(one.location, "/connections")
            db = server.connect_db()
            try:
                saved = self.tokens(db)
            finally:
                db.close()
        self.assertEqual(saved["page-north"], ("token-north", "page-north", "111", 1))
        self.assertEqual(saved["page-south"], ("token-south", "page-south", "222", 1))

    def test_a_second_login_does_not_overwrite_the_first_token(self):
        north = self.page("page-north", "North", "page-north", "north")
        south = self.page("page-south", "South", "page-south", "south")
        west = self.page("page-west", "West", "page-west", "west")

        def fake_graph(path, _params):
            if path == "oauth/access_token":
                return {"access_token": "token-south", "expires_in": 5_000_000}
            if path == "me":
                return {"id": "222", "name": "Bea South"}
            raise AssertionError(path)

        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
            finally:
                db.close()
            listed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[south, west]):
                server.Handler.handle_callback(listed, {"state": ["same"], "code": ["abc"]})
            self.assertIn('value="page-south"', listed.html)
            self.assertIn('value="page-west"', listed.html)
            self.assertNotIn('value="page-north"', listed.html)
            self.assertNotIn("222", listed.html)
            chosen = FakeHandler()
            server.Handler.handle_choose(chosen, ["page-south"])
            self.assertEqual(chosen.location, "/connections")
            db = server.connect_db()
            try:
                saved = self.tokens(db)
            finally:
                db.close()
        self.assertEqual(saved["page-north"], ("token-north", "page-north", "111", 1))
        self.assertEqual(saved["page-south"], ("token-south", "page-south", "222", 1))
        self.assertNotIn("page-west", saved)

    def test_the_same_facebook_login_refreshes_only_its_pages(self):
        north = self.page("page-north", "North", "page-north", "north")
        west = self.page("page-west", "West", "page-west", "west")
        south = self.page("page-south", "South", "page-south", "south")
        fresh_north = self.page("page-north", "North", "page-north-new", "north")
        fresh_west = self.page("page-west", "West", "page-west-new", "west")

        def fake_graph(path, _params):
            if path == "oauth/access_token":
                return {"access_token": "token-north-new", "expires_in": 5_000_000}
            if path == "me":
                return {"id": "111", "name": "Ada North"}
            raise AssertionError(path)

        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                server.save_connection(db, west, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                server.save_connection(db, south, "token-south", None, fb_user_id="222", fb_user_name="Bea South")
            finally:
                db.close()
            listed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch(
                "server.fetch_pages", return_value=[fresh_north, fresh_west, south]
            ):
                server.Handler.handle_callback(listed, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(listed.location, "/connections")
            self.assertNotIn('value="page-south"', listed.html or "")
            db = server.connect_db()
            try:
                saved = self.tokens(db)
            finally:
                db.close()
        self.assertEqual(saved["page-north"], ("token-north-new", "page-north-new", "111", 1))
        self.assertEqual(saved["page-west"], ("token-north-new", "page-west-new", "111", 1))
        self.assertEqual(saved["page-south"], ("token-south", "page-south", "222", 1))

    def test_a_refresh_leaves_a_hidden_page_hidden(self):
        north = self.page("page-north", "North", "page-north", "north")
        west = self.page("page-west", "West", "page-west", "west")
        south = self.page("page-south", "South", "page-south", "south")

        def fake_graph(path, _params):
            if path == "oauth/access_token":
                return {"access_token": "token-north-new", "expires_in": 5_000_000}
            if path == "me":
                return {"id": "111", "name": "Ada North"}
            raise AssertionError(path)

        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                west_id = server.save_connection(db, west, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                server.save_connection(db, south, "token-south", None, fb_user_id="222", fb_user_name="Bea South")
                db.execute("UPDATE connection SET active = 0 WHERE id = ?", (west_id,))
                db.commit()
            finally:
                db.close()
            listed = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[north, west]):
                server.Handler.handle_callback(listed, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(listed.location, "/connections")
            db = server.connect_db()
            try:
                saved = self.tokens(db)
            finally:
                db.close()
        self.assertEqual(saved["page-north"][3], 1)
        self.assertEqual(saved["page-west"][3], 0)
        self.assertEqual(saved["page-south"], ("token-south", "page-south", "222", 1))
        self.assertEqual(saved["page-north"][0], "token-north-new")
        self.assertEqual(saved["page-west"][0], "token-north-new")

    def test_renewal_updates_only_that_login(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        north = self.page("page-north", "North", "page-north", "north")
        south = self.page("page-south", "South", "page-south", "south")
        server.save_connection(db, north, "token-north", soon, fb_user_id="111", fb_user_name="Ada North")
        server.save_connection(db, south, "token-south", soon, fb_user_id="222", fb_user_name="Bea South")
        fresh = self.page("page-north", "North", "page-north-new", "north")

        def fake_graph(path, params):
            if path == "oauth/access_token":
                self.assertEqual(params["fb_exchange_token"], "token-north")
                return {"access_token": "token-north-new", "expires_in": 5_000_000}
            if path == "me/accounts":
                self.assertEqual(params["access_token"], "token-north-new")
                return {"data": [fresh]}
            raise AssertionError(path)

        row = dict(db.execute("SELECT * FROM connection WHERE page_id = 'page-north'").fetchone())
        with patch("server.graph", fake_graph):
            self.assertIsNone(server.maybe_refresh_token(db, row))
        saved = self.tokens(db)
        self.assertEqual(saved["page-north"][:3], ("token-north-new", "page-north-new", "111"))
        self.assertEqual(saved["page-south"][:3], ("token-south", "page-south", "222"))

        def fail_graph(path, params):
            if path == "oauth/access_token":
                self.assertEqual(params["fb_exchange_token"], "token-south")
                raise RuntimeError("renew broke")
            raise AssertionError(path)

        south_row = dict(db.execute("SELECT * FROM connection WHERE page_id = 'page-south'").fetchone())
        with patch("server.graph", fail_graph):
            notice = server.maybe_refresh_token(db, south_row)
            again = server.maybe_refresh_token(db, south_row)
        self.assertIn("renew broke", notice)
        self.assertIn("expires", notice)
        self.assertEqual(again, notice)
        self.assertEqual(server.login_notice(db, south_row), notice)
        self.assertFalse(server.login_notice(db, {"fb_user_id": "111"}))
        self.assertEqual(self.tokens(db)["page-north"][0], "token-north-new")
        self.assertEqual(self.tokens(db)["page-south"][0], "token-south")

    def test_the_background_cycle_renews_each_login_on_its_own(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        north = self.page("page-north", "North", "page-north", "north")
        south = self.page("page-south", "South", "page-south", "south")
        server.save_connection(db, north, "token-north", soon, fb_user_id="111", fb_user_name="Ada North")
        server.save_connection(db, south, "token-south", soon, fb_user_id="222", fb_user_name="Bea South")

        def fake_graph(path, params):
            if path == "oauth/access_token":
                current = params["fb_exchange_token"]
                return {"access_token": current + "-new", "expires_in": 5_000_000}
            if path == "me/accounts":
                current = params["access_token"]
                if current.startswith("token-north"):
                    return {"data": [self.page("page-north", "North", "page-north-new", "north")]}
                return {"data": [self.page("page-south", "South", "page-south-new", "south")]}
            raise AssertionError(path)

        with patch("server.graph", fake_graph):
            self.assertIsNone(server.refresh_due_logins(db))
        saved = self.tokens(db)
        self.assertEqual(saved["page-north"][:2], ("token-north-new", "page-north-new"))
        self.assertEqual(saved["page-south"][:2], ("token-south-new", "page-south-new"))

    def test_an_old_daily_check_does_not_block_a_renewal(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        save_sample_connection(db, expiry=soon)
        today = datetime.now(server.IST).date().isoformat()
        server.state_set(db, "token_checked_on", today)
        server.state_set(db, "token_notice", "Already tried")
        calls = []

        def fake_graph(path, _params):
            calls.append(path)
            if path == "oauth/access_token":
                return {"access_token": "user-new", "expires_in": 5_000_000}
            if path == "me/accounts":
                return {"data": [sample_page("page-new")]}
            raise AssertionError(path)

        with patch("server.graph", fake_graph):
            notice = server.maybe_refresh_token(db, dict(server.load_connection(db)))
        self.assertIsNone(notice)
        self.assertEqual(calls, ["oauth/access_token", "me/accounts"])
        self.assertEqual(server.state_get(db, "token_checked_on:original"), today)

    def test_the_menu_adds_the_person_when_two_logins_are_open(self):
        ada = {"id": 1, "page_name": "North", "ig_username": "north", "fb_user_id": "111", "fb_user_name": "Ada North"}
        bea = {"id": 2, "page_name": "South", "ig_username": "south", "fb_user_id": "222", "fb_user_name": "Bea South"}
        try:
            server.bind_account_bar([ada, bea], 1)
            both = server.account_switch_html("Analytics")
            server.bind_account_bar([ada], 1)
            alone = server.account_switch_html("Analytics")
        finally:
            server.clear_account_bar()
        self.assertIn("North · @north · Ada North", both)
        self.assertIn("South · @south · Bea South", both)
        self.assertIn("North · @north", alone)
        self.assertNotIn("Ada North", alone)

    def test_an_instagram_like_uses_that_pages_user_token(self):
        seen = []

        def fake_post(path, token, fields):
            seen.append((path, token, dict(fields)))
            return {}

        account = {"ig_user_id": "ig-south", "user_token": "token-south", "page_token": "page-south"}
        with patch("server.graph_post", fake_post):
            server.like_comment("instagram", "c1", account)
        self.assertEqual(seen, [("ig-south/likes", "token-south", {"comment_id": "c1"})])

    def test_turning_a_page_off_keeps_posts_and_the_other_login(self):
        north = self.page("page-north", "North", "page-north", "north")
        south = self.page("page-south", "South", "page-south", "south")
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        with isolated_app():
            db = server.connect_db()
            try:
                north_id = server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                south_id = server.save_connection(db, south, "token-south", None, fb_user_id="222", fb_user_name="Bea South")
                kept = server.insert_post(db, "Keep", None, None, None, ["facebook"], future, account_id=north_id)
                server.state_set(db, "account_id", str(north_id))
            finally:
                db.close()
            hidden = FakeHandler()
            server.Handler.handle_connection_action(hidden, {"action": ["off"], "account_id": [str(north_id)]})
            self.assertEqual(hidden.location, "/connections")
            home = FakeHandler()
            server.Handler.handle_home(home)
            self.assertNotIn(">Reconnect</a>", home.html)
            self.assertNotIn("Add a Facebook login", home.html)
            self.assertNotIn("Hide this Facebook login", home.html)
            self.assertIn("South", home.html)
            self.assertNotIn(">North", home.html)
            page = FakeHandler()
            server.Handler.handle_connections(page)
            self.assertIn("Ada North", page.html)
            self.assertIn("Bea South", page.html)
            self.assertIn('value="on"', page.html)
            self.assertIn(">Off</button>", page.html)
            self.assertNotIn(">111<", page.html)
            self.assertNotIn(">222<", page.html)
            self.assertNotIn('value="111"', page.html)
            self.assertNotIn('value="222"', page.html)
            self.assertNotIn("token-north", page.html)
            self.assertNotIn("token-south", page.html)
            db = server.connect_db()
            try:
                saved = self.tokens(db)
                post = db.execute("SELECT id, account_id FROM post WHERE id = ?", (kept,)).fetchone()
                self.assertEqual(server.selected_account_id(db), south_id)
            finally:
                db.close()
        self.assertEqual(saved["page-north"], ("token-north", "page-north", "111", 0))
        self.assertEqual(saved["page-south"], ("token-south", "page-south", "222", 1))
        self.assertEqual(post["account_id"], north_id)

    def test_one_saved_page_stays_off_when_that_login_returns(self):
        north = self.page("page-north", "North", "page-north", "north")
        fresh = self.page("page-north", "North", "page-north-new", "north")

        def fake_graph(path, _params):
            if path == "oauth/access_token":
                return {"access_token": "token-north-new", "expires_in": 5_000_000}
            if path == "me":
                return {"id": "111", "name": "Ada North"}
            raise AssertionError(path)

        with isolated_app():
            db = server.connect_db()
            try:
                north_id = server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                db.execute("UPDATE connection SET active = 0 WHERE id = ?", (north_id,))
                db.commit()
            finally:
                db.close()
            one = FakeHandler(cookie="meta_state=same")
            with patch("server.graph", side_effect=fake_graph), patch("server.fetch_pages", return_value=[fresh]):
                server.Handler.handle_callback(one, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(one.location, "/connections")
            db = server.connect_db()
            try:
                saved = self.tokens(db)
            finally:
                db.close()
        self.assertEqual(saved["page-north"], ("token-north-new", "page-north-new", "111", 0))


class ConnectionPageTests(unittest.TestCase):
    def test_connections_names_later_logins_and_hides_ids(self):
        north = {
            "id": "page-north",
            "name": "North",
            "access_token": "token-north",
            "instagram_business_account": {"id": "ig-north", "username": "north"},
        }
        plain = {"id": "page-plain", "name": "Plain", "access_token": "token-plain"}
        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                plain_id = server.save_connection(db, plain, "token-plain", None, fb_user_id="111", fb_user_name="Ada North")
                db.execute("UPDATE connection SET active = 0 WHERE id = ?", (plain_id,))
                db.commit()
            finally:
                db.close()
            page = FakeHandler(path="/connections")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn('<h1>Connections</h1>', page.html)
            self.assertIn("Add a Facebook login", page.html)
            self.assertIn('href="/auth/meta/start"', page.html)
            self.assertIn("Ada North", page.html)
            self.assertIn("Instagram @north", page.html)
            self.assertIn("No linked Instagram", page.html)
            self.assertIn(">Off</button>", page.html)
            self.assertIn(">On</button>", page.html)
            self.assertIn(">In use</span>", page.html)
            self.assertIn('class="connect-grid"', page.html)
            self.assertIn("Connect a YouTube channel", page.html)
            self.assertIn("Connect a LinkedIn account", page.html)
            self.assertIn("Connect an X account", page.html)
            self.assertIn(">X</h2>", page.html)
            self.assertIn("Not connected yet.", page.html)
            self.assertIn(">@north</strong>", page.html)
            self.assertNotIn("TikTok", page.html)
            self.assertNotIn("Threads", page.html)
            self.assertNotIn("Bluesky", page.html)
            self.assertNotIn("Pinterest", page.html)
            instagram = page.html.split(">Instagram</h2>", 1)[1].split("<section", 1)[0]
            youtube = page.html.split(">YouTube</h2>", 1)[1].split("<section", 1)[0]
            linkedin = page.html.split(">LinkedIn</h2>", 1)[1].split("<section", 1)[0]
            x_card = page.html.split(">X</h2>", 1)[1].split("</section>", 1)[0]
            self.assertIn("Comes with the Facebook Page.", instagram)
            self.assertNotIn("/auth/", instagram)
            self.assertIn('href="/auth/youtube/start"', youtube)
            self.assertIn('href="/auth/linkedin/start"', linkedin)
            self.assertIn('href="/auth/x/start"', x_card)
            self.assertNotIn("disabled", youtube)
            self.assertNotIn("disabled", linkedin)
            self.assertNotIn("disabled", x_card)
            self.assertNotIn(">111<", page.html)
            self.assertNotIn('value="111"', page.html)
            self.assertNotIn("token-north", page.html)
            self.assertNotIn("token-plain", page.html)
            self.assertNotIn("<script>", page.html)
            try:
                server.bind_account_bar(
                    [{"id": 1, "page_name": "North", "ig_username": "north", "fb_user_id": "111", "fb_user_name": "Ada North"}],
                    1,
                )
                shell = server.page_shell("Connections", "<p>Hi</p>")
                self.assertIn('name="next" value="/connections"', shell)
            finally:
                server.clear_account_bar()

    def test_turning_a_page_on_puts_it_back_in_the_menu(self):
        plain = {"id": "page-plain", "name": "Plain", "access_token": "token-plain"}
        with isolated_app():
            db = server.connect_db()
            try:
                plain_id = server.save_connection(db, plain, "token-plain", None, fb_user_id="111", fb_user_name="Ada North")
                db.execute("UPDATE connection SET active = 0 WHERE id = ?", (plain_id,))
                server.state_set(db, "account_id", str(plain_id))
                db.commit()
            finally:
                db.close()
            turned = FakeHandler()
            server.Handler.handle_connection_action(turned, {"action": ["on"], "account_id": [str(plain_id)]})
            self.assertEqual(turned.location, "/connections")
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT active FROM connection WHERE id = ?", (plain_id,)).fetchone()["active"], 1)
                self.assertEqual(server.selected_account_id(db), plain_id)
                server.bind_account_bar(server.list_accounts(db), server.selected_account_id(db))
                menu = server.page_shell("Analytics", "<p>Hi</p>")
            finally:
                server.clear_account_bar()
                db.close()
        self.assertIn("Plain", menu)
        self.assertIn('action="/account"', menu)

    def test_open_stays_on_connections_and_a_bad_account_is_refused(self):
        north = {
            "id": "page-north",
            "name": "North",
            "access_token": "token-north",
            "instagram_business_account": {"id": "ig-north", "username": "north"},
        }
        south = {
            "id": "page-south",
            "name": "South",
            "access_token": "token-south",
            "instagram_business_account": {"id": "ig-south", "username": "south"},
        }
        with isolated_app():
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                south_id = server.save_connection(db, south, "token-south", None, fb_user_id="222", fb_user_name="Bea South")
            finally:
                db.close()
            opened = FakeHandler()
            server.Handler.handle_account(opened, {"account_id": [str(south_id)], "next": ["/connections"]})
            self.assertEqual(opened.location, "/connections")
            blocked = FakeHandler()
            server.Handler.handle_account(blocked, {"account_id": [str(south_id)], "next": ["/auth/meta/start"]})
            self.assertEqual(blocked.location, "/")
            missing = FakeHandler()
            server.Handler.handle_connection_action(missing, {"action": ["off"], "account_id": ["99"]})
            self.assertEqual(missing.status, 400)
            self.assertIn("not on this computer", missing.html)
            unknown = FakeHandler()
            server.Handler.handle_connection_action(unknown, {"action": ["hide"], "account_id": [str(south_id)]})
            self.assertEqual(unknown.status, 400)
            self.assertIn("not recognised", unknown.html)
            db = server.connect_db()
            try:
                self.assertEqual(server.state_get(db, "account_id"), str(south_id))
                self.assertEqual(db.execute("SELECT active FROM connection WHERE id = ?", (south_id,)).fetchone()["active"], 1)
            finally:
                db.close()

    def login_env(self, **overrides):
        cleaned = dict(server.ENV)
        for key in (
            "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI",
            "LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET", "LINKEDIN_REDIRECT_URI",
            "X_CLIENT_ID", "X_CLIENT_SECRET", "X_REDIRECT_URI",
        ):
            cleaned.pop(key, None)
        cleaned.update(overrides)
        return cleaned

    def test_youtube_linkedin_and_x_open_their_own_login(self):
        with isolated_app(), patch.dict(server.ENV, self.login_env(), clear=True):
            for path, key, redirect in (
                ("/auth/youtube/start", "GOOGLE_CLIENT_ID", "https://localhost:8000/auth/youtube/callback"),
                ("/auth/linkedin/start", "LINKEDIN_CLIENT_ID", "https://localhost:8000/auth/linkedin/callback"),
                ("/auth/x/start", "X_CLIENT_ID", "https://localhost:8000/auth/x/callback"),
            ):
                page = FakeHandler(path=path)
                server.Handler.do_GET(page)
                self.assertEqual(page.status, 200)
                self.assertIsNone(page.location)
                self.assertIn(key, page.html)
                self.assertIn(redirect, page.html)
                self.assertNotIn("accounts.google.com", page.html)
                self.assertNotIn("linkedin.com/oauth", page.html)
                self.assertNotIn("twitter.com", page.html)
        env = self.login_env(
            GOOGLE_CLIENT_ID="test-google-client",
            GOOGLE_CLIENT_SECRET="test-google-secret",
            LINKEDIN_CLIENT_ID="test-linkedin-client",
            LINKEDIN_CLIENT_SECRET="test-linkedin-secret",
            X_CLIENT_ID="test-x-client",
            X_CLIENT_SECRET="test-x-secret",
        )
        with isolated_app(), patch.dict(server.ENV, env, clear=True):
            youtube = FakeHandler(path="/auth/youtube/start")
            server.Handler.do_GET(youtube)
            self.assertEqual(youtube.status, 302)
            self.assertTrue(youtube.location.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
            self.assertIn("client_id=test-google-client", youtube.location)
            self.assertIn("youtube.readonly", youtube.location)
            self.assertIn("youtube.upload", youtube.location)
            self.assertIn("yt-analytics.readonly", youtube.location)
            self.assertIn("access_type=offline", youtube.location)
            self.assertNotIn("test-google-secret", youtube.location)
            self.assertTrue(any(value.startswith("yt_state=") for _key, value in youtube.extra_headers))
            linkedin = FakeHandler(path="/auth/linkedin/start")
            server.Handler.do_GET(linkedin)
            self.assertTrue(linkedin.location.startswith("https://www.linkedin.com/oauth/v2/authorization?"))
            self.assertIn("scope=openid+profile+email", linkedin.location)
            self.assertNotIn("test-linkedin-secret", linkedin.location)
            x_start = FakeHandler(path="/auth/x/start")
            server.Handler.do_GET(x_start)
            self.assertTrue(x_start.location.startswith("https://twitter.com/i/oauth2/authorize?"))
            self.assertIn("code_challenge_method=S256", x_start.location)
            self.assertIn("offline.access", x_start.location)
            self.assertNotIn("test-x-secret", x_start.location)
            verifier = next(value for _key, value in x_start.extra_headers if value.startswith("x_verifier="))
            verifier = verifier.split("=", 1)[1].split(";", 1)[0]
            self.assertNotIn(verifier, x_start.location)
            self.assertTrue(any(value.startswith("x_state=") for _key, value in x_start.extra_headers))
            mismatch = FakeHandler(cookie="yt_state=other")
            server.complete_youtube_login(mismatch, {"state": ["nope"], "code": ["abc"]})
            self.assertIn("did not match", mismatch.html)

    def test_youtube_login_saves_channels_and_leaves_meta_alone(self):
        north = {"id": "page-north", "name": "North", "access_token": "token-north", "instagram_business_account": {"id": "ig-north", "username": "north"}}
        channels = [
            {"id": "UCNORTH", "snippet": {"title": "North Channel", "customUrl": "@northchannel"}},
            {"id": "UCSOUTH", "snippet": {"title": "South Channel", "customUrl": "@southchannel"}},
        ]
        tokens = {"access": "ya-access"}

        def fake_form(url, fields, headers=None):
            self.assertNotIn("graph.facebook.com", url)
            if fields.get("grant_type") == "refresh_token":
                self.assertEqual(fields.get("refresh_token"), "ya-refresh")
                return {"access_token": "ya-renewed", "expires_in": 3600, "refresh_token": "ya-refresh-2"}
            self.assertEqual(fields.get("grant_type"), "authorization_code")
            return {"access_token": tokens["access"], "expires_in": 3600, "refresh_token": "ya-refresh"}

        def fake_get(url, token, params=None):
            if url.endswith("/userinfo"):
                return {"sub": "google-user-1", "name": "Ada Google"}
            if "youtube/v3/channels" in url:
                return {"items": channels}
            raise AssertionError(url)

        env = self.login_env(GOOGLE_CLIENT_ID="test-google-client", GOOGLE_CLIENT_SECRET="test-google-secret")
        with isolated_app(), patch.dict(server.ENV, env, clear=True):
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                db.execute(
                    "INSERT INTO pending_login (id, user_token, user_token_expires_at, pages_json, created_at) VALUES (1, 'pending-token', NULL, '[]', ?)",
                    (server.now_iso(),),
                )
                db.commit()
            finally:
                db.close()
            with patch("server.form_post", side_effect=fake_form), patch("server.bearer_get", side_effect=fake_get), patch("server.graph", side_effect=AssertionError("graph")):
                choose = FakeHandler(cookie="yt_state=same")
                server.complete_youtube_login(choose, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(choose.status, 200)
            self.assertIn('value="UCNORTH" checked', choose.html)
            self.assertIn('value="UCSOUTH" checked', choose.html)
            self.assertNotIn("ya-access", choose.html)
            self.assertNotIn("google-user-1", choose.html)
            saved = FakeHandler()
            server.complete_youtube_choice(saved, ["UCNORTH", "UCSOUTH"])
            self.assertEqual(saved.location, "/connections")
            db = server.connect_db()
            try:
                self.assertEqual(db.execute("SELECT user_token FROM pending_login WHERE id = 1").fetchone()["user_token"], "pending-token")
                rows = {row["page_id"]: row for row in db.execute("SELECT * FROM connection")}
                self.assertEqual(rows["page-north"]["user_token"], "token-north")
                self.assertEqual(rows["page-north"]["platform"], "facebook")
                self.assertEqual(rows["youtube:UCNORTH"]["user_token"], "ya-access")
                self.assertEqual(rows["youtube:UCNORTH"]["refresh_token"], "ya-refresh")
                self.assertEqual(rows["youtube:UCNORTH"]["active"], 1)
                self.assertEqual(rows["youtube:UCSOUTH"]["active"], 1)
                south_id = rows["youtube:UCSOUTH"]["id"]
                db.execute("UPDATE connection SET active = 0 WHERE id = ?", (south_id,))
                db.commit()
                self.assertEqual(server.selected_account_id(db), rows["page-north"]["id"])
            finally:
                db.close()
            tokens["access"] = "ya-access-2"
            with patch("server.form_post", side_effect=fake_form), patch("server.bearer_get", side_effect=fake_get), patch("server.graph", side_effect=AssertionError("graph")):
                again = FakeHandler(cookie="yt_state=same")
                server.complete_youtube_login(again, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(again.location, "/connections")
            db = server.connect_db()
            try:
                south = db.execute("SELECT active, user_token FROM connection WHERE page_id = 'youtube:UCSOUTH'").fetchone()
                north_channel = db.execute("SELECT user_token, active FROM connection WHERE page_id = 'youtube:UCNORTH'").fetchone()
                self.assertEqual(south["active"], 0)
                self.assertEqual(south["user_token"], "ya-access-2")
                self.assertEqual(north_channel["active"], 1)
                self.assertEqual(db.execute("SELECT user_token FROM connection WHERE page_id = 'page-north'").fetchone()["user_token"], "token-north")
                yt_id = db.execute("SELECT id FROM connection WHERE page_id = 'youtube:UCNORTH'").fetchone()["id"]
                server.state_set(db, "account_id", str(yt_id))
            finally:
                db.close()
            page = FakeHandler(path="/connections")
            server.Handler.do_GET(page)
            self.assertIn("North Channel", page.html)
            self.assertIn("@northchannel", page.html)
            self.assertNotIn("UCNORTH", page.html)
            self.assertNotIn("ya-access-2", page.html)
            self.assertNotIn("google-user-1", page.html)
            self.assertNotIn("Ada Google", page.html)
            facebook = page.html.split(">Facebook</h2>", 1)[1].split("<section", 1)[0]
            self.assertNotIn("North Channel", facebook)
            home = FakeHandler(path="/")
            server.Handler.do_GET(home)
            self.assertIn("not built yet", home.html)
            self.assertNotIn(">Refresh</button>", home.html)
            self.assertNotIn("ya-access-2", home.html)
            compose = FakeHandler(path="/compose")
            server.Handler.do_GET(compose)
            self.assertIn("not built yet", compose.html)
            self.assertNotIn('name="caption"', compose.html)
            plan = FakeHandler(path="/schedule")
            server.Handler.do_GET(plan)
            self.assertIn("not built yet", plan.html)
            self.assertNotIn("Prepare drafts", plan.html)
            db = server.connect_db()
            try:
                post_id = server.insert_post(db, "Hello", None, None, "", ["facebook"], server.now_iso(), status="draft", account_id=yt_id)
                db.execute(
                    "INSERT INTO delivery (post_id, network, status, updated_at) VALUES (?, 'facebook', 'publishing', ?)",
                    (post_id, server.now_iso()),
                )
                db.execute("UPDATE post SET status = 'publishing' WHERE id = ?", (post_id,))
                db.commit()
                with patch("server.form_post", side_effect=fake_form), patch("server.graph", side_effect=AssertionError("graph")):
                    server.publish_claimed(db, post_id)
                delivery = db.execute("SELECT status, error FROM delivery WHERE post_id = ?", (post_id,)).fetchone()
                self.assertEqual(delivery["status"], "failed")
                self.assertIn("not built yet", delivery["error"])
                self.assertNotIn("graph", delivery["error"])
                self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "failed")
                soon = (datetime.now(timezone.utc) + timedelta(minutes=2)).replace(microsecond=0).isoformat()
                db.execute(
                    "UPDATE connection SET user_token_expires_at = ?, active = 0 WHERE page_id = 'youtube:UCNORTH'",
                    (soon,),
                )
                db.commit()
                with patch("server.form_post", side_effect=fake_form), patch("server.graph", side_effect=AssertionError("graph")):
                    server.refresh_due_logins(db)
                renewed = db.execute("SELECT user_token, refresh_token, active FROM connection WHERE page_id = 'youtube:UCNORTH'").fetchone()
                self.assertEqual(renewed["user_token"], "ya-renewed")
                self.assertEqual(renewed["refresh_token"], "ya-refresh-2")
                self.assertEqual(renewed["active"], 0)
                self.assertEqual(db.execute("SELECT user_token FROM connection WHERE page_id = 'page-north'").fetchone()["user_token"], "token-north")
                lines = server.account_week_lines(db)
            finally:
                db.close()
        self.assertTrue(all("YouTube" not in item["label"] for item in lines))

    def test_linkedin_and_x_logins_save_one_account(self):
        north = {"id": "page-north", "name": "North", "access_token": "token-north"}

        def fake_form(url, fields, headers=None):
            if "linkedin.com" in url:
                self.assertEqual(fields.get("client_secret"), "test-linkedin-secret")
                return {"access_token": "li-access", "expires_in": 3600}
            self.assertIn("api.twitter.com", url)
            self.assertTrue(headers["Authorization"].startswith("Basic "))
            self.assertEqual(fields.get("code_verifier"), "verifier-value")
            self.assertNotIn("client_secret", fields)
            return {"access_token": "x-access", "expires_in": 7200, "refresh_token": "x-refresh"}

        def fake_get(url, token, params=None):
            if "userinfo" in url:
                return {"sub": "li-person-1", "name": "Lia Linked"}
            if url.endswith("/users/me"):
                return {"data": {"id": "99887766", "name": "Ex Person", "username": "experson"}}
            raise AssertionError(url)

        env = self.login_env(
            LINKEDIN_CLIENT_ID="test-linkedin-client",
            LINKEDIN_CLIENT_SECRET="test-linkedin-secret",
            X_CLIENT_ID="test-x-client",
            X_CLIENT_SECRET="test-x-secret",
        )
        with isolated_app(), patch.dict(server.ENV, env, clear=True):
            db = server.connect_db()
            try:
                server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                db.execute(
                    "INSERT INTO pending_login (id, user_token, user_token_expires_at, pages_json, created_at) VALUES (1, 'pending-token', NULL, '[]', ?)",
                    (server.now_iso(),),
                )
                db.commit()
            finally:
                db.close()
            with patch("server.form_post", side_effect=fake_form), patch("server.bearer_get", side_effect=fake_get), patch("server.graph", side_effect=AssertionError("graph")):
                linkedin = FakeHandler(cookie="li_state=same")
                server.complete_linkedin_login(linkedin, {"state": ["same"], "code": ["abc"]})
                x_login = FakeHandler(cookie="x_state=same; x_verifier=verifier-value")
                server.complete_x_login(x_login, {"state": ["same"], "code": ["abc"]})
            self.assertEqual(linkedin.location, "/connections")
            self.assertEqual(x_login.location, "/connections")
            page = FakeHandler(path="/connections")
            server.Handler.do_GET(page)
            self.assertIn("Lia Linked", page.html)
            self.assertIn("@experson", page.html)
            self.assertIn("Add a LinkedIn account", page.html)
            self.assertIn("Add an X account", page.html)
            self.assertNotIn("li-access", page.html)
            self.assertNotIn("x-access", page.html)
            self.assertNotIn("99887766", page.html)
            self.assertNotIn("li-person-1", page.html)
            db = server.connect_db()
            try:
                linked = db.execute("SELECT * FROM connection WHERE page_id = 'linkedin:li-person-1'").fetchone()
                ex = db.execute("SELECT * FROM connection WHERE page_id = 'x:99887766'").fetchone()
                self.assertEqual(linked["page_name"], "Lia Linked")
                self.assertEqual(linked["platform"], "linkedin")
                self.assertEqual(ex["ig_username"], "experson")
                self.assertEqual(ex["refresh_token"], "x-refresh")
                self.assertEqual(db.execute("SELECT user_token FROM connection WHERE page_id = 'page-north'").fetchone()["user_token"], "token-north")
                self.assertEqual(db.execute("SELECT user_token FROM pending_login").fetchone()["user_token"], "pending-token")
                server.bind_account_bar(server.list_accounts(db), server.selected_account_id(db))
                menu = server.page_shell("Analytics", "<p>Hi</p>")
            finally:
                server.clear_account_bar()
                db.close()
        self.assertNotIn("Lia Linked · LinkedIn", menu)
        self.assertNotIn("@experson · X", menu)
        self.assertIn(">North</option>", menu)
        self.assertNotIn("99887766", menu)

    def test_a_creator_shares_analytics_and_planning_across_networks(self):
        north_page = {"platform": "facebook", "ig_username": "North", "id": 1, "active": 1}
        north_channel = {"platform": "youtube", "ig_username": "@north", "id": 2, "active": 1, "page_name": "North Channel"}
        self.assertEqual(server.matching_creator([north_page, north_channel], north_channel)["id"], 1)
        self.assertEqual(server.creator_channel([north_page, north_channel], north_page)["id"], 2)
        self.assertIsNone(server.matching_creator(
            [north_page],
            {"platform": "youtube", "ig_username": "@northchannel", "id": 3},
        ))
        self.assertIsNone(server.creator_channel(
            [north_page, {"platform": "youtube", "ig_username": "north", "id": 9, "active": 0}],
            north_page,
        ))

        north = {
            "id": "page-north",
            "name": "North",
            "access_token": "token-north",
            "instagram_business_account": {"id": "ig-north", "username": "north"},
        }
        south = {
            "id": "page-south",
            "name": "South",
            "access_token": "token-south",
            "instagram_business_account": {"id": "ig-south", "username": "south"},
        }
        with isolated_app():
            db = server.connect_db()
            try:
                north_id = server.save_connection(db, north, "token-north", None, fb_user_id="111", fb_user_name="Ada North")
                south_id = server.save_connection(db, south, "token-south", None, fb_user_id="222", fb_user_name="Bea South")
                channel_id = server.save_external_login(
                    db, "youtube", "UCNORTH", "North Channel", "north", "ya-access", None,
                )
                server.save_external_login(
                    db, "youtube", "UCORPHAN", "Orphan Channel", "orphan", "ya-orphan", None,
                )
                server.write_setting(db, "slots", "10:00,18:00", north_id)
                later = (datetime.now(timezone.utc) + timedelta(days=4)).replace(minute=0, second=0, microsecond=0)
                face_id = server.insert_post(
                    db, "Face only", None, "video", None, ["facebook"], later.isoformat(),
                    status="queued", account_id=north_id,
                )
                gram_id = server.insert_post(
                    db, "Gram only", None, "video", None, ["instagram"], (later + timedelta(hours=2)).isoformat(),
                    status="queued", account_id=north_id,
                )
                server.insert_post(
                    db, "Shared reel", None, "video", None, ["facebook", "instagram"],
                    (later + timedelta(hours=4)).isoformat(), status="queued", account_id=north_id,
                )
                server.insert_post(
                    db, "Face draft", None, "video", None, ["facebook"], (later + timedelta(hours=6)).isoformat(),
                    status="draft", account_id=north_id,
                )
                server.insert_post(
                    db, "Gram draft", None, "video", None, ["instagram"], (later + timedelta(hours=8)).isoformat(),
                    status="draft", account_id=north_id,
                )
                payload = {
                    "instagram": {
                        "followers": 12,
                        "views": 4,
                        "interactions": 2,
                        "posts": [{
                            "caption": "Gram tile",
                            "likes": 6,
                            "comments": 1,
                            "when": "21 Oct 2026, 18:00 IST",
                        }],
                    },
                    "facebook": {
                        "followers": 9,
                        "views": 3,
                        "interactions": 1,
                        "posts": [{
                            "caption": "Face tile",
                            "likes": 2,
                            "comments": 0,
                            "when": "20 Oct 2026, 10:00 IST",
                        }],
                    },
                    "errors": [],
                }
                db.execute(
                    "INSERT INTO metric_snapshot (id, payload_json, fetched_at) VALUES (?, ?, ?)",
                    (north_id, json.dumps(payload), "2026-10-21T00:00:00+00:00"),
                )
                for fetched_at, network, followers, views in (
                    ("2026-10-14T00:00:00+00:00", "instagram", 10, 5),
                    ("2026-10-21T00:00:00+00:00", "instagram", 18, 9),
                    ("2026-10-14T00:00:00+00:00", "facebook", 4, 1),
                    ("2026-10-21T00:00:00+00:00", "facebook", 8, 2),
                ):
                    db.execute(
                        "INSERT INTO metric_point (fetched_at, network, followers, views, account_id) VALUES (?, ?, ?, ?, ?)",
                        (fetched_at, network, followers, views, north_id),
                    )
                db.commit()
            finally:
                db.close()

            def menu_of(html):
                return html.split('aria-label="Account"', 1)[1].split("</select>", 1)[0]

            home = FakeHandler(path="/?network=all")
            server.Handler.do_GET(home)
            self.assertEqual(home.status, 200)
            self.assertIn('class="network-strip"', home.html)
            self.assertIn('class="on" href="/insights?network=all"', home.html)
            self.assertIn('href="/insights?network=threads"', home.html)
            self.assertIn("North Channel. YouTube numbers are not loaded yet.", home.html)
            self.assertIn("YouTube subscribers", home.html)
            self.assertIn(">Refresh</button>", home.html)
            self.assertIn("Send thank-you replies", home.html)
            self.assertIn("Gram tile", home.html)
            self.assertIn("Face tile", home.html)
            self.assertIn("One line for each network with a history.", home.html)
            self.assertIn('stroke="#16181d"', home.html)
            self.assertIn('stroke="#1877f2"', home.html)
            self.assertIn("Instagram 10 to 18", home.html)
            self.assertIn("Facebook 4 to 8", home.html)
            self.assertNotIn("Views 5 to 9", home.html)
            self.assertNotIn("Orphan Channel", home.html)
            self.assertNotIn("Threads is not connected yet.", home.html)
            menu = menu_of(home.html)
            self.assertNotIn("YouTube", menu)
            self.assertNotIn("North Channel", menu)
            self.assertIn("North · @north", menu)
            plan = FakeHandler(path="/schedule?view=month")
            server.Handler.do_GET(plan)
            self.assertIn('href="/schedule?view=month"', plan.html)
            self.assertIn(">All</a>", plan.html)
            self.assertIn(">Facebook</span></a>", plan.html)
            self.assertIn(">Instagram</span></a>", plan.html)
            self.assertIn("Face only", plan.html)
            self.assertIn("Gram only", plan.html)
            self.assertIn("Shared reel", plan.html)
            studio = FakeHandler(path="/studio")
            server.Handler.do_GET(studio)
            self.assertIn("Save folder", studio.html)
            self.assertIn("Save slots", studio.html)
            self.assertIn("Face draft", studio.html)
            self.assertIn("Gram draft", studio.html)

            switched = FakeHandler()
            server.Handler.handle_account(switched, {"account_id": [str(south_id)], "next": ["/"]})
            south_home = FakeHandler(path="/")
            server.Handler.do_GET(south_home)
            self.assertNotIn("North Channel", south_home.html)
            self.assertNotIn("YouTube numbers are not loaded yet.", south_home.html)
            self.assertNotIn("Orphan Channel", south_home.html)
            self.assertIn("North · @north", menu_of(south_home.html))
            server.Handler.handle_account(FakeHandler(), {"account_id": [str(north_id)], "next": ["/"]})

            youtube = FakeHandler(path="/?network=youtube")
            server.Handler.do_GET(youtube)
            self.assertIn("North Channel · @north", youtube.html)
            self.assertIn("YouTube numbers are not loaded yet.", youtube.html)
            self.assertNotIn("Send thank-you replies", youtube.html)
            self.assertIn(">Refresh</button>", youtube.html)
            self.assertIn('name="network" value="youtube"', youtube.html)
            self.assertNotIn("Gram tile", youtube.html)
            threads = FakeHandler(path="/?network=threads")
            server.Handler.do_GET(threads)
            self.assertIn("Threads is not connected yet.", threads.html)
            self.assertNotIn("Send thank-you replies", threads.html)
            self.assertNotIn(">Refresh</button>", threads.html)
            instagram = FakeHandler(path="/?network=instagram")
            server.Handler.do_GET(instagram)
            self.assertIn("Gram tile", instagram.html)
            self.assertNotIn("Better recent Instagram times", instagram.html)
            self.assertNotIn("Face tile", instagram.html)
            self.assertNotIn("YouTube numbers are not loaded yet.", instagram.html)
            facebook = FakeHandler(path="/?network=facebook")
            server.Handler.do_GET(facebook)
            self.assertIn("Face tile", facebook.html)
            self.assertNotIn("Gram tile", facebook.html)
            self.assertNotIn("Better recent Instagram times", facebook.html)

            ig_plan = FakeHandler(path="/schedule?view=month&network=instagram")
            server.Handler.do_GET(ig_plan)
            self.assertIn("Gram only", ig_plan.html)
            self.assertIn("Shared reel", ig_plan.html)
            self.assertNotIn("Face only", ig_plan.html)
            self.assertIn('href="/schedule?view=month&network=instagram"', ig_plan.html)
            fb_plan = FakeHandler(path="/schedule?view=month&network=facebook")
            server.Handler.do_GET(fb_plan)
            self.assertIn("Face only", fb_plan.html)
            self.assertIn("Shared reel", fb_plan.html)
            self.assertNotIn("Gram only", fb_plan.html)
            yt_plan = FakeHandler(path="/schedule?view=month&network=youtube")
            server.Handler.do_GET(yt_plan)
            self.assertNotIn("Scheduling a YouTube video is not available yet.", yt_plan.html)
            self.assertIn(">YouTube</span></a>", yt_plan.html)
            self.assertNotIn(">Reel Studio</a>", yt_plan.html)
            youtube_prepare = server.render_prepare_tools("", None, has_youtube=True)
            self.assertIn('name="prepare_youtube" value="1"', youtube_prepare)
            self.assertNotIn('name="prepare_youtube" value="1" checked', youtube_prepare)
            self.assertNotIn("Face only", yt_plan.html)
            self.assertNotIn("Gram only", yt_plan.html)
            self.assertNotIn('href="/compose?day=', yt_plan.html)
            th_plan = FakeHandler(path="/schedule?network=threads")
            server.Handler.do_GET(th_plan)
            self.assertIn("Scheduling a Threads post is not available yet.", th_plan.html)
            self.assertNotIn("Prepare drafts", th_plan.html)
            self.assertNotIn('href="/compose?day=', th_plan.html)

            kept_slots = FakeHandler()
            server.Handler.handle_planner_settings(
                kept_slots, {"action": ["slots"], "slots": ["09:00"], "network": ["youtube"]},
            )
            self.assertIn("network=youtube", kept_slots.location)
            quiet = FakeHandler()
            with patch("server.start_prepare", side_effect=AssertionError("prepare")):
                server.Handler.handle_planner_settings(
                    quiet, {"action": ["slots"], "slots": ["11:00"], "network": ["threads"]},
                )
                server.Handler.handle_planner_settings(
                    quiet, {"action": ["prepare"], "network": ["threads"]},
                )
            self.assertIn("network=threads", quiet.location)
            blocked = FakeHandler()
            with patch("server.start_prepare", side_effect=AssertionError("prepare")):
                server.Handler.handle_planner_settings(
                    blocked, {"action": ["prepare"], "network": ["youtube"]},
                )
            self.assertIn("network=youtube", blocked.location)
            started = FakeHandler()
            with patch("server.start_prepare", return_value=True) as prepared:
                server.Handler.handle_planner_settings(
                    started, {"action": ["prepare"], "prepare_youtube": ["1"], "network": ["youtube"]},
                )
            self.assertTrue(prepared.called)
            self.assertIn("network=youtube", started.location)
            move_day = (datetime.now(server.IST) + timedelta(days=6)).date().isoformat()
            moved = FakeHandler()
            with patch.object(server.WAKE, "set") as woken:
                server.Handler.handle_planner_settings(
                    moved,
                    {"action": ["move"], "post_id": [str(gram_id)], "day": [move_day], "network": ["instagram"]},
                )
                woken.assert_not_called()
            self.assertIn("network=instagram", moved.location)
            db = server.connect_db()
            try:
                self.assertEqual(server.read_setting(db, "slots", north_id), "09:00")
                self.assertEqual(server.read_setting(db, "prepare_networks", north_id), "youtube")
                self.assertEqual(
                    server.read_setting(db, "planner_notice", north_id),
                    "Choose Facebook, Instagram, or YouTube.",
                )
                server.state_set(db, "account_id", str(channel_id))
            finally:
                db.close()

            connections = FakeHandler(path="/connections")
            server.Handler.do_GET(connections)
            self.assertEqual(connections.status, 200)
            self.assertIsNone(connections.location)
            self.assertNotIn('class="network-strip"', connections.html)
            self.assertNotIn("Threads", connections.html)
            self.assertIn(f'value="{north_id}" selected', connections.html)
            db = server.connect_db()
            try:
                self.assertEqual(server.selected_account_id(db), channel_id)
            finally:
                db.close()
            adopted = FakeHandler(path=f"/schedule?post={face_id}&view=month")
            server.Handler.do_GET(adopted)
            self.assertEqual(adopted.status, 302)
            self.assertEqual(adopted.location, f"/schedule?post={face_id}&view=month&network=youtube")
            db = server.connect_db()
            try:
                self.assertEqual(server.selected_account_id(db), north_id)
                server.state_set(db, "account_id", str(channel_id))
            finally:
                db.close()
            explicit = FakeHandler(path="/?network=all")
            server.Handler.do_GET(explicit)
            self.assertEqual(explicit.status, 302)
            self.assertEqual(explicit.location, "/?network=all")
            db = server.connect_db()
            try:
                self.assertEqual(server.selected_account_id(db), north_id)
                server.state_set(db, "account_id", str(channel_id))
            finally:
                db.close()
            opened = FakeHandler(path="/")
            server.Handler.do_GET(opened)
            self.assertEqual(opened.status, 302)
            self.assertEqual(opened.location, "/?network=youtube")
            landed = FakeHandler(path="/?network=youtube")
            server.Handler.do_GET(landed)
            self.assertEqual(landed.status, 200)
            self.assertIn("North Channel · @north", landed.html)
            self.assertIn(f'value="{north_id}" selected', landed.html)
            db = server.connect_db()
            try:
                self.assertEqual(server.selected_account_id(db), north_id)
                linked_id = server.save_external_login(
                    db, "linkedin", "li-person-9", "Lia Linked", "", "li-access", None,
                )
                server.state_set(db, "account_id", str(linked_id))
            finally:
                db.close()
            wall = FakeHandler(path="/")
            with patch("server.fetch_analytics", side_effect=AssertionError("fetch")):
                server.Handler.do_GET(wall)
                refresh = FakeHandler()
                server.Handler.handle_refresh(refresh, {})
            self.assertIn("not built yet", wall.html)
            self.assertNotIn('class="network-strip"', wall.html)
            self.assertEqual(refresh.location, "/insights")

    def test_refresh_loads_youtube_subscribers_views_and_recent_videos(self):
        north = {
            "id": "page-north",
            "name": "North",
            "access_token": "token-north",
            "instagram_business_account": {"id": "ig-north", "username": "north"},
        }
        calls = []

        def fake_get(url, token, params=None):
            calls.append((url, token, dict(params or {})))
            self.assertEqual(token, "ya-access")
            self.assertNotIn("mine", params or {})
            if url.endswith("/channels"):
                self.assertEqual(params["id"], "UCNORTH")
                self.assertIn("statistics", params["part"])
                return {
                    "items": [{
                        "id": "UCNORTH",
                        "statistics": {
                            "subscriberCount": "4321",
                            "viewCount": "987654",
                            "videoCount": "17",
                            "hiddenSubscriberCount": True,
                        },
                        "contentDetails": {"relatedPlaylists": {"uploads": "UUNORTH"}},
                    }],
                }
            if url.endswith("/playlistItems"):
                self.assertEqual(params["playlistId"], "UUNORTH")
                self.assertEqual(params["maxResults"], "6")
                return {"items": [{"contentDetails": {"videoId": "abcdefghijk"}, "snippet": {"title": "North reel"}}]}
            if url.endswith("/videos"):
                self.assertEqual(params["id"], "abcdefghijk")
                return {
                    "items": [{
                        "id": "abcdefghijk",
                        "snippet": {
                            "title": "North reel",
                            "publishedAt": "2026-10-02T12:00:00+00:00",
                            "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}},
                        },
                        "statistics": {"viewCount": "15", "likeCount": "3", "commentCount": "1"},
                    }],
                }
            if "youtubeanalytics.googleapis.com" in url:
                self.assertEqual(params["ids"], "channel==UCNORTH")
                start, end = server.youtube_report_dates()
                self.assertEqual(params["startDate"], start)
                self.assertEqual(params["endDate"], end)
                if params.get("dimensions") == "video":
                    self.assertEqual(params["filters"], "video==abcdefghijk")
                    return {"rows": [["abcdefghijk", 9, 1.5, 12, 2, 1]]}
                return {"rows": [[40, 3, 8]]}
            raise AssertionError(url)

        def fetch(_account):
            return {"facebook": {"followers": 4, "views": 3, "errors": []}, "instagram": {"followers": 8, "views": 2, "errors": []}, "errors": []}

        with isolated_app():
            db = server.connect_db()
            try:
                north_id = server.save_connection(db, north, "token-north", None)
                server.save_external_login(db, "youtube", "UCNORTH", "North Channel", "north", "ya-access", None)
            finally:
                db.close()
            refreshed = FakeHandler()
            with patch("server.fetch_analytics", side_effect=fetch), patch("server.bearer_get", side_effect=fake_get), patch(
                "server.refresh_delivery_counts"
            ), patch("server.graph", side_effect=AssertionError("graph")), patch(
                "server.cache_picture", return_value="0123456789abcdef0123.jpg",
            ) as cached:
                server.Handler.handle_refresh(refreshed, {"network": ["youtube"]})
            self.assertEqual(refreshed.location, "/insights?network=youtube")
            self.assertEqual(len(calls), 5)
            self.assertEqual(cached.call_args.args[1], "youtube:abcdefghijk")
            self.assertTrue(str(cached.call_args.args[0]).startswith("https://i.ytimg.com/"))
            db = server.connect_db()
            try:
                stored = json.loads(db.execute("SELECT payload_json, fetched_at FROM metric_snapshot WHERE id = ?", (north_id,)).fetchone()["payload_json"])
                fetched_at = db.execute("SELECT fetched_at FROM metric_snapshot WHERE id = ?", (north_id,)).fetchone()["fetched_at"]
                prior = (server.parse_iso(fetched_at) - timedelta(days=8)).isoformat()
                db.execute(
                    "INSERT INTO metric_point (fetched_at, network, followers, views, account_id) VALUES (?, ?, ?, ?, ?)",
                    (prior, "youtube", 4000, 900000, north_id),
                )
                point = db.execute(
                    "SELECT followers, views FROM metric_point WHERE account_id = ? AND network = 'youtube' AND fetched_at != ? ",
                    (north_id, prior),
                ).fetchone()
                db.commit()
            finally:
                db.close()
            self.assertEqual(stored["facebook"]["followers"], 4)
            self.assertEqual(stored["youtube"]["followers"], 4321)
            self.assertEqual(stored["youtube"]["views"], 987654)
            self.assertEqual(stored["youtube"]["posts"][0]["caption"], "North reel")
            self.assertEqual(point["followers"], 4321)
            self.assertEqual(point["views"], 987654)
            youtube = FakeHandler(path="/?network=youtube")
            server.Handler.do_GET(youtube)
            self.assertIn("North Channel · @north", youtube.html)
            self.assertIn("<span>Subscribers</span><strong>4,321</strong>", youtube.html)
            self.assertIn("<span>Channel views</span><strong>987,654</strong>", youtube.html)
            self.assertIn("<span>Videos</span><strong>17</strong>", youtube.html)
            self.assertIn("Channel views are the lifetime total, not the last 30 days.", youtube.html)
            self.assertIn("YouTube hides this subscriber count on the public channel.", youtube.html)
            self.assertIn("Best recent", youtube.html)
            self.assertNotIn("Recent videos", youtube.html)
            self.assertIn("North reel", youtube.html)
            self.assertIn('src="/thumbs/0123456789abcdef0123.jpg"', youtube.html)
            self.assertIn("<span>Views, 30 days</span><strong>40</strong>", youtube.html)
            self.assertIn("<span>Avg watch</span><strong>12s</strong>", youtube.html)
            self.assertIn("<span>Watch time</span><strong>1m 30s</strong>", youtube.html)
            self.assertIn("<span>Shares</span><strong>2</strong>", youtube.html)
            self.assertIn("<span>Follows</span><strong>1</strong>", youtube.html)
            self.assertIn("https://www.youtube.com/watch?v=abcdefghijk", youtube.html)
            self.assertIn("+321 vs last week", youtube.html)
            self.assertIn("Subscribers at each save.", youtube.html)
            self.assertNotIn("YouTube numbers are not loaded yet.", youtube.html)
            self.assertNotIn("Send thank-you replies", youtube.html)
            self.assertNotIn("UCNORTH", youtube.html)
            self.assertNotIn("UUNORTH", youtube.html)
            self.assertNotIn("ya-access", youtube.html)
            self.assertNotIn("Last 30 days", youtube.html)
            home = FakeHandler(path="/?network=all")
            server.Handler.do_GET(home)
            self.assertIn("<span>YouTube subscribers</span><strong>4,321</strong>", home.html)
            self.assertIn("+321 vs last week", home.html)
            self.assertNotIn("987,654", home.html)
            self.assertNotIn("Channel views", home.html)
            self.assertNotIn("North reel", home.html)
            self.assertNotIn("Views, 30 days", home.html)
            self.assertNotIn("YouTube numbers are not loaded yet.", home.html)
            self.assertNotIn('stroke="#ff0033"', home.html)

            def analytics_refused(url, token, params=None):
                if "youtubeanalytics.googleapis.com" in url:
                    raise RuntimeError("Request had insufficient authentication scopes.")
                return fake_get(url, token, params)

            noted = FakeHandler()
            with patch("server.fetch_analytics", side_effect=fetch), patch("server.bearer_get", side_effect=analytics_refused), patch(
                "server.refresh_delivery_counts"
            ), patch("server.graph", side_effect=AssertionError("graph")), patch(
                "server.cache_picture", return_value="0123456789abcdef0123.jpg",
            ):
                server.Handler.handle_refresh(noted, {"network": ["youtube"]})
            db = server.connect_db()
            try:
                noted_payload = json.loads(
                    db.execute("SELECT payload_json FROM metric_snapshot WHERE id = ?", (north_id,)).fetchone()["payload_json"]
                )
            finally:
                db.close()
            self.assertEqual(noted_payload["youtube"]["followers"], 4321)
            self.assertEqual(noted_payload["youtube"]["analytics_note"], "Reconnect YouTube to load watch time.")
            self.assertEqual(noted_payload["youtube"]["errors"], [])
            noted_page = FakeHandler(path="/?network=youtube")
            server.Handler.do_GET(noted_page)
            self.assertIn("<span>Subscribers</span><strong>4,321</strong>", noted_page.html)
            self.assertIn("Reconnect YouTube to load watch time.", noted_page.html)
            self.assertNotIn("allow View your YouTube account", noted_page.html)
            raw_api = (
                "YouTube Analytics API has not been used in project 123 before or it is disabled. "
                "Enable it by visiting https://console.developers.google.com/apis/api/youtubeanalytics.googleapis.com/ then retry."
            )
            self.assertEqual(
                server.youtube_public_error(raw_api, "analytics"),
                "Turn on the YouTube Analytics API, then refresh.",
            )
            self.assertNotIn("123", server.youtube_public_error(raw_api, "analytics"))

            def refused(_url, _token, _params=None):
                raise RuntimeError("Request had insufficient authentication scopes.")

            failed = FakeHandler()
            with patch("server.fetch_analytics", side_effect=fetch), patch("server.bearer_get", side_effect=refused), patch(
                "server.refresh_delivery_counts"
            ), patch("server.graph", side_effect=AssertionError("graph")):
                server.Handler.handle_refresh(failed, {"network": ["youtube"]})
            self.assertEqual(failed.location, "/insights?network=youtube")
            db = server.connect_db()
            try:
                again = json.loads(db.execute("SELECT payload_json FROM metric_snapshot WHERE id = ?", (north_id,)).fetchone()["payload_json"])
            finally:
                db.close()
            self.assertEqual(again["facebook"]["followers"], 4)
            self.assertEqual(again["youtube"]["errors"], ["Reconnect YouTube and allow View your YouTube account."])
            broken = FakeHandler(path="/?network=youtube")
            server.Handler.do_GET(broken)
            self.assertIn("Reconnect YouTube and allow View your YouTube account.", broken.html)
            self.assertNotIn("insufficient authentication scopes", broken.html)
            self.assertNotIn("4,321", broken.html)
            self.assertNotIn("ya-access", broken.html)

    def test_a_youtube_video_uploads_when_it_is_due(self):
        db = memory_db()
        page = {
            "id": "page-north",
            "name": "North",
            "access_token": "token-north",
            "instagram_business_account": {"id": "ig-north", "username": "north"},
        }
        plain = {"id": "page-plain", "name": "Plain", "access_token": "token-plain"}
        north_id = server.save_connection(db, page, "token-north", None)
        plain_id = server.save_connection(db, plain, "token-plain", None)
        server.save_external_login(db, "youtube", "UCNORTH", "North Channel", "north", "ya-access", None)
        self.assertEqual(server.stored_prepare_networks(db, north_id, True, True), ["facebook", "instagram"])
        picks = server.render_prepare_tools("", None, has_youtube=True)
        self.assertIn('name="prepare_youtube" value="1"', picks)
        self.assertNotIn('name="prepare_youtube" value="1" checked', picks)
        self.assertIn("YouTube uploads the video when its time arrives.", picks)
        self.assertNotIn('value="0"', picks)
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        video = b"0123456789abcdef0123456789abcdef"
        calls = []

        def exchange(request, timeout=120):
            calls.append(request.get_method())
            if request.get_method() == "POST":
                self.assertIn("uploadType=resumable", request.full_url)
                self.assertNotIn("ya-access", request.full_url)
                self.assertEqual(request.get_header("Authorization"), "Bearer ya-access")
                self.assertEqual(request.get_header("X-upload-content-type"), "video/mp4")
                self.assertEqual(request.get_header("X-upload-content-length"), str(len(video)))
                body = json.loads(request.data.decode())
                self.assertEqual(body["snippet"]["title"], "Hook line")
                self.assertEqual(body["snippet"]["description"], "Caption line")
                self.assertEqual(body["snippet"]["tags"], ["one", "two"])
                self.assertEqual(body["snippet"]["categoryId"], "22")
                self.assertEqual(body["status"]["privacyStatus"], "public")
                self.assertIs(body["status"]["selfDeclaredMadeForKids"], False)
                return 200, {"location": "https://upload.example/put"}, b""
            self.assertEqual(request.full_url, "https://upload.example/put")
            self.assertEqual(request.get_header("Content-length"), str(len(video)))
            self.assertEqual(request.data.read(), video)
            return 200, {}, json.dumps({"id": "abcdefghijk"}).encode()

        with temp_media() as media:
            (media / "abcdabcdabcdabcd.mp4").write_bytes(video)
            (media / "bbbbbbbbbbbbbbbb.mp4").write_bytes(b"short")
            post_id = server.insert_post(
                db, "Caption line", "abcdabcdabcdabcd.mp4", "video", None, ["youtube"], past,
                status="queued", hook="Hook line", tags="one, two", account_id=north_id,
            )
            with patch("server.open_exchange", side_effect=exchange):
                server.publish_claimed(db, post_id)
            self.assertEqual(calls, ["POST", "PUT"])
            self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "published")
            delivery = db.execute(
                "SELECT status, remote_id FROM delivery WHERE post_id = ? AND network = 'youtube'",
                (post_id,),
            ).fetchone()
            self.assertEqual(delivery["status"], "published")
            self.assertEqual(delivery["remote_id"], "abcdefghijk")
            with patch("server.open_exchange", side_effect=AssertionError("again")):
                server.publish_claimed(db, post_id)
            db.execute("UPDATE post SET status = 'queued' WHERE id = ?", (post_id,))
            db.execute(
                "UPDATE delivery SET status = 'queued' WHERE post_id = ? AND network = 'youtube'",
                (post_id,),
            )
            db.commit()
            with patch("server.open_exchange", side_effect=AssertionError("again")):
                server.publish_claimed(db, post_id)
            self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"], "published")

            missing = server.insert_post(
                db, "Gone", "eeeeeeeeeeeeeeee.mp4", "video", None, ["youtube"], past,
                status="queued", account_id=north_id,
            )
            with patch("server.open_exchange", side_effect=AssertionError("upload")):
                server.publish_claimed(db, missing)
            failed = db.execute(
                "SELECT status, error FROM delivery WHERE post_id = ? AND network = 'youtube'",
                (missing,),
            ).fetchone()
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error"], "YouTube needs the video file.")
            self.assertEqual(db.execute("SELECT status FROM post WHERE id = ?", (missing,)).fetchone()["status"], "failed")

            empty = server.insert_post(
                db, "Empty", "bbbbbbbbbbbbbbbb.mp4", "video", None, ["youtube"], past,
                status="queued", account_id=north_id,
            )
            with patch("server.open_exchange", side_effect=AssertionError("upload")):
                server.publish_claimed(db, empty)
            empty_row = db.execute(
                "SELECT error FROM delivery WHERE post_id = ? AND network = 'youtube'",
                (empty,),
            ).fetchone()
            self.assertEqual(empty_row["error"], "That video is empty or larger than 100 MB.")

            refused_id = server.insert_post(
                db, "Scope", "abcdabcdabcdabcd.mp4", "video", None, ["youtube"], past,
                status="queued", account_id=north_id,
            )

            def scope_refused(request, timeout=120):
                self.assertEqual(request.get_method(), "POST")
                return 403, {}, b'{"error":{"message":"Request had insufficient authentication scopes."}}'

            with patch("server.open_exchange", side_effect=scope_refused):
                server.publish_claimed(db, refused_id)
            scope_row = db.execute(
                "SELECT error FROM delivery WHERE post_id = ? AND network = 'youtube'",
                (refused_id,),
            ).fetchone()
            self.assertEqual(scope_row["error"], "Reconnect YouTube and allow uploading videos.")
            self.assertNotIn("ya-access", scope_row["error"])

            lonely = server.insert_post(
                db, "No channel", "abcdabcdabcdabcd.mp4", "video", None, ["youtube"], past,
                status="queued", account_id=plain_id,
            )
            with patch("server.open_exchange", side_effect=AssertionError("upload")):
                server.publish_claimed(db, lonely)
            lonely_row = db.execute(
                "SELECT error FROM delivery WHERE post_id = ? AND network = 'youtube'",
                (lonely,),
            ).fetchone()
            self.assertEqual(lonely_row["error"], "YouTube is not connected yet.")

        mixed = server.insert_post(
            db, "Both", None, "video", None, ["facebook", "youtube"], past,
            status="queued", account_id=north_id,
        )
        server.mark_delivery(db, mixed, "facebook", "published", remote_id="fb1")
        server.mark_delivery(db, mixed, "youtube", "failed", error="YouTube did not confirm the upload.")
        self.assertEqual(server.sync_post_status(db, mixed), "failed")
        self.assertTrue(server.retry_post(db, mixed))
        again = {
            row["network"]: row["status"]
            for row in db.execute("SELECT network, status FROM delivery WHERE post_id = ?", (mixed,))
        }
        self.assertEqual(again["facebook"], "published")
        self.assertEqual(again["youtube"], "queued")

        draft = server.insert_post(
            db, "Later", None, "video", None, ["youtube"], future, status="draft", account_id=north_id,
        )
        blank = server.insert_post(
            db, "None", None, "video", None, [], future, status="draft", account_id=north_id,
        )
        queued_ids, skipped = server.queue_drafts(db, [draft, blank], account_id=north_id)
        self.assertEqual(queued_ids, [draft])
        self.assertEqual(skipped[0]["error"], "Choose Facebook, Instagram, or YouTube.")
        networks = db.execute(
            "SELECT network FROM delivery WHERE post_id = ?",
            (draft,),
        ).fetchall()
        self.assertEqual([item["network"] for item in networks], ["youtube"])

    def test_a_transient_youtube_renewal_is_tried_again(self):
        db = memory_db()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        past = (now - timedelta(hours=1)).isoformat()
        server.save_external_login(db, "youtube", "UCNORTH", "North Channel", "north", "ya-old", past, "ya-refresh")

        def current():
            return db.execute("SELECT * FROM connection WHERE page_id = 'youtube:UCNORTH'").fetchone()

        calls = []

        def boom(_platform, refresh):
            calls.append(refresh)
            raise RuntimeError("[Errno -3] Temporary failure in name resolution")

        with patch("server.refresh_login_token", side_effect=boom):
            notice = server.maybe_refresh_external(db, current(), now=now)
            server.maybe_refresh_external(db, current(), now=now + timedelta(seconds=30))
        self.assertEqual(calls, ["ya-refresh"])
        self.assertIn("Could not renew the YouTube login: [Errno -3] Temporary failure in name resolution.", notice)
        self.assertIn(". It expired ", notice)
        self.assertIn("name resolution", server.state_get(db, server.external_notice_key(current())))
        scheduled = server.parse_iso(current()["next_refresh_at"])
        self.assertIsNotNone(scheduled)
        self.assertGreater(scheduled, now)

        with patch("server.refresh_login_token", side_effect=boom):
            server.maybe_refresh_external(db, current(), now=now + timedelta(minutes=2))
        self.assertEqual(calls, ["ya-refresh", "ya-refresh"])
        self.assertGreater(server.parse_iso(current()["next_refresh_at"]), now + timedelta(minutes=2))

        def refused(_platform, _refresh):
            raise RuntimeError("invalid_grant")

        with patch("server.refresh_login_token", side_effect=refused):
            stuck = server.maybe_refresh_external(db, current(), now=now + timedelta(minutes=10))
        self.assertIn("invalid_grant.", stuck)
        self.assertGreater(server.parse_iso(current()["next_refresh_at"]), now + timedelta(hours=12))
        with patch("server.refresh_login_token", side_effect=AssertionError("again")):
            self.assertEqual(
                server.maybe_refresh_external(db, current(), now=now + timedelta(minutes=11)),
                stuck,
            )

        future = (now + timedelta(days=3)).isoformat()

        def renewed(_platform, _refresh):
            return "ya-new", future, "ya-refresh"

        with patch("server.refresh_login_token", side_effect=renewed):
            self.assertIsNone(server.maybe_refresh_external(db, current(), now=now + timedelta(days=2)))
        fresh = current()
        self.assertEqual(fresh["user_token"], "ya-new")
        self.assertEqual(fresh["user_token_expires_at"], future)
        self.assertEqual(server.state_get(db, server.external_notice_key(fresh)), "")
        self.assertEqual(server.parse_iso(fresh["next_refresh_at"]), server.parse_iso(future) - server.TOKEN_REFRESH_LEAD)


class ReliabilityTests(unittest.TestCase):
    """Retry, backoff, leases, and the narrow retry buttons."""

    def props(self, db, post_id):
        delivery = db.execute("SELECT * FROM delivery WHERE post_id = ? AND network = 'facebook'", (post_id,)).fetchone()
        post = db.execute("SELECT status, publish_at FROM post WHERE id = ?", (post_id,)).fetchone()
        return delivery, post

    def test_a_transient_failure_is_retried_with_backoff(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")

        def boom(*_args, **_kwargs):
            raise RuntimeError("connection refused")

        with patch("server.publish_facebook", boom):
            server.publish_claimed(db, post_id)
        delivery, post = self.props(db, post_id)
        self.assertEqual(delivery["status"], "retry")
        self.assertEqual(delivery["attempts"], 1)
        self.assertEqual(delivery["error_kind"], "transient")
        scheduled = server.parse_iso(delivery["next_attempt_at"])
        self.assertGreater(scheduled, datetime.now(timezone.utc))
        self.assertEqual(post["status"], "retrying")
        self.assertEqual(server.parse_iso(post["publish_at"]), scheduled)

    def test_the_retry_budget_eventually_gives_up(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")

        with patch("server.publish_facebook", side_effect=RuntimeError("connection refused")):
            for attempt in range(1, server.MAX_PUBLISH_ATTEMPTS + 1):
                # Make the scheduled retry due now without inventing a clock.
                db.execute("UPDATE delivery SET next_attempt_at = NULL WHERE post_id = ?", (post_id,))
                db.commit()
                server.publish_claimed(db, post_id)
                delivery, post = self.props(db, post_id)
                if attempt < server.MAX_PUBLISH_ATTEMPTS:
                    self.assertEqual(delivery["status"], "retry")
                    self.assertEqual(delivery["attempts"], attempt)
                    self.assertEqual(post["status"], "retrying")
                else:
                    self.assertEqual(delivery["status"], "failed")
                    self.assertEqual(delivery["attempts"], server.MAX_PUBLISH_ATTEMPTS)
                    self.assertEqual(delivery["error_kind"], "transient")
                    self.assertEqual(post["status"], "failed")

    def test_a_permanent_failure_is_not_retried(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")

        with patch("server.publish_facebook", side_effect=RuntimeError("Invalid aspect ratio")):
            server.publish_claimed(db, post_id)
        delivery, post = self.props(db, post_id)
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["error_kind"], "permanent")
        self.assertEqual(delivery["attempts"], 1)
        self.assertIsNone(delivery["next_attempt_at"])
        self.assertEqual(post["status"], "failed")

    def test_an_automatic_retry_repeats_only_the_network_that_fell_over(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", "video.mp4", "video", None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb1")
        server.mark_delivery(db, post_id, "instagram", "retry", error="timed out", attempts=1, next_attempt_at=None)
        calls = []

        def facebook(*_args):
            calls.append("facebook")
            return "fb1"

        def instagram(_post, _token, _ig_id, container_id=None, on_container=None, db=None):
            calls.append("instagram")
            return "ig1", container_id

        with patch("server.publish_facebook", facebook), patch("server.publish_instagram", instagram):
            server.publish_claimed(db, post_id)
        self.assertEqual(calls, ["instagram"])
        rows = {
            row["network"]: row["status"]
            for row in db.execute("SELECT network, status FROM delivery WHERE post_id = ?", (post_id,))
        }
        self.assertEqual(rows, {"facebook": "published", "instagram": "published"})

    def test_a_failed_network_does_not_block_a_retrying_network(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", "video.mp4", "video", None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(
            db, post_id, "facebook", "failed", error="Invalid aspect ratio",
            next_attempt_at=None, error_kind="permanent",
        )
        when = (datetime.now(timezone.utc) + timedelta(minutes=5)).replace(microsecond=0).isoformat()
        server.mark_delivery(
            db, post_id, "instagram", "retry", error="timed out", attempts=1,
            next_attempt_at=when, error_kind="transient",
        )
        self.assertEqual(server.sync_post_status(db, post_id), "retrying")
        post = db.execute("SELECT status, publish_at FROM post WHERE id = ?", (post_id,)).fetchone()
        self.assertEqual(post["status"], "retrying")
        self.assertEqual(server.parse_iso(post["publish_at"]), server.parse_iso(when))

        # Make the retry due. Only Instagram may be attempted.
        due = (datetime.now(timezone.utc) - timedelta(seconds=1)).replace(microsecond=0).isoformat()
        db.execute(
            "UPDATE delivery SET next_attempt_at = ? WHERE post_id = ? AND network = 'instagram'",
            (due, post_id),
        )
        db.execute("UPDATE post SET publish_at = ? WHERE id = ?", (due, post_id))
        db.commit()
        self.assertEqual(server.claim_due(db, server.now_iso()), [post_id])

        calls = []

        def facebook(*_args, **_kwargs):
            calls.append("facebook")
            return "fb1"

        def instagram(*_args, **_kwargs):
            calls.append("instagram")
            return "ig1", "cont1"

        with patch("server.publish_facebook", facebook), patch("server.publish_instagram", instagram):
            server.publish_claimed(db, post_id)
        self.assertEqual(calls, ["instagram"])
        rows = {
            row["network"]: row
            for row in db.execute("SELECT * FROM delivery WHERE post_id = ?", (post_id,))
        }
        self.assertEqual(rows["facebook"]["status"], "failed")
        self.assertEqual(rows["instagram"]["status"], "published")
        self.assertEqual(rows["instagram"]["remote_id"], "ig1")
        self.assertEqual(
            db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"],
            "failed",
        )

    def test_a_failed_network_does_not_hide_a_queued_network(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(db, "Hi", "video.mp4", "video", None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(
            db, post_id, "facebook", "failed", error="Invalid aspect ratio",
            next_attempt_at=None, error_kind="permanent",
        )
        self.assertEqual(server.sync_post_status(db, post_id), "queued")
        self.assertEqual(server.claim_due(db, server.now_iso()), [post_id])

    def test_retry_can_name_one_network_and_keeps_the_other(self):
        db = memory_db()
        post_id = server.insert_post(db, "Hello", None, None, None, ["facebook", "instagram"], "2020-01-01T00:00:00+00:00")
        server.mark_delivery(db, post_id, "facebook", "published", remote_id="fb1")
        server.mark_delivery(
            db, post_id, "instagram", "failed", error="nope", attempts=4,
            next_attempt_at=None, error_kind="permanent",
        )
        self.assertEqual(server.sync_post_status(db, post_id), "failed")
        self.assertTrue(server.retry_post(db, post_id, "instagram"))
        rows = {
            row["network"]: row
            for row in db.execute("SELECT * FROM delivery WHERE post_id = ?", (post_id,))
        }
        self.assertEqual(rows["facebook"]["status"], "published")
        self.assertEqual(rows["instagram"]["status"], "queued")
        self.assertEqual(rows["instagram"]["attempts"], 0)
        self.assertEqual(rows["instagram"]["error_kind"], "")
        # Nothing is left for Facebook to retry.
        self.assertFalse(server.retry_post(db, post_id, "facebook"))

    def test_renewal_waits_for_its_own_schedule(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        account_id = save_sample_connection(db, expiry=soon)
        later = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0).isoformat()
        db.execute("UPDATE connection SET next_refresh_at = ? WHERE id = ?", (later, account_id))
        db.commit()
        with patch("server.graph", side_effect=AssertionError("renewed too early")):
            server.maybe_refresh_token(db, dict(server.load_connection(db)))

    def test_a_transient_meta_renewal_gets_its_own_backoff(self):
        db = memory_db()
        soon = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        account_id = save_sample_connection(db, expiry=soon)
        calls = []

        def boom(path, _params):
            calls.append(path)
            raise RuntimeError("connection refused")

        with patch("server.graph", side_effect=boom):
            notice = server.maybe_refresh_token(db, dict(server.load_connection(db)))
        self.assertEqual(calls, ["oauth/access_token"])
        saved = db.execute(
            "SELECT next_refresh_at, refresh_attempts FROM connection WHERE id = ?",
            (account_id,),
        ).fetchone()
        self.assertEqual(saved["refresh_attempts"], 1)
        self.assertGreater(server.parse_iso(saved["next_refresh_at"]), datetime.now(timezone.utc))
        self.assertIn("Could not renew the Meta login", notice)
        with patch("server.graph", side_effect=AssertionError("renewed too soon")):
            self.assertEqual(server.maybe_refresh_token(db, dict(server.load_connection(db))), notice)

    def test_a_never_expiring_meta_token_uses_its_data_access_deadline(self):
        deadline = 1_801_209_565
        expected = datetime.fromtimestamp(deadline, tz=timezone.utc).replace(microsecond=0).isoformat()
        with patch(
            "server.graph",
            return_value={"data": {"expires_at": 0, "data_access_expires_at": deadline}},
        ):
            self.assertEqual(server.meta_token_expiry("user-token"), expected)
        with patch(
            "server.graph",
            return_value={"data": {"expires_at": deadline, "data_access_expires_at": deadline + 99}},
        ):
            self.assertEqual(server.meta_token_expiry("user-token"), expected)
        with patch("server.graph", return_value={"data": {}}):
            self.assertIsNone(server.meta_token_expiry("user-token"))

    def test_inactive_accounts_are_left_in_the_queue(self):
        db = memory_db()
        live = save_sample_connection(db)
        held = server.save_connection(db, sample_page(page_id="page2"), "user-token", None)
        db.execute("UPDATE connection SET active = 0 WHERE id = ?", (held,))
        db.commit()
        live_post = server.insert_post(
            db, "live", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00", account_id=live,
        )
        held_post = server.insert_post(
            db, "held", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00", account_id=held,
        )
        self.assertEqual(server.claim_due(db, server.now_iso()), [live_post])
        statuses = {
            row["id"]: row["status"]
            for row in db.execute("SELECT id, status FROM post WHERE id IN (?, ?)", (live_post, held_post))
        }
        self.assertEqual(statuses[live_post], "publishing")
        self.assertEqual(statuses[held_post], "queued")


class FileServingTests(unittest.TestCase):
    """HTTP/1.1 file responses: range, ETag, HEAD, and cache policy."""

    class Probe:
        def __init__(self, headers=None, head_only=False):
            self.headers = headers or {}
            self._head_only = head_only
            self.status = None
            self.sent = []
            self.wfile = io.BytesIO()

        def send_response(self, status, _message=None):
            self.status = status

        def send_header(self, key, value):
            self.sent.append((key, value))

        def end_headers(self):
            return

        def send_html(self, status, body, headers=None):
            self.status = status
            self.html = body

        def header(self, key):
            for name, value in self.sent:
                if name.lower() == key.lower():
                    return value
            return None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "clip.mp4"
        self.path.write_bytes(b"0123456789")

    def tearDown(self):
        self.tmp.cleanup()

    def serve(self, head_only=False, **headers):
        probe = self.Probe(headers=headers, head_only=head_only)
        server.Handler.send_file(
            probe, self.path, "video/mp4",
            cache="private, max-age=31536000, immutable",
        )
        return probe

    def test_a_whole_file_is_streamed_with_validators(self):
        probe = self.serve()
        self.assertEqual(probe.status, 200)
        self.assertEqual(probe.wfile.getvalue(), b"0123456789")
        self.assertEqual(probe.header("Content-Length"), "10")
        self.assertEqual(probe.header("Accept-Ranges"), "bytes")
        self.assertIsNotNone(probe.header("ETag"))
        self.assertIsNotNone(probe.header("Last-Modified"))
        self.assertEqual(probe.header("Cache-Control"), "private, max-age=31536000, immutable")

    def test_a_byte_range_returns_206(self):
        probe = self.serve(Range="bytes=2-5")
        self.assertEqual(probe.status, 206)
        self.assertEqual(probe.wfile.getvalue(), b"2345")
        self.assertEqual(probe.header("Content-Range"), "bytes 2-5/10")
        self.assertEqual(probe.header("Content-Length"), "4")

    def test_a_suffix_and_open_range_are_supported(self):
        suffix = self.serve(Range="bytes=-3")
        self.assertEqual(suffix.status, 206)
        self.assertEqual(suffix.wfile.getvalue(), b"789")
        self.assertEqual(suffix.header("Content-Range"), "bytes 7-9/10")
        opened = self.serve(Range="bytes=7-")
        self.assertEqual(opened.status, 206)
        self.assertEqual(opened.wfile.getvalue(), b"789")

    def test_an_impossible_range_returns_416(self):
        probe = self.serve(Range="bytes=50-")
        self.assertEqual(probe.status, 416)
        self.assertEqual(probe.header("Content-Range"), "bytes */10")
        self.assertEqual(probe.header("Content-Length"), "0")
        self.assertEqual(probe.wfile.getvalue(), b"")

    def test_an_etag_match_returns_304(self):
        first = self.serve()
        etag = first.header("ETag")
        probe = self.serve(**{"If-None-Match": etag})
        self.assertEqual(probe.status, 304)
        self.assertEqual(probe.wfile.getvalue(), b"")
        self.assertEqual(probe.header("Content-Length"), "0")

    def test_head_sends_headers_without_a_body(self):
        probe = self.serve(head_only=True)
        self.assertEqual(probe.status, 200)
        self.assertEqual(probe.header("Content-Length"), "10")
        self.assertEqual(probe.wfile.getvalue(), b"")

    def test_redirects_have_an_empty_body(self):
        probe = self.Probe()
        server.Handler.redirect(probe, "/connections")
        self.assertEqual(probe.status, 302)
        self.assertEqual(probe.header("Location"), "/connections")
        self.assertEqual(probe.header("Content-Length"), "0")

    def test_media_is_long_cached_and_thumbs_revalidate(self):
        with temp_media() as media:
            media_name = "0123456789abcdef.mp4"
            (media / media_name).write_bytes(b"x")
            handler = FakeHandler()
            handler.handle_media(media_name)
            self.assertEqual(handler.status, 200)
            self.assertEqual(handler.cache, "private, max-age=31536000, immutable")
        with tempfile.TemporaryDirectory() as tmp:
            original = server.THUMB_DIR
            server.THUMB_DIR = Path(tmp)
            try:
                thumb_name = "0123456789abcdef0123.jpg"
                (server.THUMB_DIR / thumb_name).write_bytes(b"x")
                handler = FakeHandler()
                handler.handle_thumbs(thumb_name)
                self.assertEqual(handler.status, 200)
                self.assertEqual(handler.cache, "private, no-cache")
            finally:
                server.THUMB_DIR = original


class BackupAndHealthTests(unittest.TestCase):
    """Online backups, retention, and /healthz."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.original = (server.DB_PATH, server.MEDIA_DIR, server.THUMB_DIR, server.BACKUP_DIR)
        server.DB_PATH = self.root / "data.sqlite"
        server.MEDIA_DIR = self.root / "media"
        server.THUMB_DIR = self.root / "thumbs"
        server.BACKUP_DIR = self.root / "backups"
        server.MEDIA_DIR.mkdir()
        server.THUMB_DIR.mkdir()
        db = server.connect_db()
        try:
            server.save_connection(db, sample_page(), "user-token", None)
            db.execute(
                "INSERT INTO post (caption, networks, publish_at, status, created_at, updated_at) "
                "VALUES ('hi', 'facebook', '2099-01-01T00:00:00+00:00', 'queued', 'now', 'now')"
            )
            db.commit()
        finally:
            db.close()

    def tearDown(self):
        server.DB_PATH, server.MEDIA_DIR, server.THUMB_DIR, server.BACKUP_DIR = self.original
        self.tmp.cleanup()

    def test_a_backup_is_private_and_restorable(self):
        path = server.backup_database()
        self.assertIsNotNone(path)
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        restored = sqlite3.connect(path)
        try:
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM connection").fetchone()[0], 1)
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM post").fetchone()[0], 1)
        finally:
            restored.close()

    def test_seven_daily_backups_are_kept(self):
        for hour in range(9):
            moment = datetime(2026, 11, 10, hour, tzinfo=timezone.utc)
            server.backup_database(now=moment, force=True)
        dailies = sorted(server.BACKUP_DIR.glob("data-*.sqlite"))
        self.assertEqual(len(dailies), 7)

    def test_a_sunday_backup_keeps_one_weekly_copy(self):
        sunday = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
        server.backup_database(now=sunday)
        weeklies = sorted(server.BACKUP_DIR.glob("weekly-*.sqlite"))
        self.assertEqual(len(weeklies), 1)
        self.assertIn("2026-W46", weeklies[0].name)

    def test_a_fresh_backup_is_not_taken_again(self):
        self.assertIsNotNone(server.maybe_backup())
        self.assertIsNone(server.maybe_backup())

    def test_health_reports_the_queue_and_warns_without_a_backup(self):
        db = server.connect_db()
        try:
            db.execute(
                "INSERT INTO post (caption, networks, publish_at, status, created_at, updated_at) "
                "VALUES ('later', 'facebook', '2099-01-01T00:00:00+00:00', 'queued', 'now', 'now')"
            )
            db.commit()
        finally:
            db.close()
        stale = server.health_payload()
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["database"], "ok")
        self.assertEqual(stale["queue"]["queued"], 2)
        self.assertIn("backup", stale["warning"].lower())

        server.backup_database()
        fresh = server.health_payload()
        self.assertTrue(fresh["ok"])
        self.assertIsNotNone(fresh["backup_age_seconds"])
        self.assertEqual(fresh["queue"]["queued"], 2)


class MigrationTests(unittest.TestCase):
    """The schema has one ordered baseline and records its version."""

    def test_a_fresh_database_has_the_latest_version(self):
        db = memory_db()
        self.assertEqual(database.schema_version(db), database.SCHEMA_VERSION)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
        versions = [row[0] for row in db.execute("SELECT version FROM schema_migrations ORDER BY version")]
        self.assertEqual(versions, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23])
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("post", tables)
        self.assertIn("delivery", tables)
        self.assertIn("schema_migrations", tables)

    def test_running_migrations_again_changes_nothing(self):
        db = memory_db()
        before = db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        self.assertEqual(server.init_schema(db), database.SCHEMA_VERSION)
        after = db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)

    def test_an_existing_schema_is_adopted_and_data_is_kept(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        post_id = server.insert_post(
            db, "keep", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00",
            account_id=account_id,
        )
        db.execute("DROP TABLE schema_migrations")
        db.execute("PRAGMA user_version = 0")
        db.commit()

        self.assertEqual(server.init_schema(db), database.SCHEMA_VERSION)
        self.assertEqual(database.schema_version(db), database.SCHEMA_VERSION)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM connection").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM post").fetchone()[0], 1)
        self.assertEqual(
            db.execute("SELECT caption FROM post WHERE id = ?", (post_id,)).fetchone()[0],
            "keep",
        )

    def test_an_existing_schema_backfills_media_ownership(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        server.insert_post(
            db, "media", "abcdabcdabcdabcd.mp4", "video", None, ["facebook"],
            "2099-01-01T00:00:00+00:00", account_id=account_id,
        )
        db.execute("DELETE FROM media_file WHERE name = 'abcdabcdabcdabcd.mp4'")
        db.execute("DROP TABLE schema_migrations")
        db.execute("PRAGMA user_version = 0")
        db.commit()

        server.init_schema(db)
        row = db.execute(
            "SELECT account_id FROM media_file WHERE name = 'abcdabcdabcdabcd.mp4'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["account_id"], account_id)

    def test_a_newer_schema_is_refused(self):
        db = memory_db()
        db.execute("INSERT OR REPLACE INTO schema_migrations (version, applied_at) VALUES (99, 'now')")
        db.commit()
        with self.assertRaises(RuntimeError):
            server.init_schema(db)

    def test_connect_db_records_the_version(self):
        with isolated_app():
            db = server.connect_db()
            try:
                self.assertEqual(database.schema_version(db), database.SCHEMA_VERSION)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
            finally:
                db.close()


class AuthTests(unittest.TestCase):
    """Registration, verification, sessions, CSRF origin checks, and throttling."""

    def setUp(self):
        self.old_enabled = auth.AUTH_ENABLED
        self.old_show = auth.SHOW_VERIFY_LINK
        auth.AUTH_ENABLED = True
        auth.SHOW_VERIFY_LINK = True
        auth.THROTTLE.reset()

    def tearDown(self):
        auth.AUTH_ENABLED = self.old_enabled
        auth.SHOW_VERIFY_LINK = self.old_show
        auth.THROTTLE.reset()

    def register(self, email="a@example.com", password="correct horse", confirm=None):
        body = urlencode({
            "email": email,
            "password": password,
            "confirm": password if confirm is None else confirm,
        }).encode()
        handler = FakeHandler(path="/register", body=body)
        server.Handler.do_POST(handler)
        return handler

    def login(self, email="a@example.com", password="correct horse", cookie=""):
        body = urlencode({"email": email, "password": password, "next": "/"}).encode()
        handler = FakeHandler(path="/login", body=body, cookie=cookie)
        server.Handler.do_POST(handler)
        return handler

    def verification_token(self, handler):
        match = re.search(r'/verify\?token=([^"&]+)', handler.html)
        self.assertIsNotNone(match)
        return unquote(match.group(1))

    def password_reset_token(self, handler):
        match = re.search(r'/reset/confirm\?token=([^"&]+)', handler.html)
        self.assertIsNotNone(match)
        return unquote(match.group(1))

    def request_reset(self, email="a@example.com"):
        handler = FakeHandler(path="/reset", body=urlencode({"email": email}).encode())
        server.Handler.do_POST(handler)
        return handler

    def confirm_reset(self, token, password="new correct horse", confirm=None):
        handler = FakeHandler(
            path="/reset/confirm",
            body=urlencode({
                "token": token,
                "password": password,
                "confirm": password if confirm is None else confirm,
            }).encode(),
        )
        server.Handler.do_POST(handler)
        return handler

    def cookie_token(self, handler):
        for name, value in handler.extra_headers:
            if name == "Set-Cookie" and value.startswith(auth.SESSION_COOKIE + "="):
                return value.split(";", 1)[0].split("=", 1)[1]
        self.fail("No session cookie was set.")

    def make_verified_user(self, email="a@example.com", password="correct horse"):
        with server.db_session() as db:
            user_id, token = auth.create_user(db, email, password)
            self.assertIsNotNone(auth.verify_email(db, token))
        return user_id

    def test_password_hash_round_trips_and_is_not_plaintext(self):
        stored = auth.hash_password("correct horse")
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertNotIn("correct horse", stored)
        self.assertTrue(auth.verify_password("correct horse", stored))
        self.assertFalse(auth.verify_password("wrong horse", stored))

    def test_password_reset_request_is_generic_for_unknown_email(self):
        with isolated_app():
            response = self.request_reset("missing@example.com")
            self.assertEqual(response.status, 200)
            self.assertIn("If that email has an account", response.html)

    def test_password_reset_changes_password_and_revokes_sessions(self):
        with isolated_app():
            self.make_verified_user()
            first = self.login()
            first_cookie = self.cookie_token(first)
            response = self.request_reset()
            self.assertEqual(response.status, 200)
            token = self.password_reset_token(response)

            changed = self.confirm_reset(token)
            self.assertEqual(changed.status, 302)
            self.assertEqual(changed.location, "/login?reset=1")
            with server.db_session() as db:
                self.assertIsNone(auth.session_user(db, first_cookie))
                self.assertIsNone(auth.authenticate(db, "a@example.com", "correct horse")[0])
                self.assertIsNotNone(auth.authenticate(db, "a@example.com", "new correct horse")[0])

            old_password = self.login(password="correct horse")
            self.assertEqual(old_password.status, 401)
            new_password = self.login(password="new correct horse")
            self.assertEqual(new_password.status, 302)

    def test_password_reset_token_is_single_use_and_checks_confirmation(self):
        with isolated_app():
            self.make_verified_user()
            response = self.request_reset()
            token = self.password_reset_token(response)

            mismatch = self.confirm_reset(token, confirm="different horse")
            self.assertEqual(mismatch.status, 400)
            self.assertIn("do not match", mismatch.html)

            weak = self.confirm_reset(token, password="short")
            self.assertEqual(weak.status, 400)
            self.assertIn("at least 10", weak.html)

            changed = self.confirm_reset(token)
            self.assertEqual(changed.status, 302)
            again = self.confirm_reset(token)
            self.assertEqual(again.status, 400)
            self.assertIn("invalid, used, or expired", again.html)

    def test_an_expired_password_reset_is_refused(self):
        with isolated_app():
            user_id = self.make_verified_user()
            with server.db_session() as db:
                token = auth.create_password_reset(db, "a@example.com")
                db.execute(
                    "UPDATE password_reset SET expires_at = '2000-01-01T00:00:00+00:00' WHERE user_id = ?",
                    (user_id,),
                )
                db.commit()
                self.assertIsNone(auth.reset_password(db, token, "new correct horse"))

    def test_account_settings_requires_login(self):
        with isolated_app():
            handler = FakeHandler(path="/settings/account")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 302)
            self.assertTrue(handler.location.startswith("/login?next="))

    def test_password_change_revokes_sessions(self):
        with isolated_app():
            self.make_verified_user()
            login = self.login()
            cookie = self.cookie_token(login)
            body = urlencode({
                "current_password": "correct horse",
                "password": "new correct horse",
                "confirm": "new correct horse",
            }).encode()
            handler = FakeHandler(path="/settings/account/password", body=body, cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            self.assertEqual(handler.location, "/login?password=1")
            with server.db_session() as db:
                self.assertIsNone(auth.session_user(db, cookie))
                self.assertIsNone(auth.authenticate(db, "a@example.com", "correct horse")[0])
                self.assertIsNotNone(auth.authenticate(db, "a@example.com", "new correct horse")[0])

    def test_email_change_resets_verification_and_creates_token(self):
        with isolated_app():
            self.make_verified_user()
            login = self.login()
            cookie = self.cookie_token(login)
            body = urlencode({
                "current_password": "correct horse",
                "email": "new@example.com",
            }).encode()
            handler = FakeHandler(path="/settings/account/email", body=body, cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 200)
            token = self.verification_token(handler)
            with server.db_session() as db:
                user = auth.find_user_by_email(db, "new@example.com")
                self.assertIsNotNone(user)
                self.assertIsNone(user["email_verified_at"])
                self.assertIsNone(auth.session_user(db, cookie))
            verified = FakeHandler(path="/verify?token=" + quote(token))
            server.Handler.do_GET(verified)
            self.assertEqual(verified.status, 302)
            self.assertEqual(self.login(email="new@example.com").status, 302)

    def test_revoke_other_sessions_keeps_current(self):
        with isolated_app():
            user_id = self.make_verified_user()
            with server.db_session() as db:
                first, _ = auth.create_session(db, user_id)
                second, _ = auth.create_session(db, user_id)
            handler = FakeHandler(
                path="/settings/account/sessions", body=b"",
                cookie=auth.SESSION_COOKIE + "=" + first,
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            self.assertEqual(handler.location, "/settings/account?notice=sessions")
            with server.db_session() as db:
                self.assertIsNotNone(auth.session_user(db, first))
                self.assertIsNone(auth.session_user(db, second))

    def test_deletion_request_is_recorded_and_revokes_sessions(self):
        with isolated_app():
            self.make_verified_user()
            login = self.login()
            cookie = self.cookie_token(login)
            handler = FakeHandler(
                path="/settings/account/delete", body=b"",
                cookie=auth.SESSION_COOKIE + "=" + cookie,
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            self.assertEqual(handler.location, "/login?deleted=1")
            with server.db_session() as db:
                user = auth.find_user_by_email(db, "a@example.com")
                self.assertIsNotNone(user["deletion_requested_at"])
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM account_event WHERE kind = 'deletion_requested'").fetchone()[0],
                    1,
                )
                self.assertIsNone(auth.session_user(db, cookie))

    def test_account_settings_page_lists_the_account_and_sessions(self):
        with isolated_app():
            self.make_verified_user()
            login = self.login()
            cookie = self.cookie_token(login)
            handler = FakeHandler(path="/settings/account", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(handler)
            self.assertEqual(handler.status, 200)
            self.assertIn("a@example.com", handler.html)
            self.assertIn("Sessions", handler.html)
            self.assertIn("Current", handler.html)

    def test_registration_rejects_mismatch_and_duplicate(self):
        with isolated_app():
            mismatch = self.register(confirm="different horse")
            self.assertEqual(mismatch.status, 400)
            self.assertIn("do not match", mismatch.html)
            with server.db_session() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)

            created = self.register()
            self.assertEqual(created.status, 201)
            self.assertIsNotNone(self.verification_token(created))
            with server.db_session() as db:
                user = db.execute("SELECT * FROM user WHERE email = 'a@example.com'").fetchone()
                self.assertIsNone(user["email_verified_at"])

            duplicate = self.register()
            self.assertEqual(duplicate.status, 400)
            self.assertIn("already exists", duplicate.html)

    def test_verification_is_single_use_and_login_requires_it(self):
        with isolated_app():
            created = self.register()
            token = self.verification_token(created)

            before = self.login()
            self.assertEqual(before.status, 401)
            self.assertIn("Verify your email", before.html)

            verified = FakeHandler(path="/verify?token=" + quote(token))
            server.Handler.do_GET(verified)
            self.assertEqual(verified.status, 302)
            self.assertEqual(verified.location, "/login?verified=1")

            again = FakeHandler(path="/verify?token=" + quote(token))
            server.Handler.do_GET(again)
            self.assertEqual(again.status, 400)

            after = self.login()
            self.assertEqual(after.status, 302)
            self.assertEqual(after.location, "/")
            cookie = self.cookie_token(after)
            with server.db_session() as db:
                self.assertIsNotNone(auth.session_user(db, cookie))

    def test_login_rotates_sessions_and_logout_revokes(self):
        with isolated_app():
            self.make_verified_user()
            first = self.login()
            first_cookie = self.cookie_token(first)
            second = self.login(cookie=auth.SESSION_COOKIE + "=" + first_cookie)
            second_cookie = self.cookie_token(second)
            self.assertNotEqual(first_cookie, second_cookie)
            with server.db_session() as db:
                self.assertIsNone(auth.session_user(db, first_cookie))
                self.assertIsNotNone(auth.session_user(db, second_cookie))

            logout = FakeHandler(path="/logout", cookie=auth.SESSION_COOKIE + "=" + second_cookie)
            server.Handler.do_POST(logout)
            self.assertEqual(logout.status, 302)
            with server.db_session() as db:
                self.assertIsNone(auth.session_user(db, second_cookie))

    def test_cross_origin_post_is_refused(self):
        with isolated_app():
            body = urlencode({
                "email": "a@example.com", "password": "correct horse", "next": "/",
            }).encode()
            handler = FakeHandler(path="/login", body=body)
            handler.headers["Host"] = "localhost:8000"
            handler.headers["Origin"] = "https://evil.example"
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 403)
            self.assertIn("did not come from this app", handler.html)

    def test_repeated_failed_logins_are_throttled(self):
        with isolated_app():
            self.make_verified_user()
            for _ in range(5):
                attempt = self.login(password="wrong horse")
                self.assertEqual(attempt.status, 401)
            blocked = self.login(password="wrong horse")
            self.assertEqual(blocked.status, 429)

    def test_unauthenticated_pages_redirect_and_login_is_public(self):
        with isolated_app():
            home = FakeHandler(path="/")
            server.Handler.do_GET(home)
            self.assertEqual(home.status, 302)
            self.assertTrue(home.location.startswith("/login?next="))

            login = FakeHandler(path="/login")
            server.Handler.do_GET(login)
            self.assertEqual(login.status, 200)
            self.assertIn('action="/login"', login.html)

    def test_auth_disabled_keeps_local_pages_open(self):
        auth.AUTH_ENABLED = False
        with isolated_app():
            home = FakeHandler(path="/")
            server.Handler.do_GET(home)
            self.assertEqual(home.status, 200)

            login = FakeHandler(path="/login")
            server.Handler.do_GET(login)
            self.assertEqual(login.status, 404)

    def test_an_expired_session_is_rejected(self):
        with isolated_app():
            user_id = self.make_verified_user()
            with server.db_session() as db:
                token, _csrf = auth.create_session(db, user_id)
                db.execute("UPDATE session SET expires_at = '2000-01-01T00:00:00+00:00' WHERE token_hash = ?", (auth._token_hash(token),))
                db.commit()
                self.assertIsNone(auth.session_user(db, token))

    def test_an_unverified_user_cannot_authenticate(self):
        with isolated_app():
            with server.db_session() as db:
                auth.create_user(db, "a@example.com", "correct horse")
                user, reason = auth.authenticate(db, "a@example.com", "correct horse")
            self.assertIsNone(user)
            self.assertEqual(reason, "unverified")


class WorkspaceTests(unittest.TestCase):
    """Workspace ownership, roles, and cross-tenant isolation."""

    def setUp(self):
        self.old_enabled = auth.AUTH_ENABLED
        self.old_show = auth.SHOW_VERIFY_LINK
        auth.AUTH_ENABLED = True
        auth.SHOW_VERIFY_LINK = True
        auth.THROTTLE.reset()
        server.clear_request_scope()

    def tearDown(self):
        auth.AUTH_ENABLED = self.old_enabled
        auth.SHOW_VERIFY_LINK = self.old_show
        auth.THROTTLE.reset()
        server.clear_request_scope()

    def make_user(self, email, password="correct horse"):
        with server.db_session() as db:
            user_id, token = auth.create_user(db, email, password)
            self.assertIsNotNone(auth.verify_email(db, token))
        return user_id

    def login(self, email, password="correct horse"):
        handler = FakeHandler(
            path="/login",
            body=urlencode({"email": email, "password": password, "next": "/"}).encode(),
        )
        server.Handler.do_POST(handler)
        self.assertEqual(handler.status, 302)
        for name, value in handler.extra_headers:
            if name == "Set-Cookie" and value.startswith(auth.SESSION_COOKIE + "="):
                return value.split(";", 1)[0].split("=", 1)[1]
        self.fail("No session cookie was set.")

    def add_connection(self, workspace_id, page_id, name="Page"):
        with server.db_session() as db:
            server.set_request_scope(workspace_id, None, "owner")
            page = {
                "id": page_id,
                "name": name,
                "access_token": "page-" + page_id,
                "instagram_business_account": {"id": "ig-" + page_id, "username": name.lower()},
            }
            account_id = server.save_connection(db, page, "user-token", None)
        server.clear_request_scope()
        return account_id

    def add_post(self, workspace_id, account_id, caption="Post"):
        with server.db_session() as db:
            server.set_request_scope(workspace_id, account_id, "owner")
            post_id = server.insert_post(
                db, caption, None, None, None, ["facebook"],
                "2099-01-01T00:00:00+00:00", account_id=account_id,
            )
        server.clear_request_scope()
        return post_id

    def test_registration_creates_workspace_and_owner_membership(self):
        with isolated_app():
            first = self.make_user("first@example.com")
            with server.db_session() as db:
                workspace = auth.workspace_for_user(db, first)
                self.assertIsNotNone(workspace)
                self.assertEqual(workspace["id"], 1)
                self.assertEqual(workspace["role"], "owner")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM workspace").fetchone()[0], 1)

            second = self.make_user("second@example.com")
            with server.db_session() as db:
                workspace = auth.workspace_for_user(db, second)
                self.assertNotEqual(workspace["id"], 1)
                self.assertEqual(workspace["role"], "owner")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM workspace").fetchone()[0], 2)

    def test_workspace_settings_owner_can_update_and_editor_cannot(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            editor = self.make_user("editor@example.com")
            with server.db_session() as db:
                auth.add_member(db, 1, editor, "editor", "owner")
                auth.set_session_workspace  # keep the function import obvious
            owner_cookie = self.login("owner@example.com")
            body = urlencode({
                "name": "North Studio",
                "logo_url": "https://example.com/logo.png",
                "timezone": "Asia/Kolkata",
                "language": "en",
                "settings_json": '{"week_start": "monday"}',
            }).encode()
            handler = FakeHandler(path="/settings/workspace", body=body, cookie=auth.SESSION_COOKIE + "=" + owner_cookie)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            with server.db_session() as db:
                workspace = auth.workspace_by_id(db, 1)
                self.assertEqual(workspace["name"], "North Studio")
                self.assertEqual(workspace["settings_json"], '{"week_start":"monday"}')

            editor_cookie = self.login("editor@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, editor_cookie, 1)
            blocked = FakeHandler(path="/settings/workspace", body=body, cookie=auth.SESSION_COOKIE + "=" + editor_cookie)
            server.Handler.do_POST(blocked)
            self.assertEqual(blocked.status, 403)

    def test_roles_gate_content_members_and_session_removal(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            viewer = self.make_user("viewer@example.com")
            with server.db_session() as db:
                auth.add_member(db, 1, viewer, "viewer", "owner")
            viewer_cookie = self.login("viewer@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, viewer_cookie, 1)

            read = FakeHandler(path="/", cookie=auth.SESSION_COOKIE + "=" + viewer_cookie)
            server.Handler.do_GET(read)
            self.assertEqual(read.status, 200)
            blocked = FakeHandler(path="/compose", body=b"caption=Hi", cookie=auth.SESSION_COOKIE + "=" + viewer_cookie)
            server.Handler.do_POST(blocked)
            self.assertEqual(blocked.status, 403)
            members = FakeHandler(path="/settings/members", cookie=auth.SESSION_COOKIE + "=" + viewer_cookie)
            server.Handler.do_GET(members)
            self.assertEqual(members.status, 403)
            invalid_switch = FakeHandler(
                path="/settings/workspaces/switch",
                body=urlencode({"workspace_id": "999"}).encode(),
                cookie=auth.SESSION_COOKIE + "=" + viewer_cookie,
            )
            server.Handler.do_POST(invalid_switch)
            self.assertEqual(invalid_switch.status, 403)
            self.assertNotIn("Members and roles", invalid_switch.html)

            with server.db_session() as db:
                auth.remove_member(db, 1, viewer, "owner", owner)
                self.assertIsNone(auth.session_user(db, viewer_cookie))

    def test_workspace_switch_changes_accounts_and_posts(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            first_account = self.add_connection(1, "page-one", "One")
            first_post = self.add_post(1, first_account, "First")
            with server.db_session() as db:
                second_workspace = auth.create_workspace(db, "Second", owner)
            second_account = self.add_connection(second_workspace, "page-two", "Two")
            second_post = self.add_post(second_workspace, second_account, "Second")

            with server.db_session() as db:
                server.set_request_scope(1, None, "owner")
                self.assertEqual([row["id"] for row in server.list_accounts(db)], [first_account])
                self.assertEqual([row["id"] for row in server.list_posts(db, first_account)], [first_post])
                server.set_request_scope(second_workspace, None, "owner")
                self.assertEqual([row["id"] for row in server.list_accounts(db)], [second_account])
                self.assertEqual([row["id"] for row in server.list_posts(db, second_account)], [second_post])
            server.clear_request_scope()

    def test_cross_workspace_post_action_is_refused(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            first_account = self.add_connection(1, "page-one", "One")
            with server.db_session() as db:
                second_workspace = auth.create_workspace(db, "Second", owner)
            second_account = self.add_connection(second_workspace, "page-two", "Two")
            second_post = self.add_post(second_workspace, second_account, "Second")
            cookie = self.login("owner@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, cookie, 1)
            handler = FakeHandler(
                path="/posts/action",
                body=urlencode({"action": "cancel", "post_id": str(second_post)}).encode(),
                cookie=auth.SESSION_COOKIE + "=" + cookie,
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 400)

    def test_cross_workspace_compose_queue_and_delete_are_refused(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            first_account = self.add_connection(1, "page-one", "One")
            with server.db_session() as db:
                second_workspace = auth.create_workspace(db, "Second", owner)
            second_account = self.add_connection(second_workspace, "page-two", "Two")
            with server.db_session() as db:
                server.set_request_scope(second_workspace, second_account, "owner")
                draft = server.insert_post(
                    db, "Second draft", None, None, None, ["facebook"],
                    "2099-01-01T00:00:00+00:00", status="draft", account_id=second_account,
                )
            server.clear_request_scope()

            cookie = self.login("owner@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, cookie, 1)
            body = urlencode({
                "post_id": str(draft),
                "caption": "Hijacked",
                "networks": ["facebook"],
                "when": "schedule",
                "publish_local": "2099-01-01T18:00",
                "intent": "schedule",
            }).encode()
            handler = FakeHandler(path="/compose", body=body, cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            with server.db_session() as db:
                self.assertEqual(
                    db.execute("SELECT caption FROM post WHERE id = ?", (draft,)).fetchone()[0],
                    "Second draft",
                )
                server.set_request_scope(1, first_account, "owner")
                queued, skipped = server.queue_drafts(db, [draft], account_id=first_account)
                deleted, delete_skipped = server.delete_drafts(db, [draft], account_id=first_account)
            server.clear_request_scope()
            self.assertEqual(queued, [])
            self.assertEqual(deleted, [])
            self.assertTrue(skipped)
            self.assertTrue(delete_skipped)

    def test_cross_workspace_media_is_refused(self):
        with isolated_app() as root:
            owner = self.make_user("owner@example.com")
            first_account = self.add_connection(1, "page-one", "One")
            with server.db_session() as db:
                second_workspace = auth.create_workspace(db, "Second", owner)
            second_account = self.add_connection(second_workspace, "page-two", "Two")
            own_name = "aaaaaaaaaaaaaaaa.mp4"
            other_name = "bbbbbbbbbbbbbbbb.mp4"
            server.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            (server.MEDIA_DIR / own_name).write_bytes(b"own")
            (server.MEDIA_DIR / other_name).write_bytes(b"other")
            with server.db_session() as db:
                server.remember_media(db, own_name, first_account)
                server.remember_media(db, other_name, second_account)
            cookie = self.login("owner@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, cookie, 1)
            denied = FakeHandler(path="/media/" + other_name, cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(denied)
            self.assertEqual(denied.status, 404)
            allowed = FakeHandler(path="/media/" + own_name, cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(allowed)
            self.assertEqual(allowed.status, 200)

    def test_navigation_shows_approvals_and_hides_create_for_viewer(self):
        with isolated_app():
            owner = self.make_user("nav-owner@example.com")
            viewer = self.make_user("nav-viewer@example.com")
            with server.db_session() as db:
                auth.add_member(db, 1, viewer, "viewer", "owner")
            cookie = self.login("nav-viewer@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, cookie, 1)
            page = FakeHandler(path="/settings", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn('href="/settings"', page.html)
            home = FakeHandler(path="/", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(home)
            self.assertEqual(home.status, 200)
            self.assertNotIn('href="/compose"', home.html)

    def test_activity_lists_only_the_current_workspace(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            with server.db_session() as db:
                other_workspace = auth.create_workspace(db, "Other Studio", owner)
                auth.audit(db, 1, owner, "post_queue", "1", "queued to facebook", "203.0.113.9")
                auth.audit(db, other_workspace, owner, "post_queue", "2", "other workspace", "203.0.113.9")
            cookie = self.login("owner@example.com")
            page = FakeHandler(path="/settings/activity", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("post_queue", page.html)
            self.assertIn("queued to facebook", page.html)
            self.assertIn("Other Studio", page.html)  # workspace selector
            self.assertNotIn("other workspace", page.html)
            self.assertIn("203.0.113.9", page.html)
            filtered = FakeHandler(path="/settings/activity?action=post_queue&q=facebook", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(filtered)
            self.assertEqual(filtered.status, 200)
            self.assertIn("queued to facebook", filtered.html)

    def test_a_viewer_can_read_activity_without_ip_addresses(self):
        with isolated_app():
            owner = self.make_user("owner2@example.com")
            viewer = self.make_user("viewer2@example.com")
            with server.db_session() as db:
                auth.add_member(db, 1, viewer, "viewer", "owner")
                auth.audit(db, 1, owner, "member_add", "viewer2@example.com", "viewer", "198.51.100.7")
            cookie = self.login("viewer2@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, cookie, 1)
            page = FakeHandler(path="/settings/activity", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("member_add", page.html)
            self.assertNotIn("198.51.100.7", page.html)
            self.assertNotIn("<th>IP</th>", page.html)

    def test_workspace_creation_switches_the_session(self):
        with isolated_app():
            self.make_user("owner@example.com")
            cookie = self.login("owner@example.com")
            handler = FakeHandler(
                path="/settings/workspaces",
                body=urlencode({"name": "New Studio"}).encode(),
                cookie=auth.SESSION_COOKIE + "=" + cookie,
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            with server.db_session() as db:
                session = auth.session_user(db, cookie)
                self.assertNotEqual(session["workspace_id"], 1)
                self.assertEqual(session["role"], "owner")
            page = FakeHandler(path="/", cookie=auth.SESSION_COOKIE + "=" + cookie)
            server.Handler.do_GET(page)
            self.assertIn('action="/settings/workspaces/switch"', page.html)
            self.assertIn("New Studio", page.html)
            switched = FakeHandler(
                path="/settings/workspaces/switch",
                body=urlencode({"workspace_id": "1"}).encode(),
                cookie=auth.SESSION_COOKIE + "=" + cookie,
            )
            server.Handler.do_POST(switched)
            self.assertEqual(switched.status, 302)
            with server.db_session() as db:
                self.assertEqual(auth.session_user(db, cookie)["workspace_id"], 1)

    def test_sensitive_actions_write_the_audit_log(self):
        with isolated_app():
            self.make_user("owner@example.com")
            cookie = self.login("owner@example.com")
            body = urlencode({
                "name": "Audited", "logo_url": "", "timezone": "Asia/Kolkata",
                "language": "en", "settings_json": "{}",
            }).encode()
            handler = FakeHandler(
                path="/settings/workspace", body=body,
                cookie=auth.SESSION_COOKIE + "=" + cookie,
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 302)
            with server.db_session() as db:
                actions = [row["action"] for row in db.execute("SELECT action FROM audit_log ORDER BY id")]
            self.assertIn("login", actions)
            self.assertIn("workspace_update", actions)

    def test_editor_cannot_promote_to_owner(self):
        with isolated_app():
            owner = self.make_user("owner@example.com")
            editor = self.make_user("editor@example.com")
            with server.db_session() as db:
                auth.add_member(db, 1, editor, "editor", "owner")
                auth.set_member_role(db, 1, editor, "admin", "owner", owner)
            cookie = self.login("editor@example.com")
            with server.db_session() as db:
                auth.set_session_workspace(db, cookie, 1)
            handler = FakeHandler(
                path="/settings/members/role",
                body=urlencode({"user_id": str(editor), "role": "owner"}).encode(),
                cookie=auth.SESSION_COOKIE + "=" + cookie,
            )
            server.Handler.do_POST(handler)
            self.assertEqual(handler.status, 400)
            with server.db_session() as db:
                self.assertEqual(auth.membership(db, 1, editor)["role"], "admin")


class CryptoTokenTests(unittest.TestCase):
    """Provider tokens are encrypted at rest but transparent in memory."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.key_file = Path(self.folder.name) / "token.key"
        self.key_file.write_text(crypto.Fernet.generate_key().decode() + "\n")
        os.environ["SOCREEL_TOKEN_KEY_FILE"] = str(self.key_file)
        crypto.configure({})

    def tearDown(self):
        os.environ["SOCREEL_TOKEN_KEY_FILE"] = ""
        crypto.configure({})
        self.folder.cleanup()

    def test_saved_tokens_are_ciphertext_but_reads_are_plaintext(self):
        db = memory_db()
        save_sample_connection(db, token="page-secret", user_token="user-secret")
        stored = db.execute("SELECT page_token, user_token FROM connection").fetchone()
        self.assertTrue(stored["page_token"].startswith(crypto.PREFIX))
        self.assertTrue(stored["user_token"].startswith(crypto.PREFIX))
        self.assertNotIn("page-secret", stored["page_token"])
        loaded = server.load_connection(db)
        self.assertEqual(loaded["page_token"], "page-secret")
        self.assertEqual(loaded["user_token"], "user-secret")
        accounts = server.list_accounts(db, active_only=False)
        self.assertEqual(accounts[0]["page_token"], "page-secret")

    def test_existing_plaintext_tokens_are_encrypted_once(self):
        db = memory_db()
        os.environ["SOCREEL_TOKEN_KEY_FILE"] = ""
        crypto.configure({})
        save_sample_connection(db, token="legacy-page", user_token="legacy-user")
        self.assertEqual(server.stored_tokens_plaintext(db), 2)
        os.environ["SOCREEL_TOKEN_KEY_FILE"] = str(self.key_file)
        crypto.configure({})
        counts = server.encrypt_existing_tokens(db)
        self.assertEqual(counts["connection"], 1)
        self.assertEqual(server.stored_tokens_plaintext(db), 0)
        again = server.encrypt_existing_tokens(db)
        self.assertEqual(again["connection"], 0)
        self.assertEqual(server.load_connection(db)["page_token"], "legacy-page")

    def test_pending_login_and_youtube_payloads_are_encrypted(self):
        db = memory_db()
        db.execute(
            """
            INSERT INTO pending_login
                (id, user_token, pages_json, created_at, workspace_id)
            VALUES (1, 'pending-secret', '{"pages": []}', '2026-01-01T00:00:00+00:00', 1)
            """
        )
        server.state_set(db, server.PENDING_YOUTUBE, '{"access_token": "yt-secret"}')
        db.commit()
        counts = server.encrypt_existing_tokens(db)
        self.assertEqual(counts["pending_login"], 1)
        self.assertEqual(counts["pending_youtube"], 1)
        row = db.execute("SELECT user_token, pages_json FROM pending_login WHERE id = 1").fetchone()
        self.assertTrue(row["user_token"].startswith(crypto.PREFIX))
        self.assertTrue(row["pages_json"].startswith(crypto.PREFIX))
        decrypted = server.decrypt_pending_login(row)
        self.assertEqual(decrypted["user_token"], "pending-secret")
        self.assertEqual(json.loads(decrypted["pages_json"]), {"pages": []})
        self.assertEqual(server.load_pending_youtube(db), {"access_token": "yt-secret"})

    def test_external_login_tokens_round_trip(self):
        db = memory_db()
        account_id = server.save_external_login(
            db, "youtube", "chan-1", "Channel", "handle", "access-secret",
            "2027-01-01T00:00:00+00:00", "refresh-secret", "person-1", "Person",
        )
        stored = db.execute(
            "SELECT page_token, user_token, refresh_token FROM connection WHERE id = ?",
            (account_id,),
        ).fetchone()
        for value in stored:
            self.assertTrue(value.startswith(crypto.PREFIX))
        rows = server.list_accounts(db, active_only=False)
        self.assertEqual(rows[0]["page_token"], "access-secret")
        self.assertEqual(rows[0]["refresh_token"], "refresh-secret")

    def test_passphrase_key_backup_round_trips(self):
        blob = crypto.export_key_blob("correct horse battery staple")
        self.assertEqual(
            crypto.import_key_blob(blob, "correct horse battery staple").strip(),
            self.key_file.read_text().strip(),
        )
        with self.assertRaises(ValueError):
            crypto.import_key_blob(blob, "wrong passphrase")


class DesignSystemTests(unittest.TestCase):
    """UI-001 theme and reusable component layer."""

    def test_theme_cookie_and_toggle(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
            finally:
                db.close()
            dark = FakeHandler(path="/", cookie="socreeel_theme=dark")
            server.Handler.do_GET(dark)
            self.assertEqual(dark.status, 200)
            self.assertIn('data-theme="dark"', dark.html)
            self.assertIn('action="/settings/theme"', dark.html)
            self.assertIn("Switch to Light theme", dark.html)
            light = FakeHandler(path="/")
            server.Handler.do_GET(light)
            self.assertIn('data-theme="light"', light.html)
            changed = FakeHandler(
                path="/settings/theme",
                body=urlencode({"theme": "dark", "next": "/schedule"}).encode(),
            )
            server.Handler.do_POST(changed)
            self.assertEqual(changed.status, 302)
            self.assertEqual(changed.location, "/schedule")
            headers = dict(changed.extra_headers)
            self.assertIn("socreeel_theme=dark", headers.get("Set-Cookie", ""))

    def test_design_tokens_and_reusable_classes_are_present(self):
        self.assertIn('html[data-theme="dark"]', server.SHELL_CSS)
        for name in (".ui-card", ".ui-button", ".ui-badge", ".ui-empty", ".ui-loading", ".ui-modal"):
            self.assertIn(name, server.SHELL_CSS)


class SecurityTests(unittest.TestCase):
    def test_security_headers_cover_the_browser(self):
        headers = dict(server.SECURITY_HEADERS)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("object-src 'none'", headers["Content-Security-Policy"])

    def test_auth_flags_can_come_from_the_env_file(self):
        old_enabled = auth.AUTH_ENABLED
        old_show = auth.SHOW_VERIFY_LINK
        try:
            with patch.dict(os.environ, {"SOCREEL_AUTH": "1", "SOCREEL_VERIFY_LINK": "1"}):
                auth.configure({})
            self.assertTrue(auth.enabled())
            self.assertTrue(auth.SHOW_VERIFY_LINK)
            with patch.dict(os.environ, {"SOCREEL_AUTH": "0", "SOCREEL_VERIFY_LINK": "0"}):
                auth.configure({})
            self.assertFalse(auth.enabled())
            self.assertFalse(auth.SHOW_VERIFY_LINK)
        finally:
            auth.AUTH_ENABLED = old_enabled
            auth.SHOW_VERIFY_LINK = old_show

    def test_origin_matching_tolerates_a_missing_proxy_port(self):
        self.assertTrue(auth.origin_ok("https://localhost:8000", "", "localhost"))
        self.assertTrue(auth.origin_ok("https://localhost:8000", "", "localhost:8000"))
        self.assertFalse(auth.origin_ok("https://localhost:8000", "", "localhost:9000"))

    def test_sec_fetch_site_is_authoritative(self):
        self.assertTrue(auth.origin_ok("https://evil.example", "", "localhost:8000", "same-origin"))
        self.assertFalse(auth.origin_ok("", "", "localhost:8000", "cross-site"))
        self.assertFalse(auth.origin_ok("https://evil.example", "", "localhost:8000", "cross-site"))

    def test_browser_upload_checks_the_bytes(self):
        with temp_media():
            image = server.save_upload(
                {"filename": "a.jpg", "data": b"\xff\xd8\xff\xe0" + b"0" * 20, "type": "image/jpeg"},
                validate=True,
            )
            video = server.save_upload(
                {"filename": "a.mp4", "data": b"\x00\x00\x00\x18ftypmp42" + b"0" * 8, "type": "video/mp4"},
                validate=True,
            )
            self.assertEqual(image[1], "image")
            self.assertEqual(video[1], "video")

    def test_browser_upload_rejects_disguised_content(self):
        with temp_media():
            with self.assertRaises(ValueError):
                server.save_upload(
                    {"filename": "a.jpg", "data": b"<html>not an image</html>", "type": "image/jpeg"},
                    validate=True,
                )
            with self.assertRaises(ValueError):
                server.save_upload(
                    {"filename": "a.mp4", "data": b"not a video", "type": "video/mp4"},
                    validate=True,
                )


class PublishJobTests(unittest.TestCase):
    """INF-002: publishing can run through the durable job queue."""

    def test_publish_due_job_claims_and_publishes(self):
        db = memory_db()
        save_sample_connection(db)
        post_id = server.insert_post(
            db, "Due job", None, None, None, ["facebook"],
            "2020-01-01T00:00:00+00:00", status="queued",
        )
        job_id = jobs.enqueue(
            db, 1, "publish_due", {}, dedupe_key="publish_due:test",
        )
        seen = []
        with patch("server.publish_claimed", side_effect=lambda _db, pid: seen.append(pid)):
            ran = jobs.run_once(db, server.JOB_HANDLERS, owner="test", limit=1)
        self.assertEqual(ran, 1)
        self.assertEqual(seen, [post_id])
        job = db.execute("SELECT status FROM job WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual(job["status"], "done")

    def test_publish_job_is_claimed_before_analytics(self):
        db = memory_db()
        jobs.enqueue(db, 1, "analytics_refresh", {})
        jobs.enqueue(db, 1, "publish_due", {})
        claimed = jobs.claim(db, owner="test", limit=1)
        self.assertEqual(claimed[0]["kind"], "publish_due")

    def test_publish_job_dedupe_key(self):
        db = memory_db()
        first = jobs.enqueue(db, 1, "publish_due", {}, dedupe_key="publish_due:minute")
        second = jobs.enqueue(db, 1, "publish_due", {}, dedupe_key="publish_due:minute")
        self.assertEqual(first, second)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM job").fetchone()[0], 1)


class JobTests(unittest.TestCase):
    """Durable job claims, leases, retries, and deduplication."""

    def test_enqueue_is_deduplicated(self):
        db = memory_db()
        first = jobs.enqueue(db, 1, "analytics_refresh", {"account_id": 1}, dedupe_key="a:1")
        second = jobs.enqueue(db, 1, "analytics_refresh", {"account_id": 1}, dedupe_key="a:1")
        self.assertEqual(first, second)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM job").fetchone()[0], 1)

    def test_one_claim_wins_and_complete_clears_it(self):
        db = memory_db()
        job_id = jobs.enqueue(db, 1, "test", {})
        first = jobs.claim(db, owner="one")
        second = jobs.claim(db, owner="two")
        self.assertEqual([item["id"] for item in first], [job_id])
        self.assertEqual(second, [])
        jobs.complete(db, job_id, "one")
        row = db.execute("SELECT status, lease_owner FROM job WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual((row["status"], row["lease_owner"]), ("done", ""))

    def test_expired_lease_is_recovered(self):
        db = memory_db()
        when = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
        job_id = jobs.enqueue(db, 1, "test", {}, run_at=when)
        claimed = jobs.claim(db, owner="one", now=when)
        self.assertEqual(len(claimed), 1)
        jobs.recover(db, now=when + timedelta(hours=2))
        again = jobs.claim(db, owner="two", now=when + timedelta(hours=2))
        self.assertEqual([item["id"] for item in again], [job_id])
        row = db.execute("SELECT attempts FROM job WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual(row["attempts"], 2)

    def test_failure_retries_then_stops_at_the_limit(self):
        db = memory_db()
        job_id = jobs.enqueue(db, 1, "test", {}, max_attempts=2)
        jobs.claim(db, owner="one")
        jobs.fail(db, job_id, "one", "temporary", retry=True)
        row = db.execute("SELECT status FROM job WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "queued")
        db.execute("UPDATE job SET run_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (job_id,))
        db.commit()
        jobs.claim(db, owner="one")
        jobs.fail(db, job_id, "one", "still broken", retry=True)
        row = db.execute("SELECT status, last_error FROM job WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIn("still broken", row["last_error"])

    def test_health_reports_job_counts(self):
        with isolated_app():
            db = server.connect_db()
            try:
                jobs.enqueue(db, 1, "test", {})
            finally:
                db.close()
            health = server.health_payload()
            self.assertEqual(health["jobs"].get("queued"), 1)

    def test_analytics_job_runs_through_the_worker(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        job_id = jobs.enqueue(db, 1, "analytics_refresh", {"account_id": account_id})
        with patch("server.fetch_analytics", return_value={"facebook": {}, "instagram": None, "errors": []}):
            self.assertEqual(jobs.run_once(db, server.JOB_HANDLERS, owner="one"), 1)
        row = db.execute("SELECT status FROM job WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "done")


class CatchUpTests(unittest.TestCase):
    """Missed posts are held, not published in a burst, unless configured."""

    def test_catch_up_is_off_by_default(self):
        db = memory_db()
        post_id = server.insert_post(db, "late", None, None, None, ["facebook"], "2020-01-01T00:00:00+00:00")
        self.assertEqual(server.catch_up_overdue(db, minutes=0), [])
        self.assertEqual(
            db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()["status"],
            "queued",
        )

    def test_only_late_posts_are_held(self):
        db = memory_db()
        now = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
        moment = now.replace(microsecond=0).isoformat()
        old = server.insert_post(
            db, "old", None, None, None, ["facebook"],
            (now - timedelta(hours=3)).replace(microsecond=0).isoformat(),
        )
        recent = server.insert_post(
            db, "recent", None, None, None, ["facebook"],
            (now - timedelta(minutes=10)).replace(microsecond=0).isoformat(),
        )
        future = server.insert_post(
            db, "future", None, None, None, ["facebook"],
            (now + timedelta(hours=2)).replace(microsecond=0).isoformat(),
        )
        self.assertEqual(server.catch_up_overdue(db, minutes=60, moment=moment), [old])
        rows = {
            row["id"]: row["status"]
            for row in db.execute("SELECT id, status FROM post WHERE id IN (?, ?, ?)", (old, recent, future))
        }
        self.assertEqual(rows[old], "failed")
        self.assertEqual(rows[recent], "queued")
        self.assertEqual(rows[future], "queued")
        held = db.execute("SELECT status, error, error_kind FROM delivery WHERE post_id = ?", (old,)).fetchone()
        self.assertEqual(held["status"], "failed")
        self.assertEqual(held["error_kind"], "permanent")
        self.assertIn("stopped", held["error"])


class QualityGateTests(unittest.TestCase):
    """A reel that fails QC is held, cannot be scheduled, and keeps a report."""

    def _draft(self, db, name="dddddddddddddddd.mp4"):
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "A reel", name, "video", None, ["instagram"], future, status="draft", account_id=1
        )
        (server.MEDIA_DIR / name).write_bytes(b"video")
        return post_id

    def _failed_report(self):
        report = server.empty_face_report()
        report["state"] = "failed"
        report["note"] = "Too much of this reel looks bad, so the video was left as it is."
        report["reasons"] = [{"code": "too_broken", "text": "Too much of this reel showed two people or a broken face, so the edits could not rescue it."}]
        report["checks"] = {"face": {"state": "failed", "note": report["note"], "cuts": [], "looks": {"planned": 12, "used": 12, "unchecked": 0}}}
        report["duration_before"] = 20.0
        report["duration_after"] = 20.0
        return report

    def test_a_failed_face_check_holds_the_reel_and_blocks_queueing(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                with patch("server.inspect_reel", return_value=self._failed_report()), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 40)]), patch(
                    "server.speech_excerpt", return_value=None
                ):
                    note = server.prepare_draft(db, post_id, asker=lambda prompt, images: {
                        "frame": 0, "hook": "Hi", "caption": "There", "tags": []
                    })
                self.assertIn("Held by QC", note)
                row = db.execute("SELECT status, qc_state, prepare_note FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(row["status"], "draft")
                self.assertEqual(row["qc_state"], "failed")
                self.assertIn("Held by QC", row["prepare_note"])
                report = server.latest_qc_report(db, post_id)
                self.assertEqual(report["state"], "failed")
                self.assertIn("could not rescue", report["summary"])
                queued, skipped = server.queue_drafts(db, [post_id])
                self.assertEqual(queued, [])
                self.assertIn("Held by QC", skipped[0]["error"])
                marked, skipped = server.mark_drafts(db, [post_id], "trial_keep")
                self.assertEqual(marked, [])
                self.assertIn("Held by QC", skipped[0]["error"])
                db.execute("UPDATE post SET status = 'queued', publish_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (post_id,))
                db.commit()
                self.assertEqual(server.claim_due(db, server.now_iso()), [])
            finally:
                db.close()

    def test_held_reels_move_out_of_the_draft_strip(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = self._draft(db)
                report = self._failed_report()
                server.save_qc_report(db, post_id, report)
            finally:
                db.close()
            page = FakeHandler(path="/studio")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn('id="held"', page.html)
            self.assertIn("Held by QC", page.html)
            self.assertIn('name="action" value="qc_keep"', page.html)
            self.assertIn('name="action" value="qc_retry"', page.html)
            self.assertIn(f'href="/studio?draft={post_id}"', page.html)
            self.assertNotIn(f'<input type="checkbox" name="post_id" value="{post_id}"', page.html)

    def test_the_report_explains_the_hold_and_can_be_downloaded(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = self._draft(db)
                server.save_qc_report(db, post_id, self._failed_report())
                stored = server.latest_qc_report(db, post_id)
            finally:
                db.close()
            html = server.render_qc_report(stored, post_id)
            self.assertIn("Quality check", html)
            self.assertIn("Held", html)
            self.assertIn("could not rescue", html)
            self.assertIn("One face", html)
            self.assertIn("Failed", html)
            self.assertIn('download="qc-%d.json"' % post_id, html)
            self.assertIn("data:application/json", html)
            nasty = self._failed_report()
            nasty["reasons"] = [{"code": "x", "text": "<script>alert(1)</script>"}]
            stored2 = dict(stored)
            stored2["payload_json"] = json.dumps(nasty)
            shown = server.render_qc_report(stored2, post_id)
            self.assertIn("&lt;script&gt;", shown)
            self.assertNotIn("<script>alert", shown)

    def test_keeping_anyway_restores_the_draft(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                server.save_qc_report(db, post_id, self._failed_report())
            finally:
                db.close()
            fake = Recorder()
            server.Handler.handle_planner_settings(fake, {
                "action": ["qc_keep"], "post_id": [str(post_id)], "next": ["/studio"],
            })
            self.assertEqual(fake.location, "/studio")
            db = server.connect_db()
            try:
                row = db.execute("SELECT status, qc_state, prepare_note FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(row["qc_state"], "passed")
                self.assertIn("Kept despite", row["prepare_note"])
                self.assertEqual(row["status"], "queued")
                delivery = db.execute(
                    "SELECT status FROM delivery WHERE post_id = ?", (post_id,)
                ).fetchone()
                self.assertEqual(delivery["status"], "queued")
                audit = db.execute(
                    "SELECT action FROM audit_log WHERE action = 'qc_keep' AND target = ?",
                    (str(post_id),),
                ).fetchone()
                self.assertIsNotNone(audit)
            finally:
                db.close()

    def test_check_again_returns_the_reel_to_drafts(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                server.save_qc_report(db, post_id, self._failed_report())
            finally:
                db.close()
            fake = Recorder()
            with patch("server.start_draft_check", return_value=True) as started:
                server.Handler.handle_planner_settings(fake, {
                    "action": ["qc_retry"], "post_id": [str(post_id)], "next": ["/studio"],
                })
            self.assertTrue(started.called)
            self.assertEqual(fake.location, "/studio")
            db = server.connect_db()
            try:
                row = db.execute("SELECT qc_state, prepare_note FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(row["qc_state"], "")
                self.assertIn("Checking this reel again", row["prepare_note"])
            finally:
                db.close()

    def test_rechecking_withdraws_a_queued_reel_that_fails(self):
        with isolated_app():
            db = server.connect_db()
            try:
                name = "eeeeeeeeeeeeeeee.mp4"
                future = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
                post_id = server.insert_post(
                    db, "Queued reel", name, "video", None, ["instagram"], future,
                    status="queued", account_id=1,
                )
                (server.MEDIA_DIR / name).write_bytes(b"video")
                server.mark_delivery(db, post_id, "instagram", "queued")
                db.commit()
                with patch("server.inspect_reel", return_value=self._failed_report()), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.reel_frame_hash", return_value=""), patch(
                    "server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 40)]
                ):
                    outcome, note = server.recheck_queued_post(db, post_id, asker=lambda prompt, images: {"matches": True})
                self.assertEqual(outcome, "held")
                self.assertIn("Held by QC", note)
                row = db.execute("SELECT status, qc_state, prepare_note FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(row["status"], "draft")
                self.assertEqual(row["qc_state"], "failed")
                delivery = db.execute(
                    "SELECT status FROM delivery WHERE post_id = ?", (post_id,)
                ).fetchone()
                self.assertEqual(delivery["status"], "cancelled")
                self.assertEqual(server.latest_qc_report(db, post_id)["state"], "failed")
            finally:
                db.close()

    def test_sequence_review_flags_tiles_and_counts_the_budget(self):
        import cv2
        import numpy as np
        frames = []
        for index in range(6):
            image = np.full((240, 140, 3), 40 + index * 10, dtype=np.uint8)
            ok, buffer = cv2.imencode(".jpg", image)
            frames.append(buffer.tobytes())
        kinds = ["odd", "odd", "odd", "clear", "clear", "clear"]
        seen = []

        def ask(sheet, count):
            seen.append(count)
            return [0]

        flags, unchecked, reviewed, sheets, errors = server.judge_sequences(kinds, frames, ask, 24)
        self.assertEqual(seen, [3, 3])
        self.assertEqual(unchecked, 0)
        self.assertTrue(flags[0])
        self.assertFalse(flags[1])
        self.assertEqual(len(sheets), 2)
        self.assertEqual(sorted(reviewed), [0, 1, 2, 3, 4, 5])
        self.assertIn(b"\xff\xd8", sheets[0])

    def test_an_odd_frame_can_be_found_on_a_clear_audit_sheet(self):
        import cv2
        import numpy as np
        frames = []
        for index in range(6):
            image = np.full((240, 140, 3), 90, dtype=np.uint8)
            ok, buffer = cv2.imencode(".jpg", image)
            frames.append(buffer.tobytes())
        kinds = ["clear", "clear", "clear", "clear", "clear", "clear"]
        flags, unchecked, reviewed, sheets, errors = server.judge_sequences(
            kinds, frames, lambda sheet, count: [0], 24,
        )
        self.assertTrue(flags[0])
        self.assertEqual(unchecked, 0)
        self.assertEqual(len(sheets), 1)
        self.assertEqual(reviewed, [0, 2, 4])

    def test_a_shape_jump_between_frames_is_flagged(self):
        def face(points, box=(10, 10, 80, 80)):
            return {"points": points, "box": box, "vector": None, "area": 6400, "clear": True}

        base = [(30, 30), (45, 30), (38, 42), (30, 50), (46, 50)]
        moved = [(30, 30), (45, 30), (38, 42), (22, 58), (54, 58)]
        steady = [[face(base)], [face([(x + 1, y) for x, y in base])], [face(moved)], [face([(x + 1, y) for x, y in moved])]]
        flagged = server.temporal_face_jitter(steady)
        self.assertIn(2, flagged)
        self.assertNotIn(1, flagged)
        self.assertEqual(server.temporal_face_jitter([]), set())

    def test_a_face_embedding_model_is_used_when_present(self):
        import numpy as np

        class Net:
            def setInput(self, blob):
                self.blob = blob

            def forward(self):
                return np.array([[3.0, 4.0]], dtype=np.float32)

        chip = np.zeros((112, 112, 3), dtype=np.uint8)
        with patch("server.face_embedding_net", return_value=Net()):
            vector = server.face_embedding(chip)
        self.assertAlmostEqual(vector[0], 0.6, places=5)
        self.assertAlmostEqual(vector[1], 0.8, places=5)
        with patch("server.face_embedding_net", return_value=None):
            self.assertIsNone(server.face_embedding(chip))

    def test_the_untouched_copy_is_kept_only_when_the_reel_is_edited(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
                with patch("server.inspect_reel", return_value=pass_report()), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 40)]), patch(
                    "server.speech_excerpt", return_value=None
                ):
                    server.prepare_draft(db, post_id, asker=lambda prompt, images: {
                        "frame": 0, "hook": "Hi", "caption": "There", "tags": []
                    })
                clean = db.execute("SELECT source_media FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(clean["source_media"], "")
                self.assertEqual(len(list(server.MEDIA_DIR.glob("*.mp4"))), 1)
                cut = pass_report("Cut 2 seconds that showed two people or a broken face.")
                cut["cuts"] = [[1.0, 3.0]]
                with patch("server.inspect_reel", return_value=cut), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 40)]), patch(
                    "server.speech_excerpt", return_value=None
                ):
                    server.prepare_draft(db, post_id, asker=lambda prompt, images: {
                        "frame": 0, "hook": "Hi", "caption": "There", "tags": []
                    })
                edited = db.execute("SELECT source_media FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertTrue(edited["source_media"])
                self.assertTrue((server.MEDIA_DIR / edited["source_media"]).is_file())
            finally:
                db.close()

    def test_replacing_the_media_clears_the_untouched_copy(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                row = db.execute("SELECT * FROM post WHERE id = ?", (post_id,)).fetchone()
                source = server.ensure_source_media(db, row)
                self.assertIsNotNone(source)
                self.assertTrue(source.is_file())
                server.update_saved_post(
                    db, post_id, "cap", "ffffffffffffffff.mp4", "video", None,
                    ["instagram"], server.now_iso(), "", "draft",
                )
                self.assertEqual(
                    db.execute("SELECT source_media FROM post WHERE id = ?", (post_id,)).fetchone()["source_media"],
                    "",
                )
                self.assertFalse(source.is_file())
            finally:
                db.close()

    def test_analytics_counts_held_reels_separately(self):
        with isolated_app():
            db = server.connect_db()
            try:
                save_sample_connection(db)
                post_id = self._draft(db)
                server.save_qc_report(db, post_id, self._failed_report())
            finally:
                db.close()
            home = FakeHandler(path="/")
            server.Handler.do_GET(home)
            self.assertEqual(home.status, 200)
            self.assertIn("1 reel held by QC", home.html)
            self.assertIn('href="/studio#held"', home.html)


    def test_a_real_reel_is_kept_or_held_by_the_review(self):
        if subprocess.run(["ffmpeg", "-version"], check=False, capture_output=True).returncode != 0:
            self.skipTest("ffmpeg is not available")
        with temp_media() as media:
            clip = media / "aaaaaaaaaaaaaaaa.mp4"
            made = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=gray:s=320x240:d=3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    str(clip),
                ],
                check=False,
                capture_output=True,
            )
            self.assertEqual(made.returncode, 0, made.stderr[-300:])
            clean = server.inspect_reel(clip, ask_sequence=lambda sheet, count: [])
            self.assertEqual(clean["state"], "passed")
            self.assertGreaterEqual(clean["samples"], 4)
            self.assertEqual(clean["cuts"], [])
            broken = server.inspect_reel(
                clip, ask_sequence=lambda sheet, count: list(range(count)),
            )
            self.assertEqual(broken["state"], "failed")
            self.assertIn("could not rescue", broken["reasons"][0]["text"])
            self.assertTrue(broken["bad_ms"])
            one = server.inspect_reel(clip, ask_sequence=lambda sheet, count: [0])
            self.assertEqual(one["state"], "review")
            self.assertIn(one["reasons"][0]["code"], {"frames", "jitter"})

    def test_the_planning_panel_points_at_a_held_reel_and_its_report(self):
        db = memory_db()
        future = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0).isoformat()
        post_id = server.insert_post(
            db, "Held reel", None, "video", None, ["instagram"], future, status="draft", account_id=1
        )
        server.save_qc_report(db, post_id, self._failed_report())
        rows = server.list_posts(db)
        html = server.render_schedule(rows, selected_id=post_id)
        self.assertIn("Held by QC", html)
        self.assertIn(f'href="/studio?draft={post_id}"', html)
        self.assertIn("Open the report", html)

    def test_a_held_reel_cannot_be_published_after_a_claim(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                db.execute(
                    "UPDATE post SET status = 'publishing', qc_state = 'failed' WHERE id = ?",
                    (post_id,),
                )
                db.commit()
                server.publish_claimed(db, post_id)
                row = db.execute("SELECT status FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(row["status"], "draft")
            finally:
                db.close()


    def test_checking_a_draft_again_writes_a_new_verdict(self):
        with isolated_app():
            db = server.connect_db()
            try:
                post_id = self._draft(db)
                with patch("server.inspect_reel", return_value=self._failed_report()), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.reel_frame_hash", return_value=""), patch(
                    "server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 40)]
                ):
                    outcome, note = server.check_draft_post(db, post_id, asker=lambda prompt, images: {"matches": True})
                self.assertEqual(outcome, "held")
                self.assertIn("Held by QC", note)
                row = db.execute("SELECT status, qc_state FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual((row["status"], row["qc_state"]), ("draft", "failed"))
                self.assertEqual(server.latest_qc_report(db, post_id)["state"], "failed")
                with patch("server.inspect_reel", return_value=pass_report()), patch(
                    "server.trim_edge_silence", return_value=""
                ), patch("server.reel_frame_hash", return_value=""), patch(
                    "server.grab_frames", return_value=[(1000, b"\xff\xd8" + b"a" * 40)]
                ):
                    outcome, note = server.check_draft_post(db, post_id, asker=lambda prompt, images: {"matches": True})
                self.assertEqual(outcome, "checked")
                row = db.execute("SELECT qc_state FROM post WHERE id = ?", (post_id,)).fetchone()
                self.assertEqual(row["qc_state"], "passed")
                queued, skipped = server.queue_drafts(db, [post_id])
                self.assertEqual(queued, [post_id])
            finally:
                db.close()


    def test_cover_candidates_are_reviewed_before_choosing(self):
        import cv2
        import numpy as np
        frames = []
        for index in range(3):
            image = np.full((240, 140, 3), 60 + index * 20, dtype=np.uint8)
            ok, buffer = cv2.imencode(".jpg", image)
            frames.append((index * 1000, buffer.tobytes()))
        self.assertEqual(
            server.review_cover_frames(frames, ask_sequence=lambda sheet, count: [1]), {1}
        )
        self.assertEqual(
            server.review_cover_frames(frames, ask_sequence=lambda sheet, count: []), set()
        )
        self.assertEqual(
            server.review_cover_frames([(0, b"nope")], lambda sheet, count: [0]), set()
        )


    def test_an_unchecked_reel_is_a_review_never_a_hold(self):
        state, reasons = server.face_report_state("keep", 10, 10, 0, 0, 10.0, 10.0, errors=10)
        self.assertEqual(state, "review")
        self.assertEqual(reasons[0]["code"], "model_unreachable")
        self.assertIn("stays queued", reasons[0]["text"])
        state, reasons = server.face_report_state("keep", 10, 10, 0, 0, 10.0, 10.0, errors=0)
        self.assertEqual(state, "review")
        self.assertEqual(reasons[0]["code"], "not_fully_checked")
        failed, reasons = server.face_report_state("leave", 0, 10, 0, 0, 10.0, 10.0)
        self.assertEqual(failed, "failed")
        self.assertEqual(reasons[0]["code"], "too_broken")
        short, reasons = server.face_report_state("cut", 0, 10, 0, 2, 10.0, 1.0)
        self.assertEqual(short, "failed")
        self.assertEqual(reasons[0]["code"], "too_short")



class AnalyticsRatesTests(unittest.TestCase):
    def _stat(self, db, account_id, network, remote_id, posted_at, **fields):
        columns = ["account_id", "workspace_id", "network", "remote_id", "posted_at", "fetched_at"]
        values = [account_id, 1, network, remote_id, posted_at, server.now_iso()]
        for key, value in fields.items():
            columns.append(key)
            values.append(value)
        db.execute(
            f"INSERT INTO post_stat ({', '.join(columns)}) VALUES ({', '.join('?' for _ in values)})",
            tuple(values),
        )

    def test_summary_rates_and_missing_denominators(self):
        rows = [
            {"reach": 1000, "views": 2000, "likes": 50, "comments": 10, "saves": 20,
             "shares": 5, "skip_rate": 0.4, "follows": 8},
            {"reach": 500, "views": 1000, "likes": 10, "comments": 0, "saves": 5,
             "shares": 0, "skip_rate": 40, "follows": 2},
        ]
        summary = server.analytics_summary(rows)
        self.assertAlmostEqual(summary["engagement"], 6.6667, places=3)
        self.assertAlmostEqual(summary["save_rate"], 1.6667, places=3)
        self.assertAlmostEqual(summary["share_rate"], 0.3333, places=3)
        self.assertAlmostEqual(summary["follows_per_1k"], 3.3333, places=3)
        self.assertAlmostEqual(summary["hook"], 60.0, places=3)
        self.assertEqual(summary["reach_posts"], 2)
        bare = server.analytics_summary([
            {"reach": 0, "views": 0, "likes": 3, "comments": 1, "saves": 0, "shares": 0,
             "skip_rate": None, "follows": None},
        ])
        self.assertIsNone(bare["engagement"])
        self.assertIsNone(bare["save_rate"])
        self.assertIsNone(bare["follows_per_1k"])
        self.assertIsNone(bare["hook"])
        by_views = server.analytics_summary([
            {"reach": 0, "views": 1000, "likes": 30, "comments": 10, "saves": 10,
             "shares": 0, "skip_rate": None, "follows": 2},
        ])
        self.assertEqual(by_views["denominator"], "views")
        self.assertAlmostEqual(by_views["engagement"], 5.0, places=3)

    def test_rates_compare_the_previous_window(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        now = datetime.now(timezone.utc)
        recent = (now - timedelta(days=5)).replace(microsecond=0).isoformat()
        older = (now - timedelta(days=40)).replace(microsecond=0).isoformat()
        self._stat(db, account_id, "instagram", "new", recent, reach=1000, views=2000,
                   likes=50, comments=10, saves=20, shares=5, skip_rate=0.4, follows=8)
        self._stat(db, account_id, "instagram", "old", older, reach=1000, views=1000,
                   likes=10, comments=0, saves=5, shares=0, skip_rate=0.6, follows=2)
        db.commit()
        rates = server.analytics_rates(db, account_id, 30, "instagram")
        self.assertEqual(len(rates["rows"]), 1)
        row = rates["rows"][0]
        self.assertEqual(row["label"], "Instagram")
        self.assertEqual(row["current"]["posts"], 1)
        self.assertEqual(row["previous"]["posts"], 1)
        self.assertAlmostEqual(row["current"]["engagement"], 8.5, places=2)
        self.assertAlmostEqual(row["previous"]["engagement"], 1.5, places=2)
        self.assertGreater(row["current"]["engagement"], row["previous"]["engagement"])
        # A network with no post metrics is named instead of shown as a row of dashes.
        self._stat(db, account_id, "facebook", "fb1", recent, likes=2, comments=0)
        db.commit()
        both = server.analytics_rates(db, account_id, 30, "")
        self.assertEqual([item["network"] for item in both["rows"]], ["instagram"])
        self.assertIn("Facebook", both["missing"])
        rendered = server.render_rate_snapshot(both)
        self.assertIn("did not return post reach or views", rendered)
        db.close()

    def test_length_buckets_group_reels_and_count_unknown(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        now = datetime.now(timezone.utc)
        day = (now - timedelta(days=2)).replace(microsecond=0).isoformat()
        self._stat(db, account_id, "instagram", "a", day, media_kind="reel", duration_ms=20000,
                   views=1000, reach=800, avg_watch_ms=10000, likes=20, comments=2,
                   saves=4, shares=1, skip_rate=0.5, follows=3)
        self._stat(db, account_id, "instagram", "b", day, media_kind="reel", duration_ms=35000,
                   views=2000, reach=1600, avg_watch_ms=17500, likes=30, comments=4,
                   saves=6, shares=2, skip_rate=0.4, follows=5)
        self._stat(db, account_id, "instagram", "c", day, media_kind="reel", duration_ms=60000,
                   views=3000, reach=2400, avg_watch_ms=30000, likes=40, comments=6,
                   saves=8, shares=3, skip_rate=0.3, follows=7)
        self._stat(db, account_id, "instagram", "d", day, media_kind="reel", duration_ms=None,
                   views=500, reach=400, likes=1, comments=0, saves=0, shares=0)
        db.commit()
        buckets = server.analytics_length_buckets(db, account_id, 30, "instagram")
        self.assertEqual(buckets["excluded"], 1)
        by_label = {row["label"]: row for row in buckets["rows"]}
        self.assertEqual(by_label["Under 30s"]["reels"], 1)
        self.assertEqual(by_label["30–45s"]["reels"], 1)
        self.assertEqual(by_label["45s+"]["reels"], 1)
        self.assertAlmostEqual(by_label["Under 30s"]["watch_through"], 50.0, places=1)
        self.assertAlmostEqual(by_label["45s+"]["watch_through"], 50.0, places=1)
        self.assertAlmostEqual(by_label["Under 30s"]["avg_views"], 1000.0, places=1)
        db.close()

    def test_rendering_rates_and_buckets(self):
        rates = {
            "days": 30,
            "rows": [{
                "label": "Instagram",
                "current": {"posts": 12, "reach_posts": 10, "engagement": 6.6,
                            "save_rate": 1.2, "share_rate": 0.4, "follows_per_1k": 3.1,
                            "hook": 62.0},
                "previous": {"posts": 10, "reach_posts": 9, "engagement": 5.4,
                             "save_rate": 1.0, "share_rate": 0.5, "follows_per_1k": 3.0,
                             "hook": 60.0},
            }],
        }
        html = server.render_rate_snapshot(rates)
        self.assertIn("Rates, last 30 days", html)
        self.assertIn("6.6%", html)
        self.assertIn("rate-delta up", html)
        self.assertIn("rate-delta down", html)
        self.assertIn("Hook retention", html)
        self.assertEqual(server.render_rate_snapshot({}), "")

        buckets = {
            "days": 30,
            "excluded": 2,
            "rows": [
                {"label": "Under 30s", "reels": 2, "avg_views": 900.0,
                 "watch_through": 51.0, "skip": 40.0, "engagement": 5.0},
                {"label": "30–45s", "reels": 4, "avg_views": 1800.0,
                 "watch_through": 48.0, "skip": 35.0, "engagement": 6.0},
                {"label": "45s+", "reels": 0, "avg_views": None,
                 "watch_through": None, "skip": None, "engagement": None},
            ],
        }
        html = server.render_length_buckets(buckets)
        self.assertIn("By reel length, last 30 days", html)
        self.assertIn("Under 30s", html)
        self.assertIn("small sample", html)
        self.assertIn("2 reels left out because the length is unknown.", html)
        self.assertEqual(server.render_length_buckets({"rows": []}), "")

    def test_history_is_kept_for_two_years(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=400)).replace(microsecond=0).isoformat()
        ancient = (now - timedelta(days=800)).replace(microsecond=0).isoformat()
        db.execute(
            "INSERT INTO post_stat (account_id, workspace_id, network, remote_id, posted_at, fetched_at) "
            "VALUES (?, 1, 'instagram', 'old', ?, ?), (?, 1, 'instagram', 'ancient', ?, ?)",
            (account_id, old, server.now_iso(), account_id, ancient, server.now_iso()),
        )
        db.execute(
            "INSERT INTO metric_point (fetched_at, network, followers, views, account_id, workspace_id) "
            "VALUES (?, 'instagram', 10, 5, ?, 1), (?, 'instagram', 10, 5, ?, 1)",
            (old, account_id, ancient, account_id),
        )
        db.commit()
        server.record_post_stats(db, {}, account_id)
        server.record_metric_points(db, {}, account_id)
        ids = {row["remote_id"] for row in db.execute("SELECT remote_id FROM post_stat").fetchall()}
        self.assertIn("old", ids)
        self.assertNotIn("ancient", ids)
        points = db.execute("SELECT COUNT(*) AS n FROM metric_point").fetchone()["n"]
        self.assertEqual(points, 1)
        db.close()

    def test_home_shows_rates_and_length_buckets(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                now = datetime.now(timezone.utc)
                day = (now - timedelta(days=2)).replace(microsecond=0).isoformat()
                payload = {
                    "facebook": {"followers": 10, "errors": []},
                    "instagram": {"followers": 20, "errors": []},
                    "errors": [],
                }
                db.execute(
                    "INSERT INTO metric_snapshot (id, payload_json, fetched_at) VALUES (1, ?, ?)",
                    (json.dumps(payload), server.now_iso()),
                )
                db.execute(
                    """INSERT INTO post_stat (account_id, workspace_id, network, remote_id,
                           posted_at, caption, views, reach, likes, comments, saves, shares,
                           avg_watch_ms, skip_rate, follows, media_kind, duration_ms, fetched_at)
                       VALUES (?, 1, 'instagram', 'r1', ?, 'One', 2000, 1500, 40, 5, 8, 3,
                               12000, 0.4, 6, 'reel', 25000, ?)""",
                    (account_id, day, server.now_iso()),
                )
                db.commit()
            finally:
                db.close()
            page = FakeHandler(path="/?range=30&network=instagram")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Rates, last 30 days", page.html)
            self.assertIn("By reel length, last 30 days", page.html)
            self.assertIn("Hook retention", page.html)
            self.assertIn("Under 30s", page.html)


    def test_watch_through_falls_back_to_total_watch_time(self):
        db = memory_db()
        account_id = save_sample_connection(db)
        day = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
        self._stat(db, account_id, "instagram", "w1", day, media_kind="reel",
                   duration_ms=30000, views=1000, watch_ms=15000000, reach=800,
                   likes=10, comments=1, saves=2, shares=1, skip_rate=0.4)
        db.commit()
        buckets = server.analytics_length_buckets(db, account_id, 30, "instagram")
        by_label = {row["label"]: row for row in buckets["rows"]}
        self.assertEqual(by_label["30–45s"]["reels"], 1)
        self.assertAlmostEqual(by_label["30–45s"]["watch_through"], 50.0, places=1)
        db.close()



class RedesignTests(unittest.TestCase):
    def _app(self):
        db = server.connect_db()
        account_id = save_sample_connection(db)
        now = datetime.now(timezone.utc)
        soon = (now + timedelta(hours=6)).replace(microsecond=0).isoformat()
        later = (now + timedelta(days=2)).replace(microsecond=0).isoformat()
        failed = server.insert_post(db, "Failed reel", None, "video", None, ["instagram"], soon,
                                   status="queued", account_id=account_id)
        db.execute("UPDATE post SET status = 'failed' WHERE id = ?", (failed,))
        held = server.insert_post(db, "Held reel", None, "video", None, ["instagram"], later,
                                  status="draft", account_id=account_id)
        server.save_qc_report(db, held, server.empty_face_report() | {
            "state": "failed", "reasons": [{"code": "too_broken", "text": "Too broken."}],
        })
        upcoming = server.insert_post(db, "Upcoming reel", None, "video", None, ["instagram"], soon,
                                      status="queued", account_id=account_id)
        draft = server.insert_post(db, "Draft reel", None, "video", None, ["instagram"], later,
                                   status="draft", account_id=account_id)
        start = (now - timedelta(days=5)).replace(microsecond=0).isoformat()
        db.execute(
            """INSERT INTO post_stat (account_id, workspace_id, network, remote_id, posted_at, caption,
                   views, reach, likes, comments, saves, shares, avg_watch_ms, skip_rate, follows,
                   media_kind, duration_ms, fetched_at)
               VALUES (?, 1, 'instagram', 'r1', ?, 'Beach reel', 10000, 8000, 400, 20, 60, 5, 12000,
                       0.4, 12, 'reel', 20000, ?),
                      (?, 1, 'instagram', 'r2', ?, 'City reel', 2000, 1600, 60, 4, 8, 1, 9000,
                       0.6, 2, 'reel', 30000, ?)""",
            (account_id, start, server.now_iso(), account_id, start, server.now_iso()),
        )
        db.execute(
            "INSERT INTO metric_snapshot (id, payload_json, fetched_at) VALUES (?, ?, ?)",
            (account_id, json.dumps({"instagram": {"followers": 20402, "errors": []},
                                     "facebook": {"errors": []}, "errors": []}), server.now_iso()),
        )
        db.execute(
            "INSERT INTO metric_point (fetched_at, network, followers, views, interactions, reach, account_id, workspace_id) "
            "VALUES (?, 'instagram', 20300, 100, 10, 90, ?, 1), (?, 'instagram', 20402, 120, 12, 100, ?, 1)",
            (start, account_id, server.now_iso(), account_id),
        )
        db.execute(
            "INSERT INTO comment_hold (comment_id, account_id, network, remote_id, kind, body, author, created_at) "
            "VALUES ('c1', ?, 'instagram', 'r1', 'question', 'How?', 'friend', ?)",
            (account_id, server.now_iso()),
        )
        db.commit()
        db.close()
        return account_id, failed, held, upcoming, draft

    def test_today_shows_needs_next_and_last_30_days(self):
        with isolated_app():
            self._app()
            page = FakeHandler(path="/")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("Good ", page.html)
            self.assertIn("failed to publish", page.html)
            self.assertIn("held by QC", page.html)
            self.assertIn("waiting for you", page.html)
            self.assertIn("Up next", page.html)
            self.assertIn("Upcoming reel", page.html)
            self.assertIn("Last 30 days", page.html)
            self.assertIn("Beach reel", page.html)
            self.assertIn('href="/insights"', page.html)

    def test_pipeline_has_clips_review_and_scheduled(self):
        with isolated_app():
            self._app()
            page = FakeHandler(path="/pipeline")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("<h1>Pipeline</h1>", page.html)
            self.assertIn("Page defaults:", page.html)
            self.assertIn("<h2>Clips</h2>", page.html)
            self.assertIn("<h2>Review</h2>", page.html)
            self.assertIn("<h2>Scheduled</h2>", page.html)
            self.assertIn('name="action" value="prepare"', page.html)
            self.assertIn('name="action" value="queue"', page.html)
            self.assertIn("Draft reel", page.html)
            self.assertIn("Held by QC", page.html)

    def test_review_one_reel_at_a_time(self):
        with isolated_app():
            _, _failed, _held, _upcoming, draft = self._app()
            page = FakeHandler(path="/review")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("<h1>Review</h1>", page.html)
            self.assertIn("1 of 1", page.html)
            self.assertIn("Approve and schedule", page.html)
            self.assertIn(">Skip<", page.html)
            self.assertIn(f'name="post_id" value="{draft}"', page.html)

    def test_settings_hub_links_every_surface(self):
        with isolated_app():
            self._app()
            page = FakeHandler(path="/settings")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("<h1>Settings</h1>", page.html)
            for href in ("/connections", "/approvals", "/reports", "/queue", "/library",
                         "/settings/brand", "/settings/plan", "/settings/activity"):
                self.assertIn(f'href="{href}"', page.html)

    def test_insights_lists_reels_against_the_median(self):
        with isolated_app():
            self._app()
            page = FakeHandler(path="/insights?range=30&network=instagram")
            server.Handler.do_GET(page)
            self.assertEqual(page.status, 200)
            self.assertIn("<h1>Insights</h1>", page.html)
            self.assertIn("Reels, last 30 days", page.html)
            self.assertIn("vs median", page.html)
            self.assertIn("Beach reel", page.html)
            self.assertIn("1.7×", page.html)
            self.assertIn("Hook retention", page.html)

    def test_calendar_status_filter(self):
        with isolated_app():
            self._app()
            failed = FakeHandler(path="/schedule?status=failed")
            server.Handler.do_GET(failed)
            self.assertEqual(failed.status, 200)
            self.assertIn("Scheduled", failed.html)
            self.assertIn("Drafts", failed.html)
            self.assertIn("Failed reel", failed.html)
            self.assertNotIn("Upcoming reel", failed.html)
            scheduled = FakeHandler(path="/schedule?status=scheduled")
            server.Handler.do_GET(scheduled)
            self.assertIn("Upcoming reel", scheduled.html)
            self.assertNotIn("Failed reel", scheduled.html)


    def test_compose_has_quick_time_picks(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                server.write_setting(db, "slots", "10:00,18:00", account_id)
                options = server.compose_time_options(db, account_id)
                row = server.load_connection(db)
            finally:
                db.close()
            self.assertTrue(options)
            self.assertIn("T", options[0]["value"])
            html = server.render_compose(row, time_options=options)
            self.assertIn("Quick pick", html)
            self.assertIn('data-compose-time="', html)
            self.assertIn("time-chip", html)

    def test_pipeline_imports_videos_into_the_reel_folder(self):
        with isolated_app():
            db = server.connect_db()
            try:
                account_id = save_sample_connection(db)
                with tempfile.TemporaryDirectory(dir="/home/prateekdwivedi") as tmp:
                    server.write_setting(db, "reel_inbox", tmp, account_id)
                    payload = b"\x00\x00\x00\x18ftypmp42" + b"x" * 32
                    fake = Recorder()
                    server.Handler.handle_pipeline_upload(fake, [
                        {"filename": "clip.mp4", "data": payload, "type": "video/mp4"},
                        {"filename": "bad.mp4", "data": b"nope", "type": "video/mp4"},
                    ])
                    self.assertEqual(fake.location, "/pipeline?notice=imported")
                    saved = Path(tmp) / "clip.mp4"
                    self.assertTrue(saved.is_file())
                    self.assertEqual(saved.read_bytes(), payload)
                    self.assertFalse((Path(tmp) / "bad.mp4").exists())
            finally:
                db.close()

    def test_calendar_opens_a_drawer_and_review_swipes(self):
        with isolated_app():
            _, _failed, _held, _upcoming, draft = self._app()
            page = FakeHandler(path=f"/schedule?post={draft}")
            server.Handler.do_GET(page)
            self.assertIn("drawer-shell", page.html)
            self.assertIn("drawer-backdrop", page.html)
            self.assertIn(">Close</a>", page.html)
            review = FakeHandler(path="/review")
            server.Handler.do_GET(review)
            self.assertIn("data-review-swipe", review.html)
            self.assertIn('id="review-approve"', review.html)
            self.assertIn("Swipe right to approve", review.html)

    def test_the_trend_can_show_reach(self):
        points = []
        for day, reach in ((1, 100), (2, 140)):
            points.append({
                "network": "instagram", "fetched_at": f"2026-12-0{day}T00:00:00+00:00",
                "followers": 10 + day, "views": 50 + day, "reach": reach, "interactions": 5,
            })
        html = server.render_trend(points, "instagram", 30)
        self.assertIn("Reach", html)
        self.assertIn("Accounts reached at each save.", html)


    def test_today_flags_a_reach_drop_and_a_skip_spike(self):
        with isolated_app():
            account_id, *_ = self._app()
            db = server.connect_db()
            try:
                now = datetime.now(timezone.utc)
                recent = (now - timedelta(days=3)).replace(microsecond=0).isoformat()
                before = (now - timedelta(days=10)).replace(microsecond=0).isoformat()
                db.execute(
                    """INSERT INTO post_stat (account_id, workspace_id, network, remote_id, posted_at,
                           caption, views, reach, likes, comments, saves, shares, skip_rate, media_kind,
                           duration_ms, fetched_at)
                       VALUES (?, 1, 'instagram', 'a', ?, 'One', 100, 50000, 1, 0, 0, 0, 0.1, 'reel', 20000, ?),
                              (?, 1, 'instagram', 'b', ?, 'Two', 1000, 1000, 1, 0, 0, 0, 0.8, 'reel', 20000, ?)""",
                    (account_id, before, server.now_iso(), account_id, recent, server.now_iso()),
                )
                db.commit()
            finally:
                db.close()
            page = FakeHandler(path="/")
            server.Handler.do_GET(page)
            self.assertIn("Reach fell", page.html)
            self.assertIn("Skip rate rose", page.html)



    def test_age_text_and_stale_stats(self):
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(server.age_text("2026-12-11T11:59:30+00:00", now), "just now")
        self.assertEqual(server.age_text("2026-12-11T11:15:00+00:00", now), "45 minutes ago")
        self.assertEqual(server.age_text("2026-12-11T11:00:00+00:00", now), "1 hour ago")
        self.assertEqual(server.age_text("2026-12-10T20:00:00+00:00", now), "16 hours ago")
        self.assertEqual(server.age_text("2026-12-08T12:00:00+00:00", now), "3 days ago")
        fresh = server.today_freshness("2026-12-11T11:00:00+00:00", now)
        self.assertIn("Stats updated 1 hour ago", fresh)
        self.assertNotIn("Refresh stats", fresh)
        stale = server.today_freshness("2026-12-10T20:00:00+00:00", now)
        self.assertIn("Stats updated 16 hours ago", stale)
        self.assertIn('action="/analytics/refresh"', stale)
        self.assertIn('name="next" value="/"', stale)
        self.assertEqual(server.today_freshness(""), "")

    def test_today_copy_reads_naturally(self):
        one = server.render_today(None, {"needs": [{
            "title": "13 posts failed to publish", "note": "n",
            "href": "/queue?status=failed", "action": "Open failed posts",
        }]})
        self.assertIn("One thing needs you.", one)
        self.assertNotIn("thing need you", one)
        two = server.render_today(None, {"needs": [
            {"title": "a", "href": "/", "action": "x"},
            {"title": "b", "href": "/", "action": "y"},
        ]})
        self.assertIn("2 things need you.", two)
        self.assertIn("You are all caught up.", server.render_today(None, {}))

    def test_refresh_from_today_returns_to_today(self):
        self.assertEqual(server.home_after({"next": ["/"]}), "/")
        self.assertEqual(server.home_after({}), "/insights")
        self.assertEqual(server.home_after({"next": ["https://evil.example"]}), "/insights")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
