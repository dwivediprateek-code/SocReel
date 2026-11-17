# CAL-003 — Campaign calendar organization

**Status:** Implemented on Planning.

## What exists

- Workspace-scoped campaigns with name, colour, start date, and end date.
- Campaign filter on Planning (`?campaign=<id>`).
- Campaign badge and colour on week, day, and list cards.
- Assign/clear a campaign from the post side panel.
- Create and delete campaigns in the Campaigns fold.
- Deleting a campaign clears `post.campaign_id`; posts are kept.

## Data

`campaign`:

- id, workspace_id, name, colour, start_date, end_date, created_at, updated_at

`post.campaign_id` is nullable. A campaign from another workspace cannot be
assigned.

## Limits

- No campaign-level analytics rollup yet.
- No campaign filter on Analytics or Queue.
- No auto-assignment by date range; dates are labels for now.
- Deleting a campaign does not delete posts.
- No campaign edit form after creation; delete and recreate.
- No campaign colour accessibility contrast check.

## Tests

- Create, assign, filter, and delete a campaign.
- Another workspace cannot assign its campaign to a post.
