"""Safety rules for the Video Finder. The rules themselves live in ``molecule.safety`` so the
server and the finder cannot drift apart; this module re-exports them and adds robots.txt checks."""
from molecule import robots
from molecule.safety import (  # noqa: F401
    BLOCK_RULES, BLOCKED_SITE_NAMES, BLOCKED_WORDS, BOT_NAME, MAX_PAGES_CRAWLED, MAX_QUERY_CHARS,
    MAX_RESULTS_CAP, REQUESTS_PER_MINUTE, ROBOTS_MESSAGE, SAFE_SEARCH, RateLimiter, check_query, check_source,
    clamp_count, detect_block, filter_results, is_blocked_host, looks_adult)

#: Per-client request limiter for the companion web app's API.
limiter = RateLimiter(REQUESTS_PER_MINUTE, 60)


def rate_limited(client: str, now: float | None = None) -> bool:
    """True if this client has used up its requests for the last minute."""
    return limiter.hit(client, now)


def robots_allows(url: str) -> bool:
    """False if the site's robots.txt asks automated tools like ours to stay away from this page.

    A site whose robots.txt cannot be fetched at all is treated as having no restrictions.
    """
    try:
        return robots.allows(url)
    except (OSError, ValueError):
        return True
