# AI-009 — smart scheduling recommendations

**Status:** Implemented in Reel Studio from measured Page data.

## What it does

- Reads dated `post_stat` rows for the selected Page over 90 days.
- Computes engagement from likes, comments, saves, and shares; falls back to
  views when engagement is zero.
- Requires at least **5 dated posts**.
- Ranks weekday + hour buckets with at least 2 posts.
- If no weekday bucket qualifies, falls back to hour-only (“Any day”).
- Shows average engagement, sample size, lift versus the Page average, and a
  confidence label (low/medium/high).
- **Use time** opens Create post prefilled for that time; the saved schedule is
  never changed automatically.

## Limits

- Small samples are labelled low confidence rather than hidden.
- No timezone other than IST.
- No automatic schedule rewrite.
- No paid/boosted performance, reach, or follower-quality model.
- Uses saved analytics, not live platform data.
- The 90-day window is fixed.
