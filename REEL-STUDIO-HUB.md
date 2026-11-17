# Reel Studio hub

**Status:** `/studio` is the production workspace for Reel tools. Planning is
the single Prepare and caption-prompt surface; Studio links to it instead of
duplicating those forms.

## What it shows

- Draft count, reel-footage count, library count, posting slots.
- Smart times for this Page.
- A link to Planning for Prepare drafts and the caption prompt.
- Reel folder videos with **Make draft**.
- Draft strip with selection, queue, delete, trial/comment actions.
- Recent workspace media with a link to Library.

## Navigation

Reel Studio appears in the top navigation and sidebar. The mobile bottom bar
uses Studio in place of Library (Library remains in the top/sidebar and on the
Studio page).

## What is honest about it

- The page does not invent clipping or subtitle controls that do not exist.
- The existing prepare job, local reel folder, cover selection, music mixing,
  and quality checks run on Planning.
- Clips, subtitles, AI ideas, and export presets are available from Studio.

## Tests

- Studio renders with a connected Page and exposes smart times, a Planning link, footage, and media.
- Studio renders a connect-first state without a Page.
