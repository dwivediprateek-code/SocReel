# REEL-001 — Workspace media library

**Status:** Foundation implemented.

## What exists

- `/library` workspace-scoped media page.
- Upload one or more images/videos.
- Content validation before storage.
- Duplicate detection by SHA-256 within the workspace.
- Tags and tag editing.
- Search by file name or tags.
- Image/video filter.
- Thumbnail or video still.
- File size, kind, post usage count, created time.
- Delete only when no post uses the file.
- Existing `media/` files are adopted into the library view from `media_file` ownership.

## Data

`media_file` now carries:

- `name`
- `account_id`
- `workspace_id`
- `kind`
- `size`
- `sha256`
- `tags`
- `created_at`

The file bytes remain in `media/`; the database holds metadata and ownership. Originals are not overwritten.

## Routes

| Route | Purpose |
|---|---|
| `GET /library` | List/search/filter media |
| `POST /library/upload` | Upload one or more files |
| `POST /library/tag` | Save tags |
| `POST /library/delete` | Delete an unused file |

## Limits

- 200 files shown per view.
- No pagination yet.
- No folders/collections.
- No bulk tag/delete.
- No duplicate merge/review queue; duplicates are skipped on upload.
- No object storage; files remain local.
- No image transformation or crop; thumbnails are generated on demand.
- Workspace authorization is enforced; media names remain random 16-hex names.

## Tests

- Library listing, tags, and delete.
- Upload validation and duplicate skipping.
- Disguised image rejection.
