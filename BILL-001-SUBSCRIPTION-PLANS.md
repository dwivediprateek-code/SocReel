# BILL-001 — subscription plans and entitlements

**Status:** Implemented as manual private-beta entitlements. There is no payment
provider yet, so plan changes are assignment only, with no charge and no
deletion.

## Plans

| Plan | Accounts | Members | New posts / month | Knowledge sources |
|---|---:|---:|---:|---:|
| Free | 1 | 1 | 30 | 5 |
| Creator | 3 | 3 | 300 | 25 |
| Pro | 10 | 10 | 2,000 | 100 |
| Agency | 50 | 50 | 10,000 | 500 |

Prices are shown as list prices only. Nothing is billed.

## Enforcement

- Backend checks run on new posts, Prepare and Make draft, new brand knowledge
  sources, member add, and new account connections.
- Editing an existing post, queueing a draft, refreshing a token, or
  reconnecting an existing account does not consume a new slot.
- Messages name the current plan and the limit, and point to Plan settings.
- Existing content is never deleted by a plan change. If a workspace is over
  its new plan, reads and edits keep working and only new items are blocked.

## Usage

`plans.workspace_usage()` counts:

- all saved connections in the workspace;
- all workspace members;
- posts created since the first day of the current UTC month;
- all brand knowledge sources.

## Workspace plan

`workspace.plan` is schema version 20. Existing workspaces were grandfathered to
Agency during the migration so current work was not interrupted. New workspaces
start on Free.

## UI

`/settings/plan` is linked from the account menu. Owners and admins can switch
plans; other roles can view usage but not change it. Every change writes a
`plan_change` audit event with the previous plan.

## Limits

- No payment checkout, invoices, tax, trials, or proration.
- No per-seat billing or annual pricing.
- Entitlements are per workspace, not per user.
- Usage is recomputed from live rows, so it stays correct after restores.
