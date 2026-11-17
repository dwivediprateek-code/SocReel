# AI-004 — composer caption/hook generator

**Status:** Implemented in Create post.

## What it does

- Adds an optional **AI brief** field.
- **Write with AI** sends the brief, the Page brand profile, and liked hashtags
  to the local model.
- Fills the hook, caption, and tags in the composer.
- Nothing is saved, queued, or published; the user must review and submit.
- The generated text remains fully editable.

## Prompt inputs

- Current brief or caption
- Brand name, industry, audience, personality, tone, languages, avoid words,
  CTA, and preferred hashtags
- Hashtags that already earned likes on this Page
- JSON-only response: hook, caption, tags, ask

## Limits

- Synchronous local model call; it can take time.
- No CTA field on the post yet; brand CTA is guidance only.
- No per-platform variant generation in this button.
- No image/frame input for a new post.
- A model failure shows the error and leaves the form intact.
- Generated claims are not fact-checked.
