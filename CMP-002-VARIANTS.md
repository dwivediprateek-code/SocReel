# CMP-002 — Platform-specific content variants

**Status:** Implemented. A post has one master entry and optional independent
Facebook/Instagram variants.

## Data model

`post_variant` (schema version 11) stores one row per post and network:

- `workspace_id`
- `post_id`
- `network`
- `caption`
- `hook`
- `media_path`
- `media_kind`
- `public_image_url`
- `settings_json`
- timestamps

`UNIQUE(post_id, network)`. A missing row means the destination uses the
master post.

## How a variant is applied

`variant_post(db, post, network)` overlays the saved row on the master in
memory. Publishing uses that overlay for:

- Facebook caption/hook, photo/Reel file
- Instagram caption/hook, feed photo URL, Reel file
- Instagram Story file (it uses the Instagram variant)
- YouTube title/description/file (the table supports it, although the composer
  currently edits Facebook and Instagram only)

The master row is never overwritten by a variant edit.

## Composer

`/compose` now has a **Per-network variants** section for each selected
destination:

- “Use different content for Facebook/Instagram”
- caption override
- hook override
- media override from the workspace library
- public image URL override

Leaving a variant off keeps the master. Turning it off again deletes the variant
row. An edit pre-fills the saved variant.

## Validation

Each enabled variant is validated as its own destination:

- Instagram still cannot take a text-only variant.
- Instagram feed photos still need a public https URL.
- Story/Reel length and size limits use the variant media.
- Variant media must exist and belong to the same workspace/account.
- A failed validation keeps the master post unmodified.

A draft can hold an incomplete variant; validation is completed when it is
queued.

## Limits

- Media overrides choose an existing Library file. Separate per-network
  uploads in one composer submission are not built yet.
- Only Facebook and Instagram appear in the composer variant editor.
- `settings_json` is stored but has no editor yet; trial and comment-prompt
  settings remain post-level.
- The phone preview shows the master content, not each variant.
- No variant history/versioning.
- Deleting a post cascades its variant rows in PostgreSQL; SQLite cleanup is
  handled by the existing delivery/post cleanup paths.

## Tests

- Variant caption/hook applies only to its network.
- Variant media is independent.
- Publishing sends each variant to its destination.
- Removing a variant restores master content.
- Composer saves and pre-fills a variant.
- An invalid Instagram variant is rejected without saving.
- Duplicating a post copies its variants; deleting a draft removes them.
