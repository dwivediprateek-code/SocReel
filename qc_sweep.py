"""Check queued reels that have no quality verdict yet, in small batches.

Run by socreeel-qc-sweep.timer. The first argument is the account id (default 1).
Only reels with qc_state = '' are picked up, so verdicts already written are left
alone. Each batch stops when the local model or memory is not healthy, and a
later run resumes the rest.
"""
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
import server

ARGS = [item for item in sys.argv[1:] if not item.startswith("--")]
ACCOUNT = int(ARGS[0]) if ARGS else 1
DRY_RUN = "--dry-run" in sys.argv
BATCH = 6
MIN_MEMORY_MB = 1800


def call(path, payload=None):
    url = "http://127.0.0.1:11434" + path
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode() or "{}")


def healthy():
    try:
        call("/api/tags")
        return True
    except Exception:
        return False


def memory_ready():
    try:
        with open("/proc/meminfo") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) >= MIN_MEMORY_MB
    except OSError:
        pass
    return True


def unload_others():
    try:
        for item in call("/api/ps").get("models") or []:
            if str(item.get("name")) != server.QC_MODEL:
                call("/api/generate", {"model": item["name"], "keep_alive": 0})
    except Exception:
        pass


def ready(timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if healthy() and memory_ready():
            unload_others()
            return True
        unload_others()
        time.sleep(30)
    return False


def pending(account_id):
    with server.db_session() as db:
        rows = db.execute(
            """
            SELECT id FROM post
            WHERE status = 'queued' AND media_kind = 'video' AND account_id = ?
              AND COALESCE(qc_state, '') = ''
            ORDER BY publish_at, id
            """,
            (int(account_id),),
        ).fetchall()
        return [int(row["id"]) for row in rows]


def main():
    ids = pending(ACCOUNT)
    print("model:", server.QC_MODEL, "| account:", ACCOUNT, "| pending:", len(ids), flush=True)
    if DRY_RUN or not ids:
        return 0
    real = server.scheduled_video_ids
    for start in range(0, len(ids), BATCH):
        batch = ids[start:start + BATCH]
        if not ready():
            print("model or memory not ready before batch", start, flush=True)
            break
        server.scheduled_video_ids = lambda db, account_id, batch=batch: [
            row for row in real(db, account_id) if int(row["id"]) in batch
        ]
        server.run_recheck_job(ACCOUNT)
        print("batch finished:", min(start + BATCH, len(ids)), "of", len(ids), flush=True)
        if not ready(120):
            print("model or memory not ready after batch", start, flush=True)
            break
    print("sweep finished", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
