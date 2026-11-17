# INF-006 — Backup and restore

**Status:** Implemented for SQLite. PostgreSQL still needs `pg_dump`/`pg_restore`
and is covered by the INF-001 runbook.

## What runs automatically

The app's maintenance loop calls `maybe_backup()` at most once every 20 hours:

1. `data-YYYYMMDD-HHMMSS.sqlite` — a WAL-safe online copy of the live database.
2. `PRAGMA integrity_check` on the copy; a failed check raises instead of
   keeping a bad backup.
3. File mode `0600`.
4. Retention: the newest 7 daily database copies.
5. On Sunday: `weekly-YYYY-Www.sqlite`, newest 4 weeks.
6. `media-YYYYMMDD-HHMMSS/` — a hard-link snapshot of `media/`.

Media file names are random and files are written once, so hard links cost no
extra disk space. If a file is later deleted from `media/`, the snapshot still
has its bytes. The code falls back to a byte copy when hard links are not
available. The newest 3 media snapshots are kept.

## Verification

```bash
cd /home/prateekdwivedi/personal-poster
python3 backup_verify.py --list
python3 backup_verify.py backups/data-20261115-050457.sqlite
python3 backup_verify.py backups/media-20261115-050457
```

A database check confirms:

- the file opens read-only;
- `PRAGMA integrity_check` is `ok`;
- `post`, `delivery`, `connection`, and `schema_migrations` exist and are readable;
- row counts are printed.

A media check compares `manifest.json` with the snapshot's file count.

The app also exposes `backup_age_seconds` and `media_backup_age_seconds` in
`/healthz`.

## Restore runbook

1. Stop the service:
   ```bash
   systemctl --user stop personal-poster.service
   ```
2. Keep the current files:
   ```bash
   cd /home/prateekdwivedi/personal-poster
   stamp=$(date +%Y%m%d-%H%M%S)
   cp data.sqlite "backups/rollback-$stamp.sqlite"
   mv media "media-rollback-$stamp"
   ```
3. Verify the chosen backup:
   ```bash
   python3 backup_verify.py backups/data-YYYYMMDD-HHMMSS.sqlite
   ```
4. Restore:
   ```bash
   cp backups/data-YYYYMMDD-HHMMSS.sqlite data.sqlite
   chmod 600 data.sqlite
   cp -al backups/media-YYYYMMDD-HHMMSS media
   chmod 700 media
   ```
   `cp -al` makes hard links; use `cp -a` for a full byte copy when moving to a
   different filesystem.
5. Start and check:
   ```bash
   systemctl --user start personal-poster.service
   curl -k https://localhost:8000/healthz
   ```
6. Confirm login, `/queue`, and the Library show the expected workspace data.

## Limits

- No cloud/off-site copy. A disk failure loses both the app and its backups.
- PostgreSQL uses `pg_dump`; this ticket does not automate it.
- Media snapshots rely on media files being immutable. In-place editing of an
  existing media file would also change the hard-linked snapshot.
- No encryption of backups at rest beyond the filesystem.
- Retention runs only when a backup is written.
- A restore drill is documented and covered by tests, but has not been performed
  against a second machine.

## Tests

- A fresh database backup verifies, has the expected counts, and carries a
  hard-linked media snapshot with a matching manifest.
- A corrupt file fails verification.
- A file missing core tables fails verification.

## PostgreSQL (live since 2026-11-15)

The live service now uses PostgreSQL. The SQLite backup functions above remain
for the rollback copy only.

- `socreeel-pgdump.timer` runs daily at 04:30 IST:
  `pg_dump -Fc`, `pg_restore --list` verification, 14 local dumps, 30 dumps on
  pCloud.
- `socreeel-media-offsite.timer` copies `media/` to pCloud every Sunday and
  keeps two weekly snapshots.
- `/healthz` reports `backup_kind`, the newest dump age, and fails when it is
  missing or older than 48 hours.
- A restore drill into `socreeel_restore_test` restored 404 posts, 860
  deliveries, 1 user, 2 workspaces, and 404 media rows.
- Commands and rollback steps live in `POSTGRES-CUTOVER.md`.

Provider tokens are encrypted with `enc:v1:` before they reach the database, so
PostgreSQL dumps, SQLite rollback files, and pCloud copies contain ciphertext.
The key itself is outside the backups at `~/.config/socreeel/token.key`; see
`INF-005-TOKEN-ENCRYPTION.md`.
