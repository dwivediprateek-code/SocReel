# DASH-002 — Needs-attention panel

**Status:** Implemented on the Analytics home.

The Analytics page now shows a compact **Needs attention** panel when the current workspace has:

- failed posts, linked to `/queue?status=failed`;
- retrying posts, linked to `/queue?status=retrying`;
- drafts not queued, linked to `/schedule`;
- active connections with a login warning, linked to `/connections`.

The panel is workspace-scoped and uses the same post/delivery data as the queue. It is informational only; actions stay on Queue, Planning, or Connections.

## Limits

- No media-error aggregation yet.
- No approval items yet.
- No dismiss/snooze state.
- The panel is hidden when all counts are zero.
