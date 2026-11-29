"""Recognise videos on the services Molecule can embed, and build their official player URLs."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

PROVIDERS = {
    "netflix": ("Netflix", "https://www.netflix.com/"),
    "prime-video": ("Prime Video", "https://www.primevideo.com/"),
    "disney-plus": ("Disney+", "https://www.disneyplus.com/"),
    "hulu": ("Hulu", "https://www.hulu.com/"),
    "apple-tv": ("Apple TV", "https://tv.apple.com/"),
    "tubi": ("Tubi", "https://tubitv.com/"),
    "youtube": ("YouTube", "https://www.youtube.com/"),
    "vimeo": ("Vimeo", "https://vimeo.com/"),
    "dailymotion": ("Dailymotion", "https://www.dailymotion.com/"),
    "twitch": ("Twitch", "https://www.twitch.tv/"),
    "internet-archive": ("Internet Archive", "https://archive.org/"),
}
# Thumbnail hosts stored for pasted links (taken from the services' own oEmbed answers).
POSTER_HOSTS = (".vimeocdn.com", ".ytimg.com", ".dmcdn.net")


def _split(value):
    try:
        return urlsplit(value)
    except (ValueError, TypeError, AttributeError):
        return None


def _host(parts) -> str:
    return (parts.hostname or "").lower().removeprefix("www.")


def dailymotion_video_id(value):
    """The video ID from a Dailymotion page or dai.ly short link."""
    parts = _split(value)
    if parts is None or parts.scheme not in ("http", "https"):
        return None
    host = _host(parts)
    if host == "dai.ly":
        video = parts.path.lstrip("/").split("/")[0]
    elif host == "dailymotion.com":
        found = re.match(r"/(?:embed/)?video/([A-Za-z0-9]+)", parts.path)
        video = found and found[1]
    else:
        return None
    return video if video and re.fullmatch(r"[A-Za-z0-9]{5,12}", video) else None


def archive_item_id(value):
    """The item identifier from an Internet Archive details or embed link."""
    parts = _split(value)
    if parts is None:
        return None
    found = re.match(r"/(?:details|embed)/([A-Za-z0-9][\w.-]{0,99})", parts.path)
    return found[1] if parts.scheme in ("http", "https") and _host(parts) == "archive.org" and found else None


def youtube_video_id(value):
    """The 11-character video ID from a YouTube watch, share, shorts or embed link."""
    parts = _split(value)
    if parts is None or parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    video = None
    if host == "youtu.be":
        video = parts.path.lstrip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com"):
        if parts.path == "/watch":
            video = (parse_qs(parts.query).get("v") or [""])[0]
        else:
            found = re.match(r"/(?:shorts|embed|live|v)/([^/?]+)", parts.path)
            video = found and found[1]
    return video if video and re.fullmatch(r"[\w-]{11}", video) else None


def vimeo_video(value):
    """(id, unlisted_hash_or_None) from a Vimeo page or player link."""
    parts = _split(value)
    if parts is None or parts.scheme not in ("http", "https") or _host(parts) not in ("vimeo.com", "player.vimeo.com"):
        return None
    segments = [part for part in parts.path.split("/") if part]
    for position, segment in enumerate(segments):
        if re.fullmatch(r"\d{3,12}", segment):
            following = segments[position + 1] if position + 1 < len(segments) else ""
            key = following if re.fullmatch(r"[0-9a-f]{8,12}", following) else (parse_qs(parts.query).get("h") or [""])[0]
            return segment, key if re.fullmatch(r"[0-9a-f]{8,12}", key) else None
    return None


def canonical_video(value):
    """Map a player or watch URL from a supported service to (service name, canonical page URL)."""
    video = youtube_video_id(value)
    if video:
        return "YouTube", f"https://www.youtube.com/watch?v={video}"
    vimeo = vimeo_video(value)
    if vimeo:
        return "Vimeo", f"https://vimeo.com/{vimeo[0]}" + (f"/{vimeo[1]}" if vimeo[1] else "")
    daily = dailymotion_video_id(value)
    if daily:
        return "Dailymotion", f"https://www.dailymotion.com/video/{daily}"
    item = archive_item_id(value)
    if item:
        return "Internet Archive", f"https://archive.org/details/{item}"
    return None


def official_embed(value):
    """The service's own embed-player URL for a supported video link, or None."""
    video = youtube_video_id(value)
    if video:
        return f"https://www.youtube-nocookie.com/embed/{video}?rel=0"
    vimeo = vimeo_video(value)
    if vimeo:
        return f"https://player.vimeo.com/video/{vimeo[0]}" + (f"?h={vimeo[1]}" if vimeo[1] else "")
    daily = dailymotion_video_id(value)
    if daily:
        return f"https://www.dailymotion.com/embed/video/{daily}"
    item = archive_item_id(value)
    if item:
        return f"https://archive.org/embed/{item}"
    return None
