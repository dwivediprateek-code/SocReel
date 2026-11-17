# INF-003 — Content-addressed media storage

**Status:** Local object store implemented and populated. S3 adapter implemented
but not activated because no S3-compatible bucket or `boto3` client is available
on this host.

## What exists

- `object_store.py`:
  - `LocalObjectStore` under `objects/<sha-prefix>/<sha256>`.
  - SHA-256 keys only; caller paths are rejected.
  - atomic writes, mode 600, hard links from `media/` when possible.
  - `put_bytes`, `put_path`, `read`, `exists`, `delete`, `verify`.
  - `S3ObjectStore` for `SOCREEL_S3_BUCKET` with `SOCREEL_S3_PREFIX`,
    `SOCREEL_S3_ENDPOINT`, and `SOCREEL_S3_REGION`.
- `sync_media_objects.py`:
  - copies/hard-links `media/` into the store,
  - writes `objects/manifest.json` name → SHA-256/size,
  - backfills empty `media_file.sha256`,
  - `--verify` re-hashes every object.
- `/media/<name>` falls back to the object store when the local file is missing,
  using the saved SHA-256. Local objects keep range/ETag support; the S3 path
  serves bytes for now.

## Live result

```text
objects: 589
added: 589
sha backfilled: 402
verify: ok
```

The local store uses hard links, so `du` reports about 1.5 GB but the bytes are
shared with `media/`; it is not a second full copy.

## Configuration

```env
# local (default)
SOCREEL_OBJECT_DIR=/home/prateekdwivedi/personal-poster/objects

# S3-compatible (requires boto3)
SOCREEL_S3_BUCKET=socreeel-media
SOCREEL_S3_PREFIX=workspace-1
SOCREEL_S3_ENDPOINT=https://...
SOCREEL_S3_REGION=...
```

If an S3 bucket is configured but `boto3` is missing, startup logs a warning and
falls back to the local store rather than failing.

## Limits

- No S3 bucket is live; publishing and FFmpeg still read local `media/` paths.
- `boto3` is not installed and system `pip` is unavailable, so the S3 adapter is
  code-only on this host.
- Thumbnails remain local.
- No signed URLs, lifecycle rules, multipart resume, or object-level workspace
  ACLs yet.
- The object store is not in the pCloud media snapshot; the weekly media copy
  covers the same bytes.
- A missing local file falls back to the object store, but creating new posts
  still writes `media/` first.

## Tests

- Local store deduplicates identical bytes and verifies SHA-256.
- Invalid keys/traversal are rejected.
- `/media` serves from the object store when the local file is missing.
