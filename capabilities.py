"""Platform capability registry.

One place for what each destination can accept, so the composer, the
scheduler, and the publishing queue agree instead of each carrying its own
copy of the rules.

The limits below follow the public API documentation for each platform. They
are deliberately conservative: where a limit is enforced by the platform and
not by this app, the app still keeps its own caption ceiling.
"""

from __future__ import annotations

# The app has always stored at most 2,200 characters. The registry can be
# stricter for a platform, never looser than this ceiling.
APP_CAPTION_LIMIT = 2200

PLATFORMS = {
    "facebook": {
        "label": "Facebook",
        "media": ("text", "image", "video"),
        "caption_limit": 63206,
        "story": False,
        "build": True,
        "note": "Text, a photo, or a Reel.",
        "video_seconds": (1, 14400),
        "video_bytes": 100 * 1024 * 1024,
    },
    "instagram": {
        "label": "Instagram",
        "media": ("image", "video"),
        "caption_limit": 2200,
        "story": True,
        "build": True,
        "note": "Feed photos need a public https URL. Video publishes as a Reel.",
        "video_seconds": (3, 90),
        "video_bytes": 100 * 1024 * 1024,
    },
    "instagram_story": {
        "label": "Instagram Story",
        "media": ("video",),
        "caption_limit": 2200,
        "story": False,
        "build": True,
        "note": "Sent alongside an eligible Reel; it never blocks the Reel.",
        "video_seconds": (3, 60),
        "video_bytes": 100 * 1024 * 1024,
    },
    "youtube": {
        "label": "YouTube",
        "media": ("video",),
        "caption_limit": 5000,
        "story": False,
        "build": True,
        "note": "Video only. Shorts use the vertical video preset.",
        "video_seconds": (1, 43200),
        "video_bytes": 100 * 1024 * 1024,
    },
    "threads": {
        "label": "Threads",
        "media": ("text", "image", "video"),
        "caption_limit": 500,
        "story": False,
        "build": False,
        "note": "Not built yet.",
    },
    "x": {
        "label": "X",
        "media": ("text", "image", "video"),
        "caption_limit": 280,
        "story": False,
        "build": False,
        "note": "Not built yet.",
    },
    "linkedin": {
        "label": "LinkedIn",
        "media": ("text", "image", "video"),
        "caption_limit": 3000,
        "story": False,
        "build": False,
        "note": "Not built yet.",
    },
}

# Networks this build can actually deliver to.
BUILT = tuple(name for name, spec in PLATFORMS.items() if spec["build"])

# Networks that can carry the same content as Facebook/Instagram.
COMPOSER = ("facebook", "instagram")


def platform(network):
    return PLATFORMS.get(str(network or "").lower())


def label(network):
    spec = platform(network)
    return spec["label"] if spec else str(network or "Unknown")


def built(network):
    spec = platform(network)
    return bool(spec and spec["build"])


def media_kinds(network):
    spec = platform(network)
    return spec["media"] if spec else ()


def supports(network, media_kind):
    """True when the destination accepts text, an image, or a video."""
    kind = media_kind or "text"
    return kind in media_kinds(network)


def caption_limit(network, app_limit=APP_CAPTION_LIMIT):
    spec = platform(network)
    if spec is None:
        return int(app_limit)
    return min(int(app_limit), int(spec["caption_limit"]))


def caption_limit_for(networks, app_limit=APP_CAPTION_LIMIT):
    limits = [caption_limit(name, app_limit) for name in (networks or ())]
    return min(limits) if limits else int(app_limit)


def reasons(network, media_kind, public_image_url="", image_url_available=False, connected=True):
    """Reasons this destination cannot take the content, in user words.

    `image_url_available` is True when the app can give Instagram a public
    https image URL, either from the field or from the configured public base.
    """
    spec = platform(network)
    if spec is None:
        return ["Pick Facebook or Instagram."]
    if not spec["build"]:
        return [f"Publishing to {spec['label']} is not built yet."]
    if network == "instagram" and not connected:
        return [
            "Instagram is not connected. Add the Page that has the professional "
            "account from Connections."
        ]
    kind = media_kind or ("image" if public_image_url else "text")
    problems = []
    if not supports(network, kind):
        if network == "instagram" and kind == "text":
            problems.append("Instagram cannot take a text-only post. Add a public photo URL or a video.")
        elif network == "instagram_story":
            problems.append("Instagram Story takes a video.")
        elif network == "youtube":
            problems.append("YouTube takes video only.")
        else:
            problems.append(f"{spec['label']} cannot take {kind}.")
    if network == "instagram" and kind == "image" and not image_url_available:
        problems.append(
            "Instagram feed photos need a public https image URL. A file on this "
            "computer is not visible to Instagram. Paste a public URL, or upload "
            "an mp4 to publish a Reel."
        )
    return problems


def media_reasons(network, media_kind, size_bytes=None, duration_seconds=None):
    """Technical limits checked when the file can be measured.

    Unreadable media is left to the publisher instead of being blocked here.
    """
    spec = platform(network)
    if spec is None or (media_kind or "") != "video":
        return []
    problems = []
    limit = spec.get("video_bytes")
    if limit and size_bytes and int(size_bytes) > int(limit):
        problems.append(f"{spec['label']} video has to be 100 MB or smaller.")
    window = spec.get("video_seconds")
    if window and duration_seconds is not None:
        low, high = window
        seconds = float(duration_seconds)
        if seconds < low:
            problems.append(f"{spec['label']} video has to be at least {low} seconds.")
        elif seconds > high:
            if high >= 3600:
                shown = f"{high / 3600:g} minutes"
            else:
                shown = f"{high} seconds"
            problems.append(f"{spec['label']} video has to be {shown} or less.")
    return problems


def summary():
    """Small, ordered description used by the composer help text."""
    return [
        (spec["label"], spec["note"])
        for name, spec in PLATFORMS.items()
        if spec["build"] and name != "instagram_story"
    ]
