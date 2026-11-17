# WKS-003 extension — Page/account isolation inside a workspace

**Status:** Implemented. Workspace membership still controls access; the selected
Page/account controls content separation.

## What is now Page-scoped

- Queue dashboard and attempt history
- Library list, uploads, duplicate detection, tags, delete, and media serving
- Calendar week/month/day/list
- Studio drafts, footage, and media
- Approvals queue and submit/decide
- Campaign list/create/delete/assignment
- Analytics needs-attention, overview counts, week lines, and current Page data

## What stays workspace-level

- Members, roles, workspace settings, and activity history
- Health and infrastructure counters
- Connections list (you need to see other Pages to switch)
- Workspace-level billing/usage later

## Switching

The top-bar Page menu calls `/account`. The chosen `account_id` is stored in the
session when auth is on and in app state otherwise. Switching from Queue,
Library, Studio, Calendar, Approvals, or Overview stays on the same page.

## Data changes

Schema version 14 adds:

- `campaign.account_id`
- `post_approval.account_id`

`post.account_id` and `media_file.account_id` were already present and are now
used consistently by the list and detail paths.

## Limits

- Legacy rows with a null account id are visible only when no Page filter is
  applied; the live migration backfilled the normal account rows.
- Activity entries are still workspace-level because the audit table has no
  account column.
- Workspace-level aggregate analytics pages (billing/usage later) are not added.
- A direct URL for another Page's random media name is denied when a session is
  present; unauthenticated media remains controlled by `META_PUBLIC_BASE_URL`.

## Tests

- Queue, Library, Calendar, and Campaigns show only the selected Page.
- Approval queue only lists the selected Page.
- Switching Page from Queue stays on Queue.
