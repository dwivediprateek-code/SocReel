#!/usr/bin/env python3
"""Copy the media originals to pCloud once per ISO week.

Media files are immutable, so one full snapshot per week is enough. Keeps the
newest two weekly snapshots off-host. Run via the systemd timer on Sunday.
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
MEDIA = ROOT / "media"
OFFSITE = Path.home() / "pCloudDrive" / "SocReel-Backups" / "media"
KEEP = 2


def main():
    if not MEDIA.is_dir():
        raise SystemExit(f"Media directory not found: {MEDIA}")
    if not OFFSITE.parent.is_dir():
        raise SystemExit(f"pCloud is not mounted: {OFFSITE.parent}")
    OFFSITE.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    year, week, _day = now.isocalendar()
    target = OFFSITE / f"media-{year}-W{week:02d}"
    if target.is_dir():
        print(json.dumps({"ok": True, "skipped": str(target)}))
        return 0

    temporary = OFFSITE / f".media-tmp-{os.getpid()}"
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True)

    rsync = shutil.which("rsync")
    if rsync:
        subprocess.run(
            [rsync, "-a", "--no-perms", str(MEDIA) + "/", str(temporary) + "/"],
            check=True,
        )
    else:
        shutil.copytree(MEDIA, temporary, dirs_exist_ok=True)
    temporary.rename(target)

    snapshots = sorted(item for item in OFFSITE.glob("media-*") if item.is_dir())
    for old in snapshots[:-KEEP]:
        try:
            shutil.rmtree(old)
        except OSError:
            pass
    for stale in OFFSITE.glob(".media-tmp-*"):
        if stale != temporary:
            shutil.rmtree(stale, ignore_errors=True)

    files = sum(1 for item in target.rglob("*") if item.is_file())
    (target / "manifest.json").write_text(
        json.dumps({"created_at": now.replace(microsecond=0).isoformat(), "files": files}) + "\n"
    )
    print(json.dumps({"ok": True, "snapshot": str(target), "files": files}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
