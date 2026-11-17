#!/usr/bin/env python3
"""Passphrase-encrypted backup of the SocReel token key.

Export (recommended, writes to pCloud):

    python3 key_backup.py export

Import after a disk loss:

    python3 key_backup.py import ~/pCloudDrive/SocReel-Backups/token-key-....enc

Both commands ask for the passphrase on the terminal; it is never put in shell
history or in a file.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import crypto

OFFSITE = Path.home() / "pCloudDrive" / "SocReel-Backups"


def ask_passphrase(confirm=False):
    first = getpass.getpass("Passphrase: ")
    if len(first) < 12:
        raise SystemExit("Use at least 12 characters. A short phrase is easier to remember and type.")
    if confirm:
        second = getpass.getpass("Repeat passphrase: ")
        if first != second:
            raise SystemExit("The passphrases did not match.")
    return first


def export():
    crypto.configure({})
    if not crypto.key_path() or not Path(crypto.key_path()).is_file():
        raise SystemExit(f"No key file at {crypto.key_path()}")
    OFFSITE.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = OFFSITE / f"token-key-{crypto.fingerprint()}-{stamp}.enc"
    blob = crypto.export_key_blob(ask_passphrase(confirm=True))
    target.write_text(blob)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    print(json.dumps({
        "ok": True,
        "backup": str(target),
        "fingerprint": crypto.fingerprint(),
        "note": "Keep the passphrase somewhere separate. Losing it means reconnecting the social accounts.",
    }, indent=2))
    return 0


def check_backup(path):
    crypto.configure({})
    source = Path(path).expanduser()
    if not source.is_file():
        raise SystemExit(f"Backup not found: {source}")
    raw = crypto.import_key_blob(source.read_text(), ask_passphrase())
    fingerprint = hashlib.sha256(raw.splitlines()[0].strip().encode()).hexdigest()[:12]
    live = ""
    try:
        live = hashlib.sha256(Path(crypto.DEFAULT_KEY_PATH).read_text().splitlines()[0].strip().encode()).hexdigest()[:12]
    except OSError:
        pass
    print(json.dumps({
        "ok": bool(live and fingerprint == live),
        "backup_fingerprint": fingerprint,
        "server_fingerprint": live,
        "note": "The passphrase opens this backup. Do not print or paste the passphrase.",
    }, indent=2))
    return 0 if live and fingerprint == live else 1


def import_backup(path, force=False):
    source = Path(path).expanduser()
    if not source.is_file():
        raise SystemExit(f"Backup not found: {source}")
    blob = source.read_text()
    raw = crypto.import_key_blob(blob, ask_passphrase())
    target = Path(crypto.DEFAULT_KEY_PATH)
    if target.exists() and not force:
        raise SystemExit(f"{target} already exists. Use --force to replace it.")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target.write_text(raw)
    os.chmod(target, 0o600)
    print(json.dumps({"ok": True, "key_file": str(target)}, indent=2))
    return 0


def main():
    crypto.configure({})
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("export")
    imp = sub.add_parser("import")
    imp.add_argument("path")
    imp.add_argument("--force", action="store_true")
    check = sub.add_parser("check")
    check.add_argument("path")
    args = parser.parse_args()
    if args.command == "export":
        return export()
    if args.command == "check":
        return check_backup(args.path)
    return import_backup(args.path, force=args.force)


if __name__ == "__main__":
    sys.exit(main())
