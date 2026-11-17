# REEL-004 — AI Reel ideas and storyboards

**Status:** Implemented in Reel Studio for video drafts, using the existing local
Ollama model. Suggestions are validated against real media.

## What it suggests

- topics
- hooks
- content angles
- captions
- a clip order with source file, start/end seconds, and a short reason

## Traceability

- The prompt lists only the draft’s current video, its clip sources, and up to 12
  recent videos from the same Page’s library.
- A suggested source must exactly match an available file name.
- Start/end must stay inside the measured duration.
- Invented footage, out-of-range clips, and extra items are dropped before the
  result is shown or stored.
- Suggestions are editable and never publish or queue anything.

## Applying an idea

“Use hook” or “Use caption” updates the draft through the normal material-edit
path, which invalidates an existing approval.

## Storage

The latest suggestion set is stored in `app_state` under `ideas:<post_id>`. It is
not a source of truth for the post; the draft fields remain authoritative.

## Limits

- Text/metadata only; no frame images are sent to the model.
- No storyboard timeline editing from suggestions yet.
- The model can still produce weak or generic ideas; they are editable.
- Suggestion accuracy is not guaranteed.
- Requires Ollama and the configured model to be running.
