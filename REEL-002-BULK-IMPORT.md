# REEL-002 — Bulk media import

**Status:** Implemented on top of REEL-001.

## What exists

- `/library` accepts multiple files in one upload.
- Every file is validated independently.
- A duplicate (same SHA-256 in the workspace) is skipped without failing the batch.
- An invalid or unreadable file is reported and skipped; the remaining files are saved.
- The result page reports uploaded, duplicate, and failed counts with the first few
  file names and reasons.
- Width, height, and duration are probed with `ffprobe` and stored with the file.
- The library card shows kind, size, post usage, dimensions, and duration.
- Thumbnails are generated from the stored file; originals are unchanged.

## Batch outcomes

| Outcome | Behaviour |
|---|---|
| Valid new file | Saved, tagged, probed, thumbnailed |
| Duplicate content in this workspace | Skipped, counted |
| Unsupported extension | Reported, batch continues |
| Disguised file (wrong content) | Reported, batch continues |
| Empty file | Reported, batch continues |
| Over 100 MB | Reported, batch continues |

## Data

`media_file` gains `width`, `height`, and `duration_ms` (schema version 10).
Files without those values still appear; the card simply omits the line.

## Limits

- No resumable upload.
- No background import job; the browser waits for the batch.
- No drag-and-drop folder import.
- One request still has the server body limit; very large batches should be split.
- No automatic retry of a failed file.
- `ffprobe` runs synchronously per accepted file; a missing `ffprobe` leaves
  dimensions and duration blank.
- No frame extraction beyond the single thumbnail.
- No bulk tag/delete.

## Tests

- A good file and a bad file in one batch: one saved, one reported, request succeeds.
- Disguised image is reported and nothing is stored.
- Stored dimensions and duration render on the library card.
- Duplicate content is skipped.
