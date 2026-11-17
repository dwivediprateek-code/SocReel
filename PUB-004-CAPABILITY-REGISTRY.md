# PUB-004 — Platform capability registry

**Status:** Implemented in `capabilities.py`.

## Why

The composer, the scheduler, and the publishing worker each used to carry
their own idea of what a destination accepts. That allowed a post to be
queued and then fail at publish time with a platform error.

## One registry

`capabilities.py` defines every destination this app knows about:

| Destination | Text | Image | Video | Caption ceiling | Built |
|---|---|---|---|---|---|
| Facebook | yes | yes | yes | 63,206 | yes |
| Instagram | no | yes | yes | 2,200 | yes (3–90s video) |
| Instagram Story | no | no | yes | — | yes (3–60s video) |
| YouTube | no | no | yes | 5,000 | yes |
| Threads | yes | yes | yes | 500 | no |
| X | yes | yes | yes | 280 | no |
| LinkedIn | yes | yes | yes | 3,000 | no |

The app keeps its own 2,200-character storage ceiling. A platform limit can
be stricter, never looser.

The registry also carries video length and size limits (see CMP-004). They are
checked when `ffprobe` can measure a local file.

## Shared rules

`capabilities.reasons(...)` returns the human-readable reasons a destination
cannot take a piece of content:

- Instagram cannot take text-only posts.
- Instagram feed photos need a public https image URL the platform can fetch.
- YouTube and Instagram Story take video only.
- Unbuilt networks say so instead of failing later.

## Where it is used

1. **Composer** — validation, and the “What can each network take?” help text
   is generated from the registry.
2. **Scheduler / publisher** — `publish_claimed` checks the registry before
   starting a remote attempt. Content the destination cannot accept is marked
   `failed` with `error_kind = permanent`, and the platform is never called.
3. **Queue** — the stored permanent error explains why the destination was
   blocked.

## What this does not do

- It does not verify live platform permissions or OAuth scopes.
- It does not download or probe media dimensions, duration, or codec.
- It does not guarantee a platform will accept a file; runtime errors and
  uncertain attempts are still handled by PUB-002b.
- It does not enable Threads, X, or LinkedIn publishing; those remain separate
  integration tickets.
- The caption ceilings are implementation limits, not a complete copy of each
  platform’s policy.

## Tests

- Registry media support, build flags, and caption ceiling selection.
- Composer shows registry guidance.
- Scheduler blocks a text-only Instagram post without calling Instagram.
