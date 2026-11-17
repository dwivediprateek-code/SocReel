#!/usr/bin/env python3
"""Read-only PostgreSQL check used after a cutover.

Renders the main pages from the live PostgreSQL database without starting the
HTTP server, running workers, or publishing anything.
"""

from __future__ import annotations

import json
import os
import sys

if not os.environ.get("SOCREEL_DATABASE_URL"):
    raise SystemExit("Set SOCREEL_DATABASE_URL.")

import server
import database


def main():
    db = server.connect_db()
    try:
        version = database.schema_version(db)
        counts = {
            table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("user", "workspace", "workspace_member", "connection", "post", "delivery", "delivery_attempt", "media_file", "job")
        }
        rows = server.list_posts(db, None)
        groups = server.unique_posts(rows)
        accounts = [dict(row) for row in server.list_accounts(db, active_only=False)]
        creator, _opened = server.resolve_creator(db)
        pages = {
            "home": len(server.render_home(creator or {}, None, None, overview=None)),
            "schedule": len(server.render_schedule(rows)),
            "queue": len(server.render_queue(groups, accounts, {})),
            "library": len(server.render_library(server.library_assets(db, 1))),
            "activity": len(server.audit_entries(db, 1, limit=5)),
        }
        health = server.health_payload()
        print(json.dumps({
            "ok": bool(version == database.SCHEMA_VERSION and health.get("database") == "ok"),
            "schema_version": version,
            "counts": counts,
            "pages": pages,
            "health": {
                "ok": health.get("ok"),
                "database": health.get("database"),
                "backup_kind": health.get("backup_kind"),
                "backup_age_seconds": health.get("backup_age_seconds"),
                "queue": health.get("queue"),
            },
        }, default=str))
        return 0 if version == database.SCHEMA_VERSION else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
