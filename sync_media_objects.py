#!/usr/bin/env python3
"""Copy media into the content-addressed object store.

    python3 sync_media_objects.py
    python3 sync_media_objects.py --verify

Local objects are hard-linked when possible, so this does not double the disk
use. The manifest records the original name -> SHA-256 mapping.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import object_store
import server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    object_store.configure(server.ENV)
    manifest_path = object_store.OBJECT_DIR / "manifest.json"
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError):
            manifest = {}
    if args.verify:
        bad = [name for name, item in manifest.items() if not object_store.STORE.verify(item.get("sha256", ""))]
        print(json.dumps({"ok": not bad, "objects": len(manifest), "bad": bad[:10]}))
        return 0 if not bad else 1
    added = 0
    skipped = 0
    updated = 0
    for path in sorted(server.MEDIA_DIR.iterdir()):
        if not path.is_file() or not server.safe_media_name(path.name):
            continue
        sha = object_store.STORE.put_path(path)
        if manifest.get(path.name, {}).get("sha256") == sha:
            skipped += 1
        else:
            added += 1
        manifest[path.name] = {"sha256": sha, "size": path.stat().st_size}
        with server.db_session() as db:
            cursor = db.execute(
                "UPDATE media_file SET sha256 = ? WHERE name = ? AND (sha256 IS NULL OR sha256 = '')",
                (sha, path.name),
            )
            if cursor.rowcount:
                updated += 1
            db.commit()
    if not object_store.is_s3():
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps({
        "ok": True,
        "objects": len(manifest),
        "added": added,
        "already_present": skipped,
        "sha_backfilled": updated,
        "backend": "s3" if object_store.is_s3() else "local",
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
