# INF-004 — Health, request IDs, and job visibility

**Status:** Baseline implemented.

## Request IDs

Every response carries an `X-Request-ID` header. The same id is written at the start of the access log line, so a browser request can be matched to server output.

## Health payload

`/healthz` and `/health` now include:

- queue counts (`queued`, `publishing`, `failed`, `retrying`);
- database integrity;
- backup age;
- media and thumbnail bytes/files;
- free disk;
- job counts by status;
- last job update;
- last jobs-worker cycle.

The backup-age warning remains SQLite-specific; PostgreSQL backups are a separate cutover prerequisite.

## Worker visibility

The durable job worker writes `last_jobs_cycle_at` on every cycle. Job failures are stored in `job.last_error` with scrubbing.

## Limits

- No external alerting or paging.
- No Prometheus endpoint.
- No per-request latency metric.
- No job log table; `job.last_error` is the durable failure record.
- OAuth callback request lines can still contain a short-lived authorization code because the HTTP access log includes the query string. Treat `logs/poster.log` as private.
