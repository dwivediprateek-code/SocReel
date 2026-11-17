#!/usr/bin/env python3
"""Encrypt token columns in SQLite rollback copies.

    python3 encrypt_sqlite_tokens.py
    python3 encrypt_sqlite_tokens.py backups/frozen-pre-postgres-....sqlite

The live service uses PostgreSQL; this keeps the SQLite rollback file and old
SQLite backups from retaining plaintext provider tokens.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
import crypto


def encrypt_one(path):
    path = Path(path)
    if not path.is_file():
        return {"path": str(path), "ok": False, "error": "missing"}
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    changed = 0
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "connection" in tables:
            for row in connection.execute(
                "SELECT id, page_token, user_token, refresh_token FROM connection"
            ).fetchall():
                updates = {}
                for field in ("page_token", "user_token", "refresh_token"):
                    value = row[field]
                    if value and not crypto.is_encrypted(value):
                        updates[field] = crypto.encrypt(value)
                if updates:
                    assignments = ", ".join(f"{field} = ?" for field in updates)
                    connection.execute(
                        f"UPDATE connection SET {assignments} WHERE id = ?",
                        (*updates.values(), int(row["id"])),
                    )
                    changed += len(updates)
        if "pending_login" in tables:
            row = connection.execute(
                "SELECT id, user_token, pages_json FROM pending_login WHERE id = 1"
            ).fetchone()
            if row is not None:
                updates = {}
                for field in ("user_token", "pages_json"):
                    value = row[field]
                    if value and not crypto.is_encrypted(value):
                        updates[field] = crypto.encrypt(value)
                if updates:
                    assignments = ", ".join(f"{field} = ?" for field in updates)
                    connection.execute(
                        f"UPDATE pending_login SET {assignments} WHERE id = 1",
                        tuple(updates.values()),
                    )
                    changed += len(updates)
        if "app_state" in tables:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = 'pending_youtube'"
            ).fetchone()
            if row is not None and row[0] and not crypto.is_encrypted(row[0]):
                connection.execute(
                    "UPDATE app_state SET value = ? WHERE key = 'pending_youtube'",
                    (crypto.encrypt(row[0]),),
                )
                changed += 1
        connection.commit()
        plain = 0
        if "connection" in tables:
            for row in connection.execute(
                "SELECT page_token, user_token, refresh_token FROM connection"
            ):
                plain += sum(1 for value in row if value and not crypto.is_encrypted(value))
        if "pending_login" in tables:
            row = connection.execute(
                "SELECT user_token, pages_json FROM pending_login WHERE id = 1"
            ).fetchone()
            if row is not None:
                plain += sum(1 for value in row if value and not crypto.is_encrypted(value))
        if "app_state" in tables:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = 'pending_youtube'"
            ).fetchone()
            if row is not None and row[0] and not crypto.is_encrypted(row[0]):
                plain += 1
        return {
            "path": str(path),
            "ok": plain == 0,
            "values_encrypted": changed,
            "plaintext_values": plain,
        }
    finally:
        connection.close()


def main():
    crypto.configure({})
    if not crypto.enabled():
        raise SystemExit("Token encryption is not configured.")
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    paths = args.paths or [ROOT / "data.sqlite", *sorted((ROOT / "backups").glob("*.sqlite"))]
    results = [encrypt_one(path) for path in paths]
    print(json.dumps({
        "ok": all(item.get("ok") for item in results),
        "fingerprint": crypto.fingerprint(),
        "files": results,
    }, indent=2))
    return 0 if all(item.get("ok") for item in results) else 1


if __name__ == "__main__":
    sys.exit(main())
