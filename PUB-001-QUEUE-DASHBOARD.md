# PUB-001 — Publishing queue dashboard

**Status:** Read-only queue diagnostics plus per-network Retry/Cancel controls.  
**Route:** `/queue`  
**Scope:** The signed-in workspace; Page rows are further scoped by workspace membership.

## What it shows

- Post status, Page, scheduled time, caption/hook.
- One row per destination: Facebook, Instagram, Instagram Story, YouTube.
- Delivery status (`queued`, `retrying`, `publishing`, `published`, `failed`, `cancelled`, `skipped`).
- Attempt count, next automatic attempt time, remote id, container id.
- Stored error text.
- Latest `delivery_attempt` phase and time.
- A per-network **Retry** button for `failed`/`retrying` deliveries.
- **Cancel** for queued/draft posts.
- **Cancel <network>** for a queued/retrying/failed destination (PUB-003).

## Filters

`/queue?status=active|all|queued|retrying|publishing|failed|published|cancelled`

- `active` is the default: queued, retrying, publishing, and failed.
- `all` includes every non-deleted post.
- Specific filters show one post status.

## Safety

- Retry uses the same `/posts/action` path as Planning.
- A retry supersedes the blocked attempt in `delivery_attempt`.
- A successful destination is never repeated.
- An `uncertain` attempt is shown with its error; the user must check the platform before pressing Retry.
- The dashboard does not call the platform.

## Limitations

- No pagination yet; it lists the current workspace history.
- No bulk retry/cancel; per-destination cancel exists.
- No attempt-history expansion beyond the latest attempt.
- No alert/notification feed; it is a manual review surface.
- The queue still relies on the post/delivery queue for publishing; INF-002 durable jobs currently cover analytics refresh.

## Tests

- Queue renders caption, Page, delivery state, latest attempt phase, and Retry.
- Status filter excludes other statuses.

## Next

**REEL-001 — workspace media library** or the next backlog item after the publishing foundation.
