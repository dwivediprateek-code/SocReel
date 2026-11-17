#!/usr/bin/env python3
"""Encrypt existing provider tokens, or check whether any remain plaintext.

    python3 encrypt_tokens.py --check
    python3 encrypt_tokens.py
"""

from __future__ import annotations

import argparse
import json
import sys

import crypto
import server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not crypto.enabled():
        raise SystemExit(f"Token encryption is not configured. Expected key at {crypto.key_path()}.")
    with server.db_session() as db:
        remaining = server.stored_tokens_plaintext(db)
        if args.check:
            print(json.dumps({
                "ok": remaining == 0,
                "plaintext_values": remaining,
                "fingerprint": crypto.fingerprint(),
            }))
            return 0 if remaining == 0 else 1
        counts = server.encrypt_existing_tokens(db)
        remaining = server.stored_tokens_plaintext(db)
    print(json.dumps({
        "ok": remaining == 0,
        "updated": counts,
        "plaintext_values": remaining,
        "fingerprint": crypto.fingerprint(),
    }))
    return 0 if remaining == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
