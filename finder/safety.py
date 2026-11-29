"""Safety rules for the video agent, kept in one place so they are easy to read and change.

What this module does
  1. Limits         - caps on query length, result counts and request rate.
  2. Clean results  - strict safe-search, plus a blocklist of sites and keywords.
  3. Good manners   - obeys robots.txt before reading a page.
  4. Honest errors  - recognises captcha / age-check / login / bot-block pages and says so,
                      instead of pretending nothing was there. It never tries to get past them.
"""
import ipaddress
import re
import socket
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests

# ----------------------------------------------------------------------------- limits
MAX_QUERY_CHARS = 200
MAX_RESULTS_CAP = 30            # no request may ask for more than this
MAX_PAGES_CRAWLED = 12          # individual video pages opened from a listing
REQUESTS_PER_MINUTE = 60        # per client, across the whole API
SAFE_SEARCH = "on"              # DuckDuckGo: "on" (strict) | "moderate" | "off"
BOT_NAME = "VideoFinder"        # the name we announce; also what robots.txt is checked against

# ------------------------------------------------------------------ clean-results rules
# Words that make a search or a result get rejected. Whole words only, so ordinary
# words ("Essex", "analysis") are never caught by accident.
BLOCKED_WORDS = re.compile(
    r"\b(porn\w*|xxx|nsfw|nudes?|naked|hentai|onlyfans|erotic\w*|camgirls?|sex ?tapes?|"
    r"adult videos?)\b", re.I)

# Site names that are always refused (matched against the host name).
BLOCKED_SITE_NAMES = (
    "pornhub", "xvideos", "xnxx", "xhamster", "redtube", "youporn", "spankbang",
    "onlyfans", "chaturbate", "stripchat", "bongacams", "livejasmin", "brazzers", "porn",
)


def _words(text: str) -> str:
    """Treat _ - . as spaces so 'nsfw_videos' and 'free-porn' are caught like 'nsfw videos'."""
    return re.sub(r"[_\-.]+", " ", text or "")


def check_query(query: str) -> str:
    """Return the cleaned query, or raise ValueError with a message that can be shown to the user."""
    q = " ".join(query.split())
    if not q:
        raise ValueError("Type something to search for.")
    if len(q) > MAX_QUERY_CHARS:
        raise ValueError(f"That search is too long (limit {MAX_QUERY_CHARS} characters).")
    if BLOCKED_WORDS.search(_words(q)):
        raise ValueError("This tool only returns clean results, so that search isn't supported.")
    return q


def is_blocked_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(name in host for name in BLOCKED_SITE_NAMES)


def looks_adult(text: str) -> bool:
    return bool(BLOCKED_WORDS.search(_words(text)))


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


# ---------------------------------------------------------------------- request limiter
_hits: dict[str, deque] = defaultdict(deque)
_hits_lock = threading.Lock()


def rate_limited(client: str, now: float | None = None) -> bool:
    """True if this client has used up its requests for the last minute."""
    now = time.monotonic() if now is None else now
    with _hits_lock:
        q = _hits[client]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= REQUESTS_PER_MINUTE:
            return True
        q.append(now)
        return False


# ---------------------------------------------------------------- public-address check
def is_public_url(url: str) -> bool:
    """http(s) only, and the host must resolve to public IPs (blocks localhost/LAN/metadata)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])  # drop an IPv6 scope id like fe80::1%eth0
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return False
    return True


# ------------------------------------------------------------------------ robots.txt
ROBOTS_TTL = 3600          # seconds a site's rules are remembered
ROBOTS_MAX_REDIRECTS = 5   # RFC 9309 asks crawlers to follow at least five
_robots: dict[str, tuple[float, RobotFileParser]] = {}
_robots_lock = threading.Lock()


def _fetch_robots(base: str) -> RobotFileParser:
    """Download and parse base/robots.txt. Redirects are followed by hand so every hop is checked."""
    rp = RobotFileParser()
    url = base + "/robots.txt"
    try:
        for _ in range(ROBOTS_MAX_REDIRECTS + 1):
            if not is_public_url(url):
                rp.disallow_all = True      # never talk to private addresses on a stranger's behalf
                return rp
            r = requests.get(url, timeout=5, headers={"User-Agent": f"{BOT_NAME}/1.0"},
                             allow_redirects=False)
            if r.is_redirect:
                url = urljoin(url, r.headers.get("Location", ""))
                continue
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
            elif r.status_code in (401, 403) or r.status_code >= 500:
                rp.disallow_all = True      # the site hides its rules, or is failing: stay away
            else:
                rp.allow_all = True         # 404 etc. = no robots.txt = no restrictions
            return rp
        rp.allow_all = True                 # a redirect loop is treated like "no robots.txt"
    except requests.RequestException:
        rp.allow_all = True
    return rp


def robots_allows(url: str) -> bool:
    """False if the site's robots.txt asks automated tools like ours to stay away from this page."""
    p = urlparse(url)
    if not p.scheme or not p.netloc:
        return False
    base = f"{p.scheme}://{p.netloc}"
    now = time.monotonic()
    with _robots_lock:
        cached = _robots.get(base)
    if cached is None or cached[0] <= now:
        cached = (now + ROBOTS_TTL, _fetch_robots(base))
        with _robots_lock:
            _robots[base] = cached
    return cached[1].can_fetch(BOT_NAME, url)


ROBOTS_MESSAGE = ("This site's robots.txt asks automated tools not to read this page, so the scraper "
                  "skipped it. Use Open original to watch it yourself.")


class PageBlocked(ValueError):
    """The page is a captcha / age check / login wall / bot block. We report it, never bypass it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ------------------------------------------------------------- blocked-page detection
# (code, message, patterns). Checked in this order. We only REPORT these pages.
_BLOCK_RULES = [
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


def detect_block(html: str, status: int | None = None) -> tuple[str, str] | None:
    """Return (code, friendly message) if the page looks like a captcha / age check / login wall."""
    if status in (401, 403, 429, 451, 503):
        code = "login" if status == 401 else "blocked"
        # a status of 403/503 with a captcha page body is more specific than the status alone
        for c, msg, pat in _BLOCK_RULES:
            if c == "captcha" and re.search(pat, html or "", re.I):
                return c, msg
        msg = next(m for c, m, _ in _BLOCK_RULES if c == code)
        return code, msg + f" (HTTP {status})"
    text = re.sub(r"\s+", " ", html or "")[:200_000]
    for code, msg, pat in _BLOCK_RULES:
        if re.search(pat, text, re.I):
            return code, msg
    return None
