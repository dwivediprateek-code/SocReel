#!/usr/bin/env python3
"""Back up the SocReel PostgreSQL database and copy it to pCloud.

Local copies:  backups/postgres/socreeel-YYYYMMDD-HHMMSS.dump
Off-host copy: ~/pCloudDrive/SocReel-Backups/postgres/

The dump is pg_dump custom format, verified with `pg_restore --list` before it
is kept. Run from the app directory or via the systemd timer.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKUP_DIR = ROOT / "backups" / "postgres"
OFFSITE = Path.home() / "pCloudDrive" / "SocReel-Backups" / "postgres"
CREDENTIALS = Path.home() / ".config" / "socreeel" / "postgres.env"
CONTAINER = os.environ.get("SOCREEL_PG_CONTAINER", "socreeel-postgres")
KEEP_LOCAL = 14
KEEP_OFFSITE = 30


def credentials():
    values = {}
    if CREDENTIALS.is_file():
        for line in CREDENTIALS.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    user = os.environ.get("SOCREEL_PG_USER") or values.get("SOCREEL_PG_USER") or "socreeel"
    database = os.environ.get("SOCREEL_PG_DATABASE") or values.get("SOCREEL_PG_DATABASE") or "socreeel"
    password = os.environ.get("SOCREEL_PG_PASSWORD") or values.get("SOCREEL_PG_PASSWORD") or ""
    return user, database, password


def run(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, **kwargs)


def main():
    user, database, password = credentials()
    if not password:
        raise SystemExit("No PostgreSQL password found in ~/.config/socreeel/postgres.env")

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = BACKUP_DIR / f"socreeel-{stamp}.dump"

    dump = subprocess.run(
        [
            "docker", "exec", "-e", f"PGPASSWORD={password}", CONTAINER,
            "pg_dump", "-U", user, "-d", database, "-Fc",
        ],
        check=True,
        capture_output=True,
    )
    if not dump.stdout:
        raise SystemExit("pg_dump returned an empty dump")
    target.write_bytes(dump.stdout)
    os.chmod(target, 0o600)

    verify = subprocess.run(
        [
            "docker", "exec", "-i", "-e", f"PGPASSWORD={password}", CONTAINER,
            "pg_restore", "--list",
        ],
        input=dump.stdout,
        check=True,
        capture_output=True,
    )
    if b"Table" not in verify.stdout and b"TABLE" not in verify.stdout:
        target.unlink(missing_ok=True)
        raise SystemExit("pg_restore --list did not find tables in the dump")

    offsite_path = None
    if OFFSITE.parent.is_dir():
        OFFSITE.mkdir(parents=True, exist_ok=True)
        offsite_path = OFFSITE / target.name
        shutil.copy2(target, offsite_path)
        os.chmod(offsite_path, 0o600)

    for folder, keep in ((BACKUP_DIR, KEEP_LOCAL), (OFFSITE, KEEP_OFFSITE)):
        if not folder.is_dir():
            continue
        dumps = sorted(folder.glob("socreeel-*.dump"))
        for old in dumps[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass

    print(json.dumps({
        "ok": True,
        "dump": str(target),
        "bytes": target.stat().st_size,
        "offsite": str(offsite_path) if offsite_path else None,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
