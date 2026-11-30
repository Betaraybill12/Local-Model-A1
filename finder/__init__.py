import re
from urllib.parse import parse_qs, urlparse

from . import site_scraper


def embed_url(url: str) -> str | None:
    """Turn a normal video page URL into an embeddable player URL (or None)."""
    u = urlparse(url)
    h = u.netloc.lower().removeprefix("www.")
    reference = site_scraper.watch_reference(url)
    if reference:
        return reference[2]
    if h in ("youtube.com", "m.youtube.com"):
        vid = parse_qs(u.query).get("v", [None])[0]
        if not vid:
            m = re.match(r"/(?:shorts|embed|live)/([\w-]{11})", u.path)
            vid = m.group(1) if m else None
        return f"https://www.youtube-nocookie.com/embed/{vid}" if vid else None
    if h == "youtu.be":
        return f"https://www.youtube-nocookie.com/embed/{u.path.strip('/')}"
    if h == "vimeo.com":
        m = re.match(r"/(\d+)", u.path)
        return f"https://player.vimeo.com/video/{m.group(1)}" if m else None
    if h == "dailymotion.com":
        m = re.match(r"/video/([\w]+)", u.path)
        return f"https://www.dailymotion.com/embed/video/{m.group(1)}" if m else None
    if h == "archive.org":
        m = re.match(r"/details/([^/]+)", u.path)
        return f"https://archive.org/embed/{m.group(1)}" if m else None
    return None


def decorate(r: dict) -> dict:
    """Add the player URL and a thumbnail to a result."""
    r["embed"] = embed_url(r["url"])
    m = re.search(r"youtube-nocookie\.com/embed/([\w-]{11})", r["embed"] or "")
    r["thumb"] = f"https://i.ytimg.com/vi/{m.group(1)}/hqdefault.jpg" if m else r.get("thumb")
    return r



def find_videos(mode, value):
    if mode == "search":
        from . import video_agent
        warnings = []
        rows = video_agent.run(value, 30, None, False, warnings)
        if warnings and not rows:
            raise ValueError("The search providers returned no results and at least one was unavailable.")
    else:
        rows = site_scraper.scrape_site(value)["results"]
        if not rows and not site_scraper.is_sheeshfans(value):
            try:
                rows = site_scraper.scrape_with_ytdlp(value)
            except Exception:
                rows = []
        if not rows and not site_scraper.is_sheeshfans(value):
            try:
                page = site_scraper.scrape_rendered(value)
            except ImportError:
                return []
            rows = page["results"] or site_scraper.crawl_video_pages(page["html"], page["final"])
    return [decorate(row) for row in rows[:200]]
