# REEL-005 — clip selection, trimming, and ordering

**Status:** Implemented in Reel Studio with a real FFmpeg render. Originals stay
untouched.

## Data

`post_clip` (schema version 15):

- workspace_id, account_id, post_id
- source_name
- start_ms, end_ms
- position
- created_at

A draft can hold up to 20 clips. Only video sources from the same Page are
accepted.

## UI

Open `/studio`, choose a video draft, and use **Clip editor**:

- choose a source from the Page’s library
- enter start/end seconds
- add the segment
- move a segment up/down
- remove it
- **Render clips into draft**

The page pre-fills the source video’s duration and shows each segment’s range.

## Render

- FFmpeg trims each segment with `trim`/`atrim`.
- Every segment is scaled/cropped to 1080×1920 and 30fps.
- Concatenates in the displayed order.
- Uses AAC audio only when every source has audio; otherwise video-only.
- Writes a new randomized media file; the original file remains in the library.
- Verifies size ≤ 100 MB and outputs 1080×1920.
- Updates the draft’s media path and invalidates an existing approval.
- Adds the output to the object store when possible.

## Limits

- Segments are from library videos; no frame-accurate scrubber UI yet.
- No transitions, speed changes, or per-segment audio controls.
- Mixed-resolution sources are normalized to 9:16.
- Synchronous render; very long clips may hit the request timeout.
- No undo after render, but the original and clip plan remain.
