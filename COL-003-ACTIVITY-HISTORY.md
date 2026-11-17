# COL-003 — Team activity history

**Status:** Implemented at `/settings/activity`.

## What exists

- Workspace-scoped audit trail from the existing `audit_log` table.
- Newest first, latest 200 entries.
- Columns: when (IST), who, action, target, detail, and IP for owners/admins.
- Search across action, target, detail, and actor email.
- Action filter built from the actions present in this workspace.
- Clear filters link.
- Link in the account menu and on the Members page.

## Who can see what

| Role | Access | IP addresses |
|---|---|---|
| Owner | Yes | Yes |
| Admin | Yes | Yes |
| Editor | Yes | No |
| Analyst | Yes | No |
| Viewer | Yes | No |

The query always includes `workspace_id = current workspace`; another
workspace's entries never render.

## What is recorded

The app already records:

- registration, verification, login, logout, password reset/change, email change,
  deletion request;
- workspace create, update, switch;
- member add, role change, remove;
- post save/queue/move/delete and other `post_*` actions;
- publishing success, retry, failure, uncertainty, blocked content, recovery;
- connection connect/disconnect/refresh actions.

System actions during publishing have no user id and render as **System**.

## Safety

- Actions are best-effort: an audit write never fails the user action.
- Details are scrubbed by the caller before storage where they can contain tokens.
- The page is read-only; it cannot edit or delete history.
- IP is hidden from non-managers.

## Limits

- Shows the latest 200 entries; there is no page-next control yet.
- No CSV/JSON export.
- No retention policy; audit rows grow with use.
- No tamper-evidence/hash chain.
- No per-post timeline view; this is a flat workspace log.
- Old actions before the audit table existed are not backfilled.

## Tests

- Activity shows this workspace only.
- Owners see IP addresses.
- A viewer can read activity and does not see the IP column.
- Action/search filters narrow the result.
