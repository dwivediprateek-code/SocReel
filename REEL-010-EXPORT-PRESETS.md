# REEL-010 — Platform export presets

**Status:** Implemented in Reel Studio. Presets render a new vertical file; the
original stays untouched.

## Presets

| Key | Output | Limit |
|---|---|---|
| `instagram_reel` | 1080×1920, 30fps, H.264/AAC, 8 Mbps | 90s |
| `facebook_reel` | 1080×1920, 30fps, H.264/AAC, 8 Mbps | 90s |
| `youtube_short` | 1080×1920, 30fps, H.264/AAC, 10 Mbps | 60s |

Definitions live in `presets.py` with `version: 1`.

## Export behaviour

- Only a video draft can be exported.
- A clip longer than the preset limit is refused with the measured duration.
- FFmpeg scales/crops to 9:16, sets 30fps, H.264 `yuv420p`, AAC 48kHz stereo
  when the source has audio, and `+faststart`.
- Output is capped at 100 MB.
- The exported dimensions are probed and must equal 1080×1920.
- A new random media file is written; the draft points at it.
- The original media remains in the library.
- The exported file is added to the object store when possible.
- A material edit invalidates an existing approval.

## Route

`POST /studio/export` with `post_id` and `preset`.

## Limits

- No interactive trim before export; use the preset as-is or trim separately.
- No per-platform bitrate testing against the live APIs.
- No HDR/colour-space handling.
- No batch export.
- No preset editor; presets are code-defined and versioned.
- Export runs synchronously in the request.
