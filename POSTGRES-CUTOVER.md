# PostgreSQL cutover — live runbook

**Status:** **Live on PostgreSQL 16** since 2026-11-15 18:51 IST. SQLite remains
the rollback copy.

## Live layout

| Piece | Value |
|---|---|
| Container | `socreeel-postgres` (postgres:16-alpine) |
| Restart policy | `unless-stopped` |
| Volume | `socreeel-pgdata` |
| Listen | `127.0.0.1:5433` (not exposed on the LAN) |
| Database / role | `socreeel` / `socreeel` |
| Credentials | `~/.config/socreeel/postgres.env` (0600) |
| App switch | `SOCREEL_DATABASE_URL` in `.env` |
| Schema | `postgres_schema_compat.sql` (SQLite-shaped TEXT/INTEGER) |
| App schema version | 17 |
| Connection pool | up to 5 reusable pg8000 connections per process |

Data was loaded from the frozen SQLite snapshot:

```text
backups/frozen-pre-postgres-20261115-184930.sqlite
```

`verify.sql` passed every count, orphan, workspace, and delivery check after the
load.

## Backup and restore

### Automatic

- `socreeel-pgdump.timer` runs daily at **04:30 IST** with a 5-minute random
  delay. It runs `backup_postgres.py`:
  - `pg_dump -Fc` through the container,
  - `pg_restore --list` verification,
  - local copy in `backups/postgres/`,
  - copy to `~/pCloudDrive/SocReel-Backups/postgres/`,
  - retention: 14 local, 30 off-host.
- `socreeel-media-offsite.timer` runs weekly on **Sunday 05:00 IST** and copies
  `media/` to `~/pCloudDrive/SocReel-Backups/media/media-YYYY-Www`. Two weekly
  snapshots are kept.
- `/healthz` reports `backup_kind=postgres`, the age of the newest dump, and
  turns `ok=false` when the dump is missing or older than 48 hours.

### Manual

```bash
cd /home/prateekdwivedi/personal-poster
python3 backup_postgres.py
```

### Restore drill (verified)

```bash
set -a; . ~/.config/socreeel/postgres.env; set +a
docker cp backups/postgres/socreeel-YYYYMMDD-HHMMSS.dump socreeel-postgres:/tmp/restore.dump
docker exec -e PGPASSWORD="$SOCREEL_PG_PASSWORD" socreeel-postgres \
  psql -U "$SOCREEL_PG_USER" -d postgres \
  -c "DROP DATABASE IF EXISTS socreeel_restore_test;" \
  -c "CREATE DATABASE socreeel_restore_test OWNER $SOCREEL_PG_USER;"
docker exec -e PGPASSWORD="$SOCREEL_PG_PASSWORD" socreeel-postgres \
  pg_restore -U "$SOCREEL_PG_USER" -d socreeel_restore_test --no-owner /tmp/restore.dump
```

Then compare counts before dropping the test database. A drill on
2026-11-15 restored 404 posts, 860 deliveries, 1 user, 2 workspaces, and 404
media rows.

## Rollback to SQLite

The SQLite file was frozen when the service stopped and has not been written
since.

```bash
systemctl --user stop personal-poster.service
cd /home/prateekdwivedi/personal-poster
cp .env .env.before-rollback-$(date +%Y%m%d-%H%M%S)
# remove the SOCREEL_DATABASE_URL line from .env
systemctl --user start personal-poster.service
curl -k https://localhost:8000/healthz
```

SQLite is still at schema 10 and still contains every row from the cutover
snapshot. Any PostgreSQL writes made after cutover are lost on rollback; the
window is short and the live service is the only writer.

## Operational checks

```bash
# container
docker ps --filter name=socreeel-postgres
docker logs --tail 50 socreeel-postgres

# app
systemctl --user status personal-poster.service
curl -k https://localhost:8000/healthz
journalctl --user -u personal-poster.service --since '10 minutes ago'

# backup timers
systemctl --user list-timers | grep socreeel
```

## Migration scripts

- `postgres_smoke.py` — write-capable runtime smoke test. **Rehearsal only.**
- `postgres_readcheck.py` — read-only page/count check. Safe on live.
- `postgres_stage_server.py` — plain HTTP page crawl against a rehearsal DB.
  It starts no workers.
- `migrate_to_postgres.py` — export/COPY/verify generator.

## Known limits

- The compatibility schema keeps TEXT timestamps/JSON and 0/1 integers. The
  typed schema in `postgres_schema.sql` remains the long-term target.
- No streaming replication, failover, or managed service. The database is one
  local container.
- pCloud may not apply mode `0600` to files on the FUSE mount; protect the
  pCloud account itself. Provider tokens use `enc:v1:` ciphertext, so a dump
  alone does not reveal them. The key remains outside the backups.
- The app opens one connection per request, drawing from a pool of five; a
  burst above five opens extra short-lived connections.
- Analytics snapshots and token refresh still run in the app process.

## Cutover mistakes corrected during the switch

1. A write-capable rehearsal smoke script was accidentally run once against the
   live PostgreSQL copy while the service was stopped. It touched
   `metric_snapshot`, `metric_point`, `post_stat`, `audit_log`, and `app_state`,
   created two orphan smoke workspaces, and removed two media rows. The service
   stayed stopped while those seven tables were restored from the frozen snapshot
   CSVs and `verify.sql` passed again.

2. After the first start, `python3 test_mvp.py` inherited
   `SOCREEL_DATABASE_URL` from `.env` and wrote test users, workspaces, posts,
   and deliveries into the live database. The service was stopped and the clean
   `socreeel-20261115-185142.dump` was restored into `socreeel`. Counts returned
   to 404 posts, 860 deliveries, 2 workspaces, 1 user, 6 connections, and 404
   media rows.
   
   One test post reached the live queue worker. It failed before the network
   call because its media path pointed into a temporary test directory
   (`media/27694196d3ef928a.jpg` did not exist). No platform post was created.
   The SQLite rollback file was never written after the freeze; its mtime stayed
   at 18:49.

Both incidents are now blocked:

- `postgres_smoke.py` and `postgres_stage_server.py` refuse any database whose
  name does not end in `_rehearsal`.
- `test_mvp.py` explicitly sets `SOCREEL_DATABASE_URL=""` before importing the
  app and asserts that the database layer is SQLite.
- `database.configure()` now treats an explicitly empty environment value as
  “SQLite”, even when `.env` contains a URL.

A fresh dump was taken after the restore:
`backups/postgres/socreeel-20261115-185840.dump`.
