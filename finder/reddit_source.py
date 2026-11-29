"""Pull the videos out of a subreddit listing (hot / new / top of all time / ...)."""
import re
from urllib.parse import parse_qs, urlparse

import requests

from .formatting import format_duration

UA = "VideoFinder/1.0 (Molecule Discovery; personal use)"  # Reddit requires a descriptive User-Agent
SORTS = {"hot", "new", "top", "rising", "controversial", "best"}
RANGES = {"hour", "day", "week", "month", "year", "all"}
REDDIT_HOSTS = {"reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com"}


def parse_listing(text: str) -> tuple[str, str, str] | None:
    """'r/funny', 'reddit.com/r/funny/top/?t=all' ... -> (subreddit, sort, time range)."""
    text = text.strip()
    if re.match(r"/?r/\w+", text):  # shorthand: r/funny or r/funny/top/?t=all
        text = "https://www.reddit.com/" + text.lstrip("/")
    if "://" not in text:
        text = "https://" + text
    u = urlparse(text)
    if u.netloc.lower().removeprefix("www.") not in REDDIT_HOSTS:
        return None
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2 or parts[0] != "r" or len(parts) > 3 or "comments" in parts:
        return None  # not a listing (e.g. a single post - the normal downloader handles those)
    sort = parts[2].lower() if len(parts) == 3 and parts[2].lower() in SORTS else "hot"
    t = parse_qs(u.query).get("t", ["all" if sort in ("top", "controversial") else "day"])[0].lower()
    return parts[1], sort, t if t in RANGES else "all"


def _video_from_post(d: dict) -> dict | None:
    if d.get("crosspost_parent_list"):  # reposted video: use the original post's media
        d = {**d, **{k: v for k, v in d["crosspost_parent_list"][0].items()
                     if k in ("media", "preview", "is_video") and v}}
    permalink = "https://www.reddit.com" + d.get("permalink", "")
    media = (d.get("media") or d.get("secure_media") or {})
    rv = media.get("reddit_video") or (d.get("preview") or {}).get("reddit_video_preview")
    play, dur, url = None, "", permalink
    if rv and rv.get("fallback_url"):
        play = rv["fallback_url"]  # mp4 for in-page preview (silent); download gets sound
        dur = format_duration(rv.get("duration"))
    else:
        ext = d.get("url_overridden_by_dest") or d.get("url") or ""
        host = urlparse(ext).netloc.lower().removeprefix("www.")
        path = urlparse(ext).path.lower()
        if host in ("youtube.com", "youtu.be", "m.youtube.com", "vimeo.com", "dailymotion.com"):
            url = ext
        elif path.endswith((".mp4", ".webm")):
            play, url = ext, ext
        elif path.endswith(".gifv"):  # imgur's "gifv" is really an mp4
            play = url = ext[: -len(".gifv")] + ".mp4"
        else:
            return None
    thumb = d.get("thumbnail") or ""
    return {
        "title": d.get("title", ""), "url": url, "play": play,
        "thumb": thumb if thumb.startswith("http") else None,
        "source": f"r/{d.get('subreddit', '')} · ▲ {d.get('score', 0):,}",
        "duration": dur, "description": "", "published": "",
    }


def fetch_listing(sub: str, sort: str, t: str, want: int = 40, max_pages: int = 4) -> dict:
    """Return {'results': [...], 'skipped_nsfw': n}. Raises RuntimeError with a readable message."""
    results, skipped, after = [], 0, None
    for _ in range(max_pages):
        params = {"limit": 100, "raw_json": 1, "t": t}
        if after:
            params["after"] = after
        try:
            r = requests.get(f"https://www.reddit.com/r/{sub}/{sort}.json", params=params,
                             headers={"User-Agent": UA}, timeout=15)
        except requests.RequestException as e:
            raise RuntimeError(f"Couldn't reach Reddit: {str(e)[:100]}") from e
        wait = str(getattr(r, "headers", {}).get("Retry-After", "")).strip()
        if r.status_code == 429 and wait.isdigit():
            raise RuntimeError(f"Reddit is rate-limiting requests. Try again in about {min(int(wait), 3600)} seconds.")
        if r.status_code in (403, 429):
            raise RuntimeError("Reddit refused the request (it often blocks automated tools and "
                               "rate-limits quickly). Wait a minute and try again.")
        if r.status_code == 404:
            raise RuntimeError(f"Couldn't find r/{sub}. Check the spelling - it may be private or banned.")
        r.raise_for_status()
        data = r.json().get("data", {})
        for child in data.get("children", []):
            d = child.get("data", {})
            if d.get("over_18"):
                skipped += 1  # adult posts are left out
                continue
            v = _video_from_post(d)
            if v:
                results.append(v)
        after = data.get("after")
        if len(results) >= want or not after:
            break
    return {"results": results[:want], "skipped_nsfw": skipped}
