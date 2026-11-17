# CAL-002 — Unscheduled content drawer

**Status:** Implemented on the Planning page.

## What exists

The draft strip on `/schedule` is now an unscheduled-content drawer:

- Every draft card is draggable.
- Dragging a card onto a calendar day uses the existing `/planner/settings`
  `move` action: the day changes, the clock time stays.
- A filter box hides cards by hook, caption, tag, or media kind.
- **Unscheduled only** hides drafts that already have a future scheduled time.
- The drawer shows how many drafts are currently unscheduled.
- A card still supports the existing checkbox selection, Queue, Delete, Trial,
  Comment ask, network toggles, and Edit link.

## Safety

- Only the current workspace/Page rows are rendered (`list_posts` is scoped).
- `move_post` re-checks the post's workspace/Page and only moves `draft` or
  `queued` rows.
- The target minute is validated for collisions.
- A time already in the past is refused with a message.
- The drawer does not publish anything.

## Limits

- Filtering is client-side; it does not add a server-side search endpoint.
- No campaign/status filters yet.
- No virtual scroll; a very large draft list renders in full.
- No multi-select drag; dragging moves one card.
- Dropping on a day keeps the card's existing clock time. To choose a new time,
  open the post.

## Tests

- Unscheduled and scheduled drafts both render with `data-post`.
- The data attributes distinguish scheduled from unscheduled.
- The drawer exposes the filter input, the unscheduled-only toggle, and the
  unscheduled count.
- Draft cards are draggable.
