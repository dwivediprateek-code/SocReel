# AI-005 — content repurposing

**Status:** Implemented in Reel Studio. One approved source becomes independent
Facebook, Instagram, and YouTube variants on a draft.

## Sources

- The selected draft's own hook, caption, and subtitle transcript.
- Another post on the same Page, chosen from the post list.
- A pasted brief, blog, or product note.

The source is not copied into a new post. The draft stores
`repurpose_kind`, `repurpose_post_id`, and `repurpose_label`, so the origin stays
visible on the draft.

## What is generated

Each chosen platform gets its own `hook` and `caption`. Variants are stored in
`post_variant`; unsaved platforms keep the master content. Re-running a
repurpose keeps variants for platforms that were not chosen.

Only connected platforms are offered:

- Facebook is always available.
- Instagram appears only when the selected Page has a linked Instagram account.
- YouTube appears only when the selected Page has a matching turned-on channel.

Threads, LinkedIn, and X are not offered because per-network variants and
publishing are not built for them here.

## Safety

- Generated text is never published or queued automatically.
- The prompt uses only the source, the Page brand profile, and approved brand
  knowledge sources.
- Captions are capped at 2,200 characters.
- The output is parsed as JSON and only known platform keys are accepted.

## UI

Reel Studio shows a **Repurpose** panel for the selected draft. It offers the
source choice, a post selector, a brief box, and platform checkboxes. A success
notice links back to the same draft.

## Limits

- No automatic video re-cutting per platform. Variants reuse the master media
  unless the composer's variant media selector is used.
- No back-translation or length-aware truncation beyond the caption cap.
- The model is local (`ollama_chat`); a failed call leaves the draft unchanged.
