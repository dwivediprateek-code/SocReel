# CMP-003 — Platform post previews

**Status:** Implemented in Create post.

## What exists

The composer preview column now has two switchable rows:

1. **Platform:** Instagram, Facebook, YouTube Shorts, LinkedIn, X
2. **Shape:** Feed 4:5, Square 1:1, Story 9:16

Switching platform updates the format/limit note:

- Instagram — 2,200 characters, feed 4:5 or Reel 9:16
- Facebook — 63,206 characters, text/photo/Reel
- YouTube Shorts — video only, 9:16, publishing when a channel matches
- LinkedIn — 3,000 characters, preview only
- X — 280 characters, preview only

Scrolling to the preview does not publish anything.

## Limits

- This is an approximation, not a pixel-perfect platform renderer.
- LinkedIn and X show preview only; publishing is not built.
- Facebook image/Reel layout is representative, not Meta's exact chrome.
- No preview of per-destination variants yet; the preview shows the master content.
- No device-specific font metrics.
- No live validation for the preview-only networks.

## Tests

- The composer renders the platform tabs, YouTube Shorts, LinkedIn, and X.
- The preview-only label is present.
