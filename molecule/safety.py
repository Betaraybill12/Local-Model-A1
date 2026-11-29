"""Content and politeness rules shared by the server and the Video Finder.

Everything here is dependency-free and offline so it can be read, tested and changed in one place.

  1. Limits        - caps on query length, result counts and request rate.
  2. Clean results - a blocklist of sites and keywords; sources and results that match are refused.
  3. Honest errors - captcha, age-check, login and bot-block pages are recognised and reported.
                     Nothing in Molecule tries to get past them.
"""
from __future__ import annotations

import re
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

MAX_QUERY_CHARS = 200
MAX_RESULTS_CAP = 30            # no request may ask for more than this
MAX_PAGES_CRAWLED = 12          # individual video pages opened from a listing
REQUESTS_PER_MINUTE = 60        # per client, across the whole API
SAFE_SEARCH = "on"              # DuckDuckGo: "on" (strict) | "moderate" | "off"
BOT_NAME = "VideoFinder"        # the name we announce; also what robots.txt is checked against

# Whole words only, so ordinary words ("Essex", "analysis", "Scunthorpe") are never caught.
BLOCKED_WORDS = re.compile(
    r"\b(porn\w*|xxx|nsfw|nudes?|naked|hentai|onlyfans|erotic\w*|camgirls?|sex ?tapes?|adult videos?)\b", re.I)

# Site names that are always refused (matched against the host name).
BLOCKED_SITE_NAMES = (
    "pornhub", "xvideos", "xnxx", "xhamster", "redtube", "youporn", "spankbang",
    "onlyfans", "chaturbate", "stripchat", "bongacams", "livejasmin", "brazzers", "porn",
)


def _words(text: str) -> str:
    """Treat _ - . as spaces so 'nsfw_videos' and 'free-porn' are caught like 'nsfw videos'."""
    return re.sub(r"[_\-.]+", " ", text or "")


def check_query(query: str) -> str:
    """The cleaned query, or ValueError with a message that can be shown to the user."""
    q = " ".join((query or "").split())
    if not q:
        raise ValueError("Type something to search for.")
    if len(q) > MAX_QUERY_CHARS:
        raise ValueError(f"That search is too long (limit {MAX_QUERY_CHARS} characters).")
    if BLOCKED_WORDS.search(_words(q)):
        raise ValueError("This tool only returns clean results, so that search isn't supported.")
    return q


def is_blocked_name(host: str) -> bool:
    """True if a bare host or provider name contains a blocked site name."""
    host = (host or "").lower()
    return any(name in host for name in BLOCKED_SITE_NAMES)


def is_blocked_host(url: str) -> bool:
    try:
        return is_blocked_name(urlparse(url).hostname or "")
    except ValueError:
        return True


def looks_adult(text: str) -> bool:
    return bool(BLOCKED_WORDS.search(_words(text)))


def check_source(url: str) -> None:
    """Raise ValueError if a source address is on the blocklist."""
    if is_blocked_host(url) or looks_adult(urlparse(url).path):
        raise ValueError("That site isn't supported.")


def filter_results(results: list[dict]) -> tuple[list[dict], int]:
    """Drop results from blocked sites or with blocked words. Returns (kept, number_dropped)."""
    kept = [r for r in results
            if not is_blocked_host(r.get("url", ""))
            and not looks_adult(f"{r.get('title', '')} {r.get('description', '')}")]
    return kept, len(results) - len(kept)


def clamp_count(value, default: int = 12) -> int:
    try:
        return max(1, min(int(value), MAX_RESULTS_CAP))
    except (TypeError, ValueError):
        return default


class RateLimiter:
    """Sliding-window limiter: at most ``limit`` events per ``window`` seconds per key."""

    def __init__(self, limit: int, window: float = 60.0):
        self.limit, self.window = limit, window
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key, now):
        queue = self._hits[key]
        while queue and now - queue[0] >= self.window:
            queue.popleft()
        if not queue:
            self._hits.pop(key, None)
            return None
        return queue

    def blocked(self, key: str = "", now: float | None = None) -> bool:
        """True if ``key`` has already used up its allowance (does not count a hit)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            queue = self._trim(key, now)
            return bool(queue) and len(queue) >= self.limit

    def hit(self, key: str = "", now: float | None = None) -> bool:
        """Record an event. Returns True if the caller is now over the limit (event not counted)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            queue = self._trim(key, now) or self._hits[key]
            if len(queue) >= self.limit:
                return True
            queue.append(now)
            return False

    def reset(self, key: str = "") -> None:
        with self._lock:
            self._hits.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


BLOCK_RULES = [
    ("captcha",
     "This page is behind a captcha (a 'prove you're human' check). This tool doesn't solve those. "
     "Use Open original to watch it yourself.",
     r"g-recaptcha|h-captcha|hcaptcha|cf-turnstile|captcha-container|verify you are (a )?human|"
     r"are you a robot|unusual traffic|just a moment\.\.\.|checking your browser|attention required"),
    ("age_gate",
     "This page has an age check. This tool doesn't get past age checks. Use Open original.",
     r"age[- ]verification|verify your age|confirm (that )?you are (over )?(18|21)|are you (over )?(18|21)|"
     r"i am (over )?(18|21)|you must be (18|21)|adults? only|enter your (date of birth|birth ?date)"),
    ("login",
     "This page needs you to sign in first. This tool doesn't log in to accounts. Use Open original.",
     r"sign in to (continue|watch|view)|log ?in to (continue|watch|view)|please (sign|log) ?in|"
     r"create an account to (watch|view)"),
    ("blocked",
     "This site blocks automated tools. This tool doesn't try to disguise itself. Use Open original.",
     r"access denied|you have been blocked|request blocked|automated (access|requests)"),
]
_COMPILED_RULES = [(code, message, re.compile(pattern, re.I)) for code, message, pattern in BLOCK_RULES]


def detect_block(html: str, status: int | None = None) -> tuple[str, str] | None:
    """(code, friendly message) if the page looks like a captcha / age check / login wall."""
    if status in (401, 403, 429, 451, 503):
        code = "login" if status == 401 else "blocked"
        for c, message, pattern in _COMPILED_RULES:
            if c == "captcha" and pattern.search(html or ""):
                return c, message
        message = next(m for c, m, _ in _COMPILED_RULES if c == code)
        return code, message + f" (HTTP {status})"
    text = re.sub(r"\s+", " ", html or "")[:200_000]
    for code, message, pattern in _COMPILED_RULES:
        if pattern.search(text):
            return code, message
    return None


ROBOTS_MESSAGE = ("This site's robots.txt asks automated tools not to read this page, so it was skipped. "
                  "Use Open original to watch it yourself.")
