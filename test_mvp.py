#!/usr/bin/env python3
"""Queue and compose checks. These do not call Meta."""

import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

import server


def memory_db():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    server.init_schema(connection)
    return connection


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


class PageTests(unittest.TestCase):
    def test_schedule_page_escapes_caption(self):
        db = memory_db()
        server.insert_post(db, "<script>", None, None, None, ["facebook"], "2099-01-01T00:00:00+00:00")
        rows = server.list_posts(db)
        html = server.render_schedule(rows)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("2099", html)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
