"""Pull the videos out of a subreddit listing (hot / new / top of all time / ...).

Reddit's robots.txt disallows anonymous automated reads of its listings, so by default this
module refuses to fetch them and says why. Set ``REDDIT_CLIENT_ID`` and ``REDDIT_CLIENT_SECRET``
(a free "script" app from https://www.reddit.com/prefs/apps) to use Reddit's official API instead.
"""
from __future__ import annotations

import os
import re
import threading
import time
from urllib.parse import parse_qs, urlparse

import requests

from . import safety

UA = "VideoFinder/2.0 (Molecule Discovery; personal use)"  # Reddit requires a descriptive User-Agent
SORTS = {"hot", "new", "top", "rising", "controversial", "best"}
RANGES = {"hour", "day", "week", "month", "year", "all"}
REDDIT_HOSTS = {"reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com"}
SUBREDDIT = re.compile(r"[A-Za-z0-9_]{1,32}")
VIDEO_HOSTS = ("youtube.com", "youtu.be", "m.youtube.com", "vimeo.com", "dailymotion.com")

_token: dict = {"value": None, "expires": 0.0}
_token_lock = threading.Lock()


def credentials() -> tuple[str, str] | None:
    client, secret = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    return (client, secret) if client and secret else None


def access_token(auth: tuple[str, str]) -> str:
    """An app-only OAuth token, cached until shortly before it expires."""
    with _token_lock:
        if _token["value"] and time.monotonic() < _token["expires"]:
            return _token["value"]
        try:
            response = requests.post("https://www.reddit.com/api/v1/access_token", auth=auth, timeout=15,
                                     data={"grant_type": "client_credentials"}, headers={"User-Agent": UA})
            response.raise_for_status()
            body = response.json()
            _token.update(value=body["access_token"], expires=time.monotonic() + max(60, int(body.get("expires_in", 3600)) - 60))
        except (requests.RequestException, KeyError, ValueError):
            raise RuntimeError("Reddit rejected the API credentials. Check REDDIT_CLIENT_ID and "
                               "REDDIT_CLIENT_SECRET.") from None
        return _token["value"]


def parse_listing(text: str) -> tuple[str, str, str] | None:
    """'r/funny', 'reddit.com/r/funny/top/?t=all' ... -> (subreddit, sort, time range)."""
    text = (text or "").strip()
    if re.match(r"/?r/\w+", text):  # shorthand: r/funny or r/funny/top/?t=all
        text = "https://www.reddit.com/" + text.lstrip("/")
    if "://" not in text:
        text = "https://" + text
    try:
        u = urlparse(text)
    except ValueError:
        return None
    if u.netloc.lower().removeprefix("www.") not in REDDIT_HOSTS:
        return None
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2 or parts[0] != "r" or len(parts) > 3 or "comments" in parts:
        return None  # not a listing (e.g. a single post)
    sort = parts[2].lower() if len(parts) == 3 and parts[2].lower() in SORTS else "hot"
    t = parse_qs(u.query).get("t", ["all" if sort in ("top", "controversial") else "day"])[0].lower()
    return parts[1], sort, t if t in RANGES else "all"


def _duration(seconds) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else ""


def _video_from_post(d: dict) -> dict | None:
    if d.get("crosspost_parent_list"):  # reposted video: use the original post's media
        d = {**d, **{k: v for k, v in d["crosspost_parent_list"][0].items() if k in ("media", "preview", "is_video") and v}}
    permalink = "https://www.reddit.com" + d.get("permalink", "")
    media = d.get("media") or d.get("secure_media") or {}
    rv = media.get("reddit_video") or (d.get("preview") or {}).get("reddit_video_preview")
    play, dur, url = None, "", permalink
    if rv and rv.get("fallback_url"):
        play = rv["fallback_url"]  # mp4 for in-page preview (silent)
        dur = _duration(rv.get("duration"))
    else:
        ext = d.get("url_overridden_by_dest") or d.get("url") or ""
        host = urlparse(ext).netloc.lower().removeprefix("www.")
        path = urlparse(ext).path.lower()
        if host in VIDEO_HOSTS:
            url = ext
        elif path.endswith((".mp4", ".webm")):
            play, url = ext, ext
        elif path.endswith(".gifv"):  # imgur's "gifv" is really an mp4
            play = url = ext[: -len(".gifv")] + ".mp4"
        else:
            return None
    thumb = d.get("thumbnail") or ""
    return {"title": d.get("title", ""), "url": url, "play": play,
            "thumb": thumb if thumb.startswith("http") else None,
            "source": f"r/{d.get('subreddit', '')} · ▲ {d.get('score', 0):,}",
            "duration": dur, "description": "", "published": ""}


def fetch_listing(sub: str, sort: str, t: str, want: int = 40, max_pages: int = 4) -> dict:
    """{'results': [...], 'skipped_nsfw': n}. Raises RuntimeError with a readable message."""
    if not SUBREDDIT.fullmatch(sub) or sort not in SORTS or t not in RANGES:
        raise RuntimeError("That doesn't look like a valid subreddit listing.")
    auth = credentials()
    if auth:
        base, headers = f"https://oauth.reddit.com/r/{sub}/{sort}", {
            "User-Agent": UA, "Authorization": f"bearer {access_token(auth)}"}
    else:
        base, headers = f"https://www.reddit.com/r/{sub}/{sort}.json", {"User-Agent": UA}
        if not safety.robots_allows(base):
            raise RuntimeError(
                "Reddit's robots.txt asks automated tools not to read listings, so this was skipped. "
                "Set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET (a free script app at "
                "reddit.com/prefs/apps) to use Reddit's official API instead.")
    results, skipped, after = [], 0, None
    for _ in range(max_pages):
        params = {"limit": 100, "raw_json": 1, "t": t}
        if after:
            params["after"] = after
        try:
            r = requests.get(base, params=params, headers=headers, timeout=15)
        except requests.RequestException as error:
            raise RuntimeError(f"Couldn't reach Reddit: {str(error)[:100]}") from None
        if r.status_code in (403, 429):
            raise RuntimeError("Reddit refused the request (it rate-limits quickly). Wait a minute and try again.")
        if r.status_code == 404:
            raise RuntimeError(f"Couldn't find r/{sub}. Check the spelling - it may be private or banned.")
        try:
            r.raise_for_status()
            data = r.json().get("data", {})
        except (requests.RequestException, ValueError):
            raise RuntimeError("Reddit returned an unexpected answer. Try again later.") from None
        for child in data.get("children", []):
            d = child.get("data", {})
            if d.get("over_18"):
                skipped += 1  # adult posts are left out
                continue
            video = _video_from_post(d)
            if video:
                results.append(video)
        after = data.get("after")
        if len(results) >= want or not after:
            break
    return {"results": results[:want], "skipped_nsfw": skipped}
