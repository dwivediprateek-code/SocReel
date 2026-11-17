# AI-001/AI-002 — per-Page brand profile and voice

**Status:** Implemented. Brand memory is scoped to the selected Page inside the
workspace, so Jeevan Mantra and Aanya Shetty keep separate voices.

## Fields

- Brand name
- Industry
- Audience
- Personality
- Voice and tone
- Languages
- Avoid words or claims
- Preferred CTA
- Preferred hashtags

## Where it is used

- Prepare caption generation appends the brand rules to the caption prompt.
- AI Reel ideas appends the same brand rules.
- Nothing is published automatically; the generated text remains editable.

## Storage

`brand_profile` (schema version 17), unique on `(workspace_id, account_id)`.

## UI

`/settings/brand`, linked from the account menu. The page shows the selected
Page and saves only that Page’s profile.

## Limits

- No document upload or retrieval; fields are short text.
- No automatic language detection beyond the explicit languages field.
- Brand rules are guidance, not a hard content filter.
- No version history.
- The reply tone remains a separate control.
