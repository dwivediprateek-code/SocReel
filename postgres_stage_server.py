#!/usr/bin/env python3
"""Serve the real request handler against PostgreSQL on a plain local port.

Used only for migration rehearsal. It deliberately does not start the queue
worker, the jobs worker, or the maintenance loop.

    SOCREEL_DATABASE_URL=... SOCREEL_AUTH=0 python3 postgres_stage_server.py
"""

from __future__ import annotations

import os
import sys
from http.server import ThreadingHTTPServer

if not os.environ.get("SOCREEL_DATABASE_URL"):
    raise SystemExit("Set SOCREEL_DATABASE_URL to a rehearsal PostgreSQL database.")
if not os.environ["SOCREEL_DATABASE_URL"].rstrip("/").endswith("_rehearsal") and os.environ.get("SOCREEL_ALLOW_LIVE_SMOKE") != "1":
    raise SystemExit("Refusing to run a write-capable staging check against a non-rehearsal database. Use a database ending in _rehearsal.")

import server


class StageServer(ThreadingHTTPServer):
    daemon_threads = True


def main():
    port = int(os.environ.get("SOCREEL_STAGE_PORT", "8011"))
    httpd = StageServer(("127.0.0.1", port), server.Handler)
    print(f"PostgreSQL stage server on http://127.0.0.1:{port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
