# CMP-004 — Media and platform validation

**Status:** Implemented with PUB-004's registry.

## Checks added to the composer

When a local file can be measured with `ffprobe`:

| Destination | Video length | File size |
|---|---|---|
| Facebook | 1 second – 4 hours | 100 MB |
| Instagram Reel | 3 – 90 seconds | 100 MB |
| Instagram Story | 3 – 60 seconds | 100 MB |
| YouTube | 1 second – 12 hours | 100 MB |

The 100 MB ceiling is also the app's upload limit, so it is enforced before
storage as well.

Still enforced by the existing composer rules:

- Instagram feed photos need a public `https` image URL.
- Instagram cannot take a text-only post.
- YouTube and Story take video only.
- A video file and an image URL cannot be combined.
- A past schedule time is refused.

## Measurement

- `ffprobe` reads width, height, and duration.
- If `ffprobe` is missing or cannot read the file, length/size checks are skipped
  rather than blocking a file that might be valid.
- New uploads are probed after validation and before the post is saved.
- A rejected new upload is deleted again; a rejected edit never removes the
  existing file.

## Where it is used

- Composer submit (`/compose`).
- The same registry is used by the publisher (PUB-004).
- The Library stores the measured dimensions/duration for review.

## Limits

- No aspect-ratio, codec, frame-rate, bitrate, or audio-track validation.
- No platform-side permission/eligibility check.
- No client-side pre-check; the server validates on submit.
- Duration is the container duration, not the trimmed clip length.
- Rules are implementation limits, not a complete copy of every platform policy.
- Unreadable files can still fail at publish time and are handled by PUB-002b.

## Tests

- Instagram Reel over 90 seconds is refused with a clear reason.
- A 10-second Reel passes.
- A 61-second Story is refused by the shared registry.
- An oversized video is refused by the shared registry.
