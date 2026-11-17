# RPT-001 — analytics report builder

**Status:** Implemented at `/reports` for the selected Page.

## What it shows

- 7 / 30 / 90-day range
- All / Instagram / Facebook filter
- Views, reach, likes, comments, saves, shares, post count
- Growth from saved metric points
- Top posts by views, then likes + comments
- Campaign post/published counts
- CSV download of the post rows

## Scope

Only saved analytics are used. The report is Page-scoped and never mixes other
accounts in the workspace.

## Limits

- Growth needs at least two metric points inside the range.
- No PDF export yet (`RPT-002`).
- No scheduled email delivery (`RPT-003`).
- No custom date picker; fixed 7/30/90 ranges.
- Campaign counts are based on current post assignment, not historical changes.
- Missing metrics remain zero/blank rather than being estimated.
