# UI-002 — Navigation shell

**Status:** Approvals are now a first-class navigation item; Create links respect
the signed-in role.

## What exists

- Approvals appears in the top navigation, sidebar, and mobile bottom bar.
- Active routes highlight Approvals, Queue, Library, Calendar, Overview, and
  Connections.
- Workspace selector remains in the top bar.
- Create post is hidden for roles that cannot create content (viewer, analyst)
  when auth is enabled.
- Owners, admins, and editors keep Create post.
- With auth disabled, the existing local install keeps every link.

## Limits

- The mobile bottom bar now has seven items; on a very narrow phone it may
  scroll rather than wrap.
- No pending-approval badge count in the nav.
- No per-role hiding of read-only Connections; the backend still guards POSTs.
- No collapsible sidebar state.
