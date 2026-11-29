"""robots.txt handling shared by the server and the Video Finder (one parser, one cache)."""
from __future__ import annotations

import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request

from . import CRAWLER_AGENT
from ._vendor.protego import Protego
from .netsafe import open_url, read_limited, public_https_url, require_public_host, site_key

ROBOTS_TOKEN = CRAWLER_AGENT.split("/")[0]   # what robots.txt rules are matched against
_cache: dict[str, tuple[float, Protego]] = {}
_lock = threading.Lock()
TTL = 3600
MAX_DELAY = 10.0


class _SameSiteRedirect(HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_https_url(newurl) or site_key(newurl) != site_key(req.full_url):
            return None
        require_public_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def policy(url: str) -> Protego:
    """The origin's current crawl rules and sitemap declarations (cached for an hour)."""
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    now = time.monotonic()
    with _lock:
        cached = _cache.get(origin)
    if cached and now < cached[0]:
        return cached[1]
    require_public_host(url)
    request = Request(origin + "/robots.txt", headers={"User-Agent": CRAWLER_AGENT, "Accept": "text/plain"})
    try:
        with open_url(request, _SameSiteRedirect()) as response:
            document = read_limited(response, 512 * 1024)[:512 * 1024].decode("utf-8-sig", errors="replace")
    except HTTPError as error:
        if error.code in (404, 410):
            document = ""                       # no robots.txt: no restrictions
        elif error.code in (401, 403):
            document = "User-agent: *\nDisallow: /\n"   # the site hides its rules: stay away
        else:
            raise
    parsed = Protego.parse(document)
    with _lock:
        _cache[origin] = (now + TTL, parsed)
    return parsed


def allows(url: str) -> bool:
    return policy(url).can_fetch(url, ROBOTS_TOKEN)


def sitemaps(url: str) -> list[str]:
    return [address for address in policy(url).sitemaps
            if public_https_url(address) and site_key(address) == site_key(url)][:3]


def delay(url: str, minimum: float = 0.5) -> float:
    """Seconds to wait between requests to this site: the larger of ours and its Crawl-delay."""
    try:
        wanted = policy(url).crawl_delay(ROBOTS_TOKEN)
    except Exception:
        wanted = None
    return min(MAX_DELAY, max(minimum, float(wanted))) if wanted else minimum


def clear_cache() -> None:
    with _lock:
        _cache.clear()
