"""Video Finder: web search, site scraping and Reddit listings that return clean, embeddable video results."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from . import safety, site_scraper

__all__ = ["decorate", "embed_url", "find_site_videos", "find_videos"]

GENERIC_HINT = "No videos found. Try a page with embedded videos, a channel or a playlist."
YOUTUBE_HINT = ("YouTube's homepage is personalised, so it can't be read. Try a channel "
                "(youtube.com/@name/videos), a playlist, or a search page like "
                "youtube.com/results?search_query=css+grid")


def embed_url(url: str) -> str | None:
    """Turn a normal video page URL into an embeddable player URL (or None)."""
    u = urlparse(url)
    h = u.netloc.lower().removeprefix("www.")
    if h in ("youtube.com", "m.youtube.com"):
        vid = parse_qs(u.query).get("v", [None])[0]
        if not vid:
            m = re.match(r"/(?:shorts|embed|live)/([\w-]{11})", u.path)
            vid = m.group(1) if m else None
        return f"https://www.youtube-nocookie.com/embed/{vid}" if vid else None
    if h == "youtu.be":
        vid = u.path.strip("/")
        return f"https://www.youtube-nocookie.com/embed/{vid}" if re.fullmatch(r"[\w-]{11}", vid) else None
    if h == "vimeo.com":
        m = re.match(r"/(\d+)", u.path)
        return f"https://player.vimeo.com/video/{m.group(1)}" if m else None
    if h == "dailymotion.com":
        m = re.match(r"/video/(\w+)", u.path)
        return f"https://www.dailymotion.com/embed/video/{m.group(1)}" if m else None
    if h == "archive.org":
        m = re.match(r"/details/([^/]+)", u.path)
        return f"https://archive.org/embed/{m.group(1)}" if m else None
    return None


def decorate(r: dict) -> dict:
    """Add the player URL and a thumbnail to a result."""
    r["embed"] = embed_url(r["url"])
    m = re.search(r"youtube-nocookie\.com/embed/([\w-]{11})", r["embed"] or "")
    if m:
        r["thumb"] = f"https://i.ytimg.com/vi/{m.group(1)}/hqdefault.jpg"
    else:
        r.setdefault("thumb", None)
    return r


def find_site_videos(url: str) -> dict:
    """Find videos on a page, trying each method in turn and stopping at the first that works.

    1. plain HTML   2. yt-dlp (channels, playlists, known sites)   3. headless browser
    4. follow links to individual video pages.
    robots.txt is honoured; captcha, age-check, login and bot-block pages are reported through
    ``data['blocked']`` and ``data['hint']`` and never bypassed. Raises ValueError for blocked addresses.
    """
    safety.check_source(url)
    data: dict = {"page_title": urlparse(url).netloc, "results": []}
    html, robots_ok = "", True
    try:
        data = site_scraper.scrape_site(url)                       # 1) may raise PageBlocked
        html = data.pop("html", "")
    except site_scraper.RobotsBlocked:
        robots_ok = False
    if not data["results"] and robots_ok:
        try:                                                       # 2)
            data["results"] = site_scraper.scrape_with_ytdlp(url)
        except Exception:
            pass
    if not data["results"] and robots_ok:
        try:                                                       # 3)
            rendered = site_scraper.scrape_rendered(url)
            html, final = rendered.pop("html", ""), rendered.pop("final", url)
            data = {**data, **rendered}
            data["note"] = "This page uses JavaScript, so it was opened in a headless browser."
            if not data["results"] and not safety.detect_block(html):  # 4)
                data["results"] = site_scraper.crawl_video_pages(html, final)
                if data["results"]:
                    data["note"] = "Followed links on this page to find the videos."
        except ImportError:
            data["hint"] = ("This site needs a headless browser. Run:  pip install playwright  "
                            "then:  playwright install chromium  and restart the app.")
            return data
        except site_scraper.PageBlocked:
            raise
        except Exception as error:
            data["error_detail"] = str(error)[:150]
    if not data["results"]:                                        # explain the empty result honestly
        block = safety.detect_block(html)
        if not robots_ok:
            data["hint"] = safety.ROBOTS_MESSAGE
        elif block:
            data["hint"], data["blocked"] = block[1], block[0]
        elif urlparse(url).netloc.lower().removeprefix("www.").endswith("youtube.com"):
            data["hint"] = YOUTUBE_HINT
        else:
            data["hint"] = GENERIC_HINT
    return data


def find_videos(mode: str, value: str) -> list[dict]:
    """Rows for a ``search`` topic or a ``site`` address, capped at 200 and each given a player URL."""
    if mode == "search":
        from . import video_agent
        warnings: list = []
        rows = video_agent.run(value, 30, None, False, warnings)
        if warnings and not rows:
            raise ValueError("The search providers returned no results and at least one was unavailable.")
    else:
        rows = find_site_videos(value)["results"]
    return [decorate(row) for row in rows[:200]]
