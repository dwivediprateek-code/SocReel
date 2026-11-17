# PUB-002b — Publishing idempotency and attempt ledger

**Status:** Implemented for Facebook, Instagram, Instagram Story, and YouTube delivery attempts.  
**Schema:** version 8 (`delivery_attempt`).  
**Runtime:** SQLite by default; the attempt table is also present in the PostgreSQL schemas.

## Why

A crash after the platform accepted a request but before the database recorded it could cause a duplicate post or video on the next retry. The attempt ledger records the dangerous window explicitly.

## Attempt phases

| Phase | Meaning |
|---|---|
| `started` | Attempt row created; no request sent yet |
| `remote_started` | The request may have reached the platform |
| `published` | The platform returned a remote id |
| `retrying` | A safe pre-request/rate-limit failure will retry |
| `failed` | A definite failure; no automatic retry |
| `uncertain` | The request may have succeeded; do not auto-retry |
| `superseded` | A person chose manual retry |

## Rules

1. Every delivery attempt gets one `delivery_attempt` row.
2. `remote_started` is written before the networked publish call.
3. A `published` attempt is authoritative. If the delivery row missed the write, the next claim marks the delivery published from the attempt and does not call the platform again.
4. A `remote_started` or `uncertain` attempt blocks automatic publishing. The delivery becomes `failed` with `error_kind = uncertain` and a message telling the user to check the platform before retrying.
5. Ambiguous failures (timeout, connection reset, gateway/service errors, Instagram “request processing failed”) become `uncertain`.
6. Safe retry failures (connection refused, name-resolution failure, rate limit) stay on the normal 1/5/15/60/60-minute retry path.
7. Manual Retry supersedes the blocking attempt and deliberately starts a new one.
8. Instagram Story has its own attempt row and its own blocking/recovery behavior. A Story failure still does not fail the Reel.

## What this prevents

- Republishing a Facebook post/Reel after a crash once the request may have reached Meta.
- Republishing an Instagram Reel/photo after an ambiguous timeout.
- Re-uploading a YouTube video when the upload result is unknown.
- Repeating a successful delivery when only the delivery-row write was lost.

## What this does not do

- It cannot prove whether a platform accepted a request; it records uncertainty and requires a human check.
- It does not reconcile with the platform automatically.
- It does not change the platform API payloads or add provider idempotency keys (the APIs do not offer a general one).
- It does not create a separate outbox table; `post` + `delivery` remain the outbox.
- It does not prevent duplicates caused by manual retry without checking the platform.

## Tests

- Successful delivery writes a published attempt.
- Ambiguous timeout stops automatic retry.
- Manual retry supersedes an uncertain attempt.
- Remote-started attempt blocks republishing.
- Published attempt recovers the delivery without a second platform call.

## Next

**PUB-001 — publishing queue dashboard** should show:
- attempt phase/time per delivery;
- remote id / container id;
- uncertain state with a clear “check the platform before retrying” warning;
- manual retry controls.
