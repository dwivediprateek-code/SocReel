# DASH-001 — Workspace overview dashboard

**Status:** Implemented on the Analytics/home page.

## What exists

A **Workspace overview** panel appears above the network filters:

| Stat | Link |
|---|---|
| Published | `/queue?status=published` |
| Scheduled (queued + retrying) | `/queue?status=queued` |
| Drafts | `/schedule` |
| Failed | `/queue?status=failed` |
| Accounts | `/connections` |

Two columns follow:

- **Upcoming** — the next four future scheduled posts (queued, retrying, or a
  scheduled draft), with their India-time slot and status, linked to the post.
- **Recent activity** — the latest four audit entries in this workspace, linked
  to `/settings/activity`.

## Scope and states

- Counts, upcoming posts, and activity are all scoped to the signed-in
  workspace.
- Empty states: “Nothing scheduled yet.” and “No activity yet.”
- The existing network filter still narrows the analytics below; the overview
  summarises the whole workspace.
- Existing database/health errors still render through the page's normal error
  path.

## Date range

The analytics trend has 7 / 30 / 90-day links. The default is 90 days so an
older two-point history still draws. The range filters the saved metric points
used by the trend chart; the workspace overview stats remain all-time and the
snapshot tiles remain the 30-day numbers from the last Refresh.

## Limits

- The overview counts are all-time and upcoming is future-only; the range
  selector only changes the trend series.
- Snapshot tiles are still the last 30 days from Refresh.
- No growth chart in this panel; the existing analytics charts cover growth and
  engagement.
- No loading skeleton; the page is server-rendered.
- No per-platform publishing split in the limited panel; the network filter and
  Queue cover that.
- Recent activity is audit-log based, so actions performed before the audit
  table existed do not appear.

## Tests

- Published/scheduled/draft/failed/account counts render.
- The next upcoming post and a recent audit action render with links.
