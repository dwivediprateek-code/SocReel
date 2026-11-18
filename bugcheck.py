#!/usr/bin/env python3
"""SocReel daily bugcheck.

Runs at 03:00 IST via socreeel-bugcheck.timer.
Checks the live service, tests, database, queue, backups, token encryption,
and disk. Repairs only by restarting the service when it is down.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs" / "bugcheck"
IST = ZoneInfo("Asia/Kolkata")
HEALTH_URL = "https://localhost:8000/health"
SERVICE = "personal-poster.service"
CRITICAL_BACKUP_HOURS = 30
CRITICAL_DISK_GB = 2


def now_ist() -> datetime:
    return datetime.now(IST)


def stamp() -> str:
    return now_ist().strftime("%Y-%m-%d %H:%M")


def shell(args, timeout=60):
    return subprocess.run(
        args, cwd=str(ROOT), capture_output=True, text=True, timeout=timeout
    )


def service_state() -> str:
    try:
        result = shell(["systemctl", "--user", "is-active", SERVICE], timeout=20)
        return (result.stdout or result.stderr or "unknown").strip()
    except Exception as error:
        return f"error: {type(error).__name__}"


def health() -> tuple[dict | None, str]:
    context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(HEALTH_URL, context=context, timeout=20) as response:
            return json.loads(response.read().decode()), ""
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"


def restart_service() -> tuple[bool, str]:
    try:
        result = shell(["systemctl", "--user", "restart", SERVICE], timeout=60)
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or "restart failed").strip()
        for _ in range(12):
            time.sleep(1)
            if service_state() == "active":
                return True, ""
        return False, "service did not become active"
    except Exception as error:
        return False, f"{type(error).__name__}: {error}"


def run_tests(log: list[str]) -> tuple[bool, str]:
    started = time.monotonic()
    try:
        result = shell([sys.executable, "test_mvp.py"], timeout=1200)
    except subprocess.TimeoutExpired:
        return False, "test suite timed out after 20 minutes"
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    log_dir = LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    test_log = log_dir / f"tests-{now_ist().strftime('%Y-%m-%d-%H%M')}.log"
    test_log.write_text(output)
    ran = re.search(r"Ran (\d+) tests?", output)
    count = ran.group(1) if ran else "?"
    duration = time.monotonic() - started
    if result.returncode == 0 and re.search(r"\nOK\b", output):
        return True, f"{count} tests passed in {duration:.0f}s"
    failures = [
        line for line in output.splitlines()
        if line.startswith("FAIL:") or line.startswith("ERROR:")
    ]
    detail = "; ".join(failures[:5]) or "test run failed"
    return False, f"{count} tests, {detail}"


def database_check(log: list[str]) -> tuple[bool, str]:
    try:
        import server

        db = server.connect_db()
        try:
            posts = {
                str(row["status"]): int(row["count"])
                for row in db.execute(
                    "SELECT status, COUNT(*) AS count FROM post GROUP BY status"
                )
            }
            jobs = {
                str(row["status"]): int(row["count"])
                for row in db.execute(
                    "SELECT status, COUNT(*) AS count FROM job GROUP BY status"
                )
            }
            due = int(db.execute(
                "SELECT COUNT(*) AS count FROM post WHERE status = 'queued' AND publish_at <= ?",
                (server.now_iso(),),
            ).fetchone()["count"])
            holds = int(db.execute("SELECT COUNT(*) AS count FROM comment_hold").fetchone()["count"])
        finally:
            db.close()
        log.append(
            "posts: "
            + ", ".join(f"{key}={value}" for key, value in sorted(posts.items()))
        )
        log.append("due queued posts: " + str(due))
        log.append("jobs: " + (", ".join(f"{key}={value}" for key, value in sorted(jobs.items())) or "none"))
        log.append("comment holds: " + str(holds))
        if due > 0:
            return True, f"database ok; {due} due post(s) waiting"
        return True, "database ok"
    except Exception as error:
        return False, f"database check failed: {type(error).__name__}: {error}"


def backup_check(log: list[str]) -> tuple[bool, str, list[str]]:
    warnings: list[str] = []
    folder = ROOT / "backups" / "postgres"
    dumps = sorted(folder.glob("*.dump"), key=lambda item: item.stat().st_mtime, reverse=True)
    if not dumps:
        return False, "no PostgreSQL dump found", warnings
    latest = dumps[0]
    age_hours = (time.time() - latest.stat().st_mtime) / 3600
    size_mb = latest.stat().st_size / (1024 * 1024)
    log.append(f"latest dump: {latest.name} ({size_mb:.2f} MB, {age_hours:.1f}h old)")
    pcloud = Path.home() / "pCloudDrive" / "SocReel-Backups" / "postgres" / latest.name
    if pcloud.exists():
        log.append("pCloud copy: present")
    else:
        warnings.append("pCloud copy missing for latest dump")
        log.append("pCloud copy: missing")
    if age_hours > CRITICAL_BACKUP_HOURS:
        return False, f"latest dump is {age_hours:.1f}h old", warnings
    return True, f"backup ok ({age_hours:.1f}h old)", warnings


def token_check(log: list[str]) -> tuple[bool, str]:
    try:
        result = shell([sys.executable, "encrypt_tokens.py", "--check"], timeout=300)
        output = (result.stdout or "").strip()
        payload = json.loads(output.splitlines()[-1]) if output else {}
        log.append(
            "token encryption: "
            + json.dumps(payload, separators=(",", ":"))
        )
        if result.returncode == 0 and payload.get("ok") and payload.get("plaintext_values") == 0:
            return True, "tokens encrypted"
        return False, "token encryption check failed"
    except Exception as error:
        return False, f"token check failed: {type(error).__name__}: {error}"


def main() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    failures: list[str] = []
    warnings: list[str] = []
    repairs: list[str] = []
    started = time.monotonic()

    def add(line: str = "") -> None:
        print(line, flush=True)
        lines.append(line)

    add(f"# SocReel bugcheck — {stamp()}")

    state = service_state()
    add("\n## Runtime")
    add(f"- service: {state}")
    data, error = health()
    if data:
        add(f"- health endpoint: ok")
        add(f"- queue: {json.dumps(data.get('queue') or {}, separators=(',', ':'))}")
        add(f"- database: {data.get('database')}")
        add(f"- backup age: {data.get('backup_age_seconds', 0) / 3600:.1f}h")
        add(f"- last publish: {data.get('last_published_at') or 'never'}")
        add(f"- last jobs cycle: {data.get('last_jobs_cycle_at') or 'unknown'}")
        disk_free = int((data.get('disk') or {}).get('free_bytes') or 0)
        add(f"- disk free: {disk_free / (1024 ** 3):.1f} GB")
        if disk_free and disk_free < CRITICAL_DISK_GB * 1024 ** 3:
            failures.append("disk free below 2 GB")
        last_cycle = data.get("last_jobs_cycle_at")
        if last_cycle:
            try:
                moment = datetime.fromisoformat(str(last_cycle).replace("Z", "+00:00"))
                age_minutes = (datetime.now(timezone.utc) - moment).total_seconds() / 60
                if age_minutes > 10:
                    warnings.append(f"jobs cycle is {age_minutes:.0f} minutes old")
            except ValueError:
                warnings.append("could not read last jobs cycle")
    else:
        add(f"- health endpoint: failed ({error})")
        failures.append("health endpoint failed")

    if state != "active" or data is None:
        ok, repair_error = restart_service()
        if ok:
            repairs.append("restarted personal-poster.service")
            add("- repair: restarted the service")
            data, error = health()
            if data:
                add("- health after restart: ok")
                failures = [item for item in failures if item != "health endpoint failed"]
            else:
                add(f"- health after restart: failed ({error})")
        else:
            add(f"- repair failed: {repair_error}")

    add("\n## Tests")
    tests_ok, tests_detail = run_tests(lines)
    add(f"- {tests_detail}")
    if not tests_ok:
        failures.append("test suite failed")

    add("\n## Database")
    db_ok, db_detail = database_check(lines)
    add(f"- {db_detail}")
    if not db_ok:
        failures.append(db_detail)

    add("\n## Backups")
    backup_ok, backup_detail, backup_warnings = backup_check(lines)
    add(f"- {backup_detail}")
    warnings.extend(backup_warnings)
    if not backup_ok:
        failures.append(backup_detail)

    add("\n## Security")
    token_ok, token_detail = token_check(lines)
    add(f"- {token_detail}")
    if not token_ok:
        failures.append(token_detail)

    add("\n## Repairs")
    if repairs:
        for repair in repairs:
            add(f"- {repair}")
    else:
        add("- none")

    if warnings:
        add("\n## Warnings")
        for warning in warnings:
            add(f"- {warning}")

    add("\n## Actions taken")
    if repairs:
        add("- service restart")
    else:
        add("- none")

    duration = time.monotonic() - started
    add("\n## Result")
    if failures:
        add(f"- **FAILED** in {duration:.0f}s")
        for failure in failures:
            add(f"- {failure}")
        code = 1
    else:
        add(f"- **OK** in {duration:.0f}s")
        code = 0

    report = LOG_DIR / f"{now_ist().strftime('%Y-%m-%d-%H%M')}.md"
    report.write_text("\n".join(lines) + "\n")
    latest = LOG_DIR / "latest.md"
    latest.write_text("\n".join(lines) + "\n")
    cutoff = time.time() - 90 * 86400
    for old in LOG_DIR.iterdir():
        if old.is_file() and old.stat().st_mtime < cutoff:
            try:
                old.unlink()
            except OSError:
                pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
