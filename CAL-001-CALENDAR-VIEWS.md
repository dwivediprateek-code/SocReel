# CAL-001 — Day and list calendar views

**Status:** Implemented on Planning.

## Views

| View | URL | Behaviour |
|---|---|---|
| Week | `/schedule` | Existing drag/drop week |
| Month | `/schedule?view=month` | Existing four-week month |
| Day | `/schedule?view=day&day=YYYY-MM-DD` | One day, read-only |
| List | `/schedule?view=list` | Next 30 days, read-only |

Day and list views show time, status, network badges, and a link to the post.
Week and month keep the existing drag/drop, selection, queue, delete, and side
panel behaviour.

## Limits

- Day/list are read-only; drag scheduling is only in week/month.
- Day defaults to today when `day` is missing or invalid.
- List is fixed at 30 days.
- No per-view saved filter yet; the existing network filter still applies.
- No virtual scrolling for a very large list.
