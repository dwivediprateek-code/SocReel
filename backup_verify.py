#!/usr/bin/env python3
"""Verify SocReel backups without starting the app.

Usage:
    python3 backup_verify.py backups/data-20261115-050457.sqlite
    python3 backup_verify.py --list
    python3 backup_verify.py backups/media-20261115-050457
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKUP_DIR = ROOT / "backups"
REQUIRED = ("post", "delivery", "connection", "schema_migrations")


def verify_database(path):
    source = Path(path)
    result = {"path": str(source), "ok": False, "issues": [], "counts": {}}
    if not source.is_file():
        result["issues"].append("The backup file does not exist.")
        return result
    connection = None
    try:
        connection = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        check = connection.execute("PRAGMA integrity_check").fetchone()
        if not check or str(check[0]).lower() != "ok":
            result["issues"].append("The database failed its integrity check.")
        present = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table in REQUIRED:
            if table not in present:
                result["issues"].append(f"The {table} table is missing.")
                continue
            try:
                result["counts"][table] = connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
            except sqlite3.DatabaseError:
                result["issues"].append(f"The {table} table could not be read.")
    except sqlite3.DatabaseError as error:
        result["issues"].append(str(error))
    finally:
        if connection is not None:
            connection.close()
    result["ok"] = not result["issues"]
    return result


def verify_media(path):
    source = Path(path)
    result = {"path": str(source), "ok": False, "issues": [], "files": 0}
    if not source.is_dir():
        result["issues"].append("The media snapshot directory does not exist.")
        return result
    manifest_path = source / "manifest.json"
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError):
            result["issues"].append("manifest.json could not be read.")
    files = [item for item in source.iterdir() if item.is_file() and item.name != "manifest.json"]
    result["files"] = len(files)
    if manifest.get("files") is not None and int(manifest["files"]) != len(files):
        result["issues"].append(
            f"manifest.json says {manifest['files']} files; the snapshot has {len(files)}."
        )
    result["ok"] = not result["issues"]
    return result


def show(result):
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def main(argv):
    if len(argv) == 2 and argv[1] == "--list":
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        rows = []
        for path in sorted(BACKUP_DIR.iterdir(), reverse=True):
            if path.suffix == ".sqlite":
                rows.append({"kind": "database", "path": str(path), "bytes": path.stat().st_size})
            elif path.is_dir() and path.name.startswith("media-"):
                rows.append({"kind": "media", "path": str(path)})
        print(json.dumps(rows, indent=2))
        return 0
    if len(argv) != 2:
        print(__doc__.strip())
        return 2
    target = Path(argv[1])
    if target.is_dir():
        return show(verify_media(target))
    return show(verify_database(target))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
