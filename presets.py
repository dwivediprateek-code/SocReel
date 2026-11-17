"""Versioned platform export presets for Reel Studio."""

from __future__ import annotations

PRESETS = {
    "instagram_reel": {
        "label": "Instagram Reel",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "max_seconds": 90,
        "video_bitrate": "8M",
        "audio_bitrate": "192k",
        "version": 1,
        "note": "9:16 vertical, H.264/AAC, up to 90 seconds.",
    },
    "facebook_reel": {
        "label": "Facebook Reel",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "max_seconds": 90,
        "video_bitrate": "8M",
        "audio_bitrate": "192k",
        "version": 1,
        "note": "9:16 vertical, H.264/AAC, up to 90 seconds.",
    },
    "youtube_short": {
        "label": "YouTube Short",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "max_seconds": 60,
        "video_bitrate": "10M",
        "audio_bitrate": "192k",
        "version": 1,
        "note": "9:16 vertical, H.264/AAC, up to 60 seconds.",
    },
}


def get(key):
    return PRESETS.get(str(key or ""))


def choices():
    return [(key, value["label"], value["note"]) for key, value in PRESETS.items()]
