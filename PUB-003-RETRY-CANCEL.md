# PUB-003 — Manual retry and cancellation

**Status:** Implemented on the Queue dashboard.

## Retry

- Retry one destination from `/queue` (`/posts/action`, `action=retry`,
  `delivery_network=...`).
- Only a `failed` or `retry` destination is retried.
- A retry supersedes a blocking attempt in `delivery_attempt` (PUB-002b).
- A successful destination is never repeated.
- The retry wakes the queue worker.

## Cancel one destination

- `action=cancel_network` with a `delivery_network`.
- Allowed for `queued`, `retry`, or `failed` deliveries.
- Refused for published, publishing, or already-cancelled posts.
- The other destinations keep their own state; a post with one cancelled and one
  queued destination stays queued.
- Cancelling the last active destination makes the post cancelled.
- The destination is recorded as `cancelled` with “Cancelled by you.”
- The action is audited as `post_cancel_network`.

## Cancel the whole post

The existing **Cancel** button still works for a `queued` or `draft` post and
cancels its queued deliveries.

## Queue display

Each destination row shows:

- delivery status, attempt count, next retry, remote id, container id, error;
- latest attempt phase/time;
- **Retry** for failed/retrying;
- **Cancel** for queued/retrying/failed.

## Limits

- No undo for a cancelled destination; queue the post again if needed.
- A destination already `publishing` cannot be cancelled mid-request.
- Cancelling a failed destination does not clear the attempt ledger history.
- No bulk cancel; one destination per request.
- Cancellation does not call the platform; it only stops future delivery.

## Tests

- Retry targets one network and keeps the other.
- Cancel one destination keeps the sibling queued.
- Cancelling the last destination cancels the post.
- A cancelled post cannot be cancelled again.
- Queue renders Retry and Cancel controls.
