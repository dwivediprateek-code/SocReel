# COL-001 — Draft approval workflow

**Status:** Implemented. Optional until a draft is submitted.

## Why it does not block the existing queue

Posts that were never submitted still queue exactly as before. The 187 queued
posts and future Prepare drafts are not forced through approval. A draft enters
the workflow only when someone presses **Submit for approval**.

## States

| Status | Meaning | Can queue? |
|---|---|---|
| no row | Never submitted | Yes |
| `pending` | Waiting for an owner or admin | No |
| `approved` | Accepted for this content fingerprint | Yes |
| `rejected` | Declined; comment required | No, until a new submission |
| `changes_requested` | Needs edits; comment required | No, until a new submission |
| `invalidated` | A material edit cleared the decision | No, until a new submission |

## Versions

Each submission increments `version`. Approve, reject, and request-changes keep
that version and the content fingerprint. A material edit — caption, hook,
media, public URL, networks, tags, cover, or a variant — writes `invalidated`
and the next submission becomes the next version.

## Who can do what

| Action | Role |
|---|---|
| Submit | Editor or higher |
| Approve, reject, request changes | Owner or admin |
| Read `/approvals` | Any workspace member |

A decision is workspace-scoped. Another workspace cannot submit or decide.

## Routes

| Route | Purpose |
|---|---|
| `GET /approvals` | Pending drafts in this workspace |
| `POST /approvals/submit` | Submit the current draft |
| `POST /approvals/decide` | `decision=approve|reject|changes` |

Create post shows the latest decision and a submit form while editing a draft.

## Limits

- No per-form comment thread beyond the decision comment and history rows.
- No email notification.
- No separate approver assignment.
- Self-approval is allowed for an owner or admin so a one-person workspace works.
- Queued and published posts are not pulled back into approval.
- The phone preview and calendar do not yet show approval state on every card.

## Tests

- An unsubmitted draft still queues.
- Submit blocks queue until an owner approves.
- An editor cannot decide.
- Reject and request-changes require a comment and block queue.
- A material edit clears approval and requires version 2.
- Another workspace cannot submit the draft.
