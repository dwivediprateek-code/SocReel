# INF-002 — Durable background jobs

**Status:** Foundation complete for durable analytics-refresh jobs.  
**Publishing queue:** still uses `post` + `delivery` rows (not moved).  
**Runtime:** SQLite by default; the job table also exists in the PostgreSQL schemas.

## What was added

- Schema version 7: `job` table.
- `jobs.py`:
  - enqueue with optional deduplication key;
  - claim with a conditional `UPDATE ... WHERE status = 'queued'`;
  - 600-second lease;
  - complete/fail transitions;
  - retry delays of 10, 30, 120, and 300 seconds;
  - expired-lease recovery;
  - max attempts.
- `personal-poster-jobs` daemon thread.
- `analytics_refresh` handler.
- The queue cycle now enqueues an analytics refresh for a stale Page instead of fetching analytics inline.
- Manual Analytics Refresh remains synchronous.

## Job table

| Column | Meaning |
|---|---|
| `id` | Job id |
| `workspace_id` | Workspace owner |
| `kind` | Handler name, currently `analytics_refresh` |
| `dedupe_key` | Unique idempotency key, currently `analytics:<account>:<UTC date>` |
| `payload_json` | Handler payload |
| `status` | `queued`, `running`, `failed`, `done`, `cancelled` |
| `run_at` | Earliest run time |
| `attempts` / `max_attempts` | Retry budget |
| `lease_owner` / `lease_until` | Crash/duplicate-claim protection |
| `last_error` | Scrubbed final or last error |
| timestamps | Created, updated, completed |

## Claim and recovery rules

1. Only `queued` jobs whose `run_at` is due are claimed.
2. The claim is a conditional update; two workers cannot both claim the same row.
3. A claimed job gets a 600-second lease and `attempts = attempts + 1`.
4. A running job whose lease expires is put back to `queued` if attempts remain, otherwise `failed` with `Lease expired`.
5. A handler exception retries with backoff until `max_attempts`.
6. A completed job is never claimed again.
7. Errors are scrubbed before being stored.

## Worker

Thread name: `personal-poster-jobs` (`server.py`).

It claims one job at a time, runs the handler, then waits five seconds. It starts in `main()` alongside the publishing queue thread.

## Restart behavior

Jobs are database rows, so they survive a process restart. A job left `running` by a crash is recovered after its lease expires. The handler must still be idempotent: the current analytics handler is because it writes one snapshot per Page and idempotent metric/post-stat rows.

## What is intentionally not moved yet

- Publishing: still `post`/`delivery` + queue thread.
- Prepare and scheduled-reel checks: still dedicated threads with `PREPARE_LOCK`.
- Comment thanks/likes: still dedicated thread with `COMMENT_LOCK`.
- Media reconciliation and backups: still queue-cycle work.

Those are separate migrations because they have their own UI progress and locking semantics.

## Tests

- Enqueue deduplication.
- Single claim winner.
- Complete clears lease.
- Expired lease recovery.
- Retry and max-attempt failure.
- Analytics handler through `run_once`.

## Limitations

- This is a foundation, not a full worker fleet.
- Only one job kind is registered.
- The job worker is in-process; multiple app processes are not supported.
- Deduplication is permanent by key, so a daily analytics key must include the date.
- No dead-letter dashboard yet.
- PostgreSQL runtime use is staged only.

## Next

**PUB-002b — idempotency/outbox** for publishing, then **PUB-001 — publishing queue dashboard**.

## Publishing through durable jobs (extension)

`SOCREEL_PUBLISH_JOBS=1` moves the periodic publishing tick to the job queue:

- maintenance counts due `queued`/`retrying` posts;
- enqueues one `publish_due` job per minute with a dedupe key;
- the jobs worker runs `run_due`, which still uses the existing post lease and
  `delivery_attempt` ledger;
- if the job fails it retries on the normal job backoff;
- a missing job worker falls back to no publish tick, so the setting is only
  enabled after the jobs worker is confirmed.

The post/delivery queue remains the source of truth. This does not duplicate a
delivery: `claim_due` leases a post exactly once, and `run_due` is idempotent.

Limits:

- The publish payload still runs inline in the jobs worker; it is not split into
  one job per destination yet.
- Media/prepare/comment passes still use their existing paths.
- Dedupe is per minute, so a second due post in the same minute is published by
  the same `run_due` call.

Tests: `PublishJobTests` covers a due job claiming/publishing and dedupe.

## Publish priority

`jobs.claim` orders `publish_due` before other job kinds at the same run time.
A long analytics/media job can still occupy the single worker until its lease
expires, so the worker heartbeat fallback in `maintenance_cycle` remains.
