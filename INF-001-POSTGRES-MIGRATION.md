# INF-001 — PostgreSQL schema and data migration

**Status:** **Complete. The live service runs on PostgreSQL 16** since 2026-11-15 18:51 IST.  
**Runtime cutover:** done with a persistent local Docker container. SQLite remains the frozen rollback copy. See `POSTGRES-CUTOVER.md` for the live layout, backup/restore, and rollback commands.

## Files

| File | Purpose |
|---|---|
| `postgres_schema.sql` | PostgreSQL 16 schema, keys, foreign keys, JSONB, timestamps, indexes |
| `migrate_to_postgres.py` | Reads SQLite read-only and writes CSV/COPY/load/verify artifacts |
| `INF-001-POSTGRES-MIGRATION.md` | This runbook |

## Safety model

- The source SQLite database is opened read-only.
- The source database is never modified.
- The target must be an empty PostgreSQL database.
- The generated `load.sql` runs inside one transaction.
- `verify.sql` checks table counts, foreign-key relationships, workspace ownership, post counts, delivery status counts, and schema versions.
- No runtime switch is performed by these scripts.

## Prerequisites

- PostgreSQL 16 (tested with `postgres:16-alpine`)
- `psql`
- Python 3 standard library only
- A database URL and role that can create tables

## 1. Back up the source

The live pre-auth database backup already exists:

```text
backups/pre-auth-saas-20261115-144246.sqlite
```

For a new cutover attempt, take a fresh online backup:

```bash
cd /home/prateekdwivedi/personal-poster
python3 - <<'PY'
import sqlite3, datetime, os
stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
src = sqlite3.connect("file:data.sqlite?mode=ro", uri=True)
dst = sqlite3.connect(f"backups/pre-inf001-{stamp}.sqlite")
src.backup(dst)
dst.close(); src.close()
os.chmod(f"backups/pre-inf001-{stamp}.sqlite", 0o600)
print("backup written")
PY
```

## 2. Generate PostgreSQL artifacts

```bash
cd /home/prateekdwivedi/personal-poster
python3 migrate_to_postgres.py \
  --source data.sqlite \
  --out /tmp/socreeel-postgres
```

The output directory contains:

```text
schema.sql
load.sql
verify.sql
manifest.json
<one CSV per table>
```

`manifest.json` records the source path, table counts, workspace post counts, delivery status counts, and schema versions.

## 3. Apply to an empty PostgreSQL database

```bash
cd /tmp/socreeel-postgres
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f load.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f verify.sql
```

Expected final line:

```text
NOTICE:  All count and relationship checks passed.
```

If any count, orphan, workspace, or delivery check fails, `verify.sql` raises an exception and psql exits non-zero. Do not cut over on a failed verification.

## 4. What was verified

The migration was exercised against a real `postgres:16-alpine` container using a read-only copy of the current SQLite database at the time of this run.

Verified counts:

| Table | Rows |
|---|---:|
| `workspace` | 2 |
| `user` | 1 |
| `workspace_member` | 2 |
| `connection` | 6 |
| `post` | 404 |
| `delivery` | 858 |
| `media_file` | 404 |
| `metric_snapshot` | 5 |
| `metric_point` | 532 |
| `post_stat` | 262 |
| `comment_reply` | 391 |
| `comment_like` | 338 |
| `comment_hold` | 4 |
| `audit_log` | 9 |
| `schema_migrations` | 6 |

Also verified:

- all posts belong to workspace 1;
- no orphan post→connection rows;
- no orphan delivery→post rows;
- workspace post counts match;
- delivery network/status counts match;
- schema migrations are [1..6];
- PostgreSQL foreign keys validate after COPY.

## 5. Staging runtime adapter

`database.py` now supports an optional PostgreSQL backend when `SOCREEL_DATABASE_URL` is set. It uses the vendored `pg8000` driver in `.vendor/`, translates SQLite `?` placeholders, handles the reserved `user` table name, translates `INSERT OR IGNORE`, and returns SQLite-shaped rows.

It uses `postgres_schema_compat.sql`, which keeps timestamps/JSON as TEXT and booleans as 0/1 so the existing direct-SQL application can be staged without a full dialect rewrite.

Staging smoke-tested against PostgreSQL 16:

- database connection and schema version;
- account and post reads;
- `/` Analytics;
- `/schedule` Planning;
- `/settings/workspace`;
- compose/queue insert;
- publish claim and delivery update;
- user creation, verification, session, workspace membership;
- health payload.

The live `.env` does **not** set `SOCREEL_DATABASE_URL`, so the running service remains SQLite.

## 6. What is **not** done

The application runtime is still SQLite. A full INF-001 cutover needs:

1. A database adapter that supports PostgreSQL placeholders (`%s`), row access, transactions, and `RETURNING`.
2. Replacement of SQLite-only SQL:
   - `?` placeholders
   - `PRAGMA`
   - `sqlite_master`
   - `AUTOINCREMENT`/`lastrowid`
   - `INSERT OR IGNORE` / `INSERT OR REPLACE`
   - `GROUP_CONCAT`
   - `strftime`
   - `sqlite3.Row`
3. Timestamp/JSON/boolean handling in the runtime.
4. A dual-run or freeze window with the publishing queue stopped.
5. A cutover rehearsal against a copy, then a rollback rehearsal.
6. Backup/restore and monitoring updates.

Do not point `server.py` at PostgreSQL until those are complete.

## 7. Rollback

The source SQLite database and its backup remain untouched.

If a target migration fails:

```bash
# Drop/recreate the target database, or restore its pre-migration dump.
```

If a future runtime cutover fails:

1. Stop the service.
2. Keep the PostgreSQL database for inspection.
3. Restore the chosen SQLite backup over `data.sqlite`.
4. Remove `data.sqlite-wal` and `data.sqlite-shm` only when restoring a standalone SQLite file.
5. Start the previous SQLite runtime.

## 8. Security notes

- The target database contains Page tokens, user tokens, refresh tokens, password hashes, session hashes, and audit data. Encrypt the PostgreSQL volume, restrict network access, and use a dedicated role.
- Do not put `DATABASE_URL` in shell history or commit it.
- Token encryption at rest is implemented; PostgreSQL and SQLite stores use
  `enc:v1:` Fernet ciphertext. See `INF-005-TOKEN-ENCRYPTION.md`.

## 9. Live cutover status

Resolved on 2026-11-15:

- persistent PostgreSQL 16 container with `socreeel-pgdata` and `unless-stopped`;
- daily `pg_dump` plus pCloud copy and a verified restore drill;
- PostgreSQL smoke coverage for pages, auth, workspaces, publishing claims,
  uncertain attempts, retries, cancels, jobs, analytics, and media;
- a 5-connection pool (50 connect+queries fell from 0.93s to 0.08s);
- publishing freeze, frozen snapshot, load, and full `verify.sql`;
- a documented SQLite rollback path with the frozen file untouched.

## 10. Remaining follow-up

- Move to the typed `postgres_schema.sql` in a later change; the live database
  uses the compatibility schema so the direct-SQL application keeps working.
- INF-005 token encryption is still open; PostgreSQL dumps therefore contain
  plaintext provider tokens.
- Consider a managed PostgreSQL service if off-host durability of the database
  itself becomes a requirement. Today only the dumps are copied off-host.
