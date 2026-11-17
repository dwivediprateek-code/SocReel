# CMP-001 — Composer publish modes

**Status:** Create post now offers three modes: Save draft, Publish now, and Schedule post.

## Publish now

`intent=publish_now` stores the post as `queued` with `publish_at = now` and wakes
the queue worker. The worker claims it on its next cycle, normally within
seconds.

It is not a separate publishing path: the same delivery records, attempt
ledger, retry rules, per-destination state, and uncertain-state handling apply.

## Approval interaction

- A draft with no approval history may be published now.
- A pending, rejected, or changes-requested draft is blocked with the approval
  reason.
- A draft that has any approval history must be approved and queued from
  Planning; Publish now is refused to prevent bypassing the approved version.

## Limits

- The worker still runs in the app process and checks every 30 seconds, so
  “now” means the next worker cycle, not an in-request platform call.
- No synchronous platform response in the browser.
- A scheduled post remains the normal mode for future times.
- Publish now does not skip media/capability validation.
