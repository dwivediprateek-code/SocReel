# REEL-006 — transcription and subtitle editor

**Status:** Implemented in Reel Studio for video drafts.

## Editor

Open `/studio?draft=<id>` → **Subtitles**:

- **Transcribe audio** — extracts mono 16 kHz WAV with FFmpeg, runs the local
  Whisper small model with SRT output, parses timed cues, stores them.
- **Save subtitles** — edit SRT text directly and save.
- **Burn into draft** — renders a new 1080×1920 30fps H.264 copy with the
  subtitles burned in.

The original media stays in the Library. The draft points at the burned copy and
an existing approval is invalidated.

## Data

`post_subtitle` (schema version 16):

- workspace_id, account_id, post_id
- start_ms, end_ms
- text
- position
- created_at

Up to 500 cues per draft; each cue text is capped at 300 characters.

## SRT handling

- Parses `HH:MM:SS,mmm --> HH:MM:SS,mmm`
- Rejects empty/reversed cues
- Formats a standard SRT block for editing and FFmpeg

## Limits

- Burn-in uses a fixed readable style; no per-cue position or animation.
- Whisper runs synchronously and may take minutes on long videos.
- No word-level karaoke or speaker labels.
- No live preview of the rendered subtitles before burn.
- No automatic re-transcription when the media changes.
- Only drafts can be transcribed/burned; queued/published posts are unchanged.
