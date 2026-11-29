"""Find every video on a given web page.

Honest by design: the requests announce themselves as VideoFinder, obey robots.txt, refuse
private network addresses, and report captcha / age-check / login / bot-block pages instead of
trying to get past them.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from molecule.listing import FILTER_LABEL, is_listing  # noqa: F401  (re-exported for callers)

from molecule.crawl import ScanBudget

from . import safety

UA = f"Mozilla/5.0 (compatible; {safety.BOT_NAME}/2.0)"  # honest: says who we are
MAX_BYTES = 3_000_000
MAX_REDIRECTS = 5
VIDEO_FILE = re.compile(r"\.(mp4|webm|ogv|ogg|m4v|mov)(\?|#|$)", re.I)


class PageBlocked(Exception):
    """The page is a captcha / age check / login wall / bot block. We report it, never bypass it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class RobotsBlocked(ValueError):
    """robots.txt asks automated tools not to read this page."""


def is_public_url(url: str) -> bool:
    """http(s) only, and the host must resolve to public IPs (blocks localhost/LAN)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except OSError:
        return False
    return all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


def fetch_html(url: str, check_robots: bool = True) -> tuple[str, str]:
    """Download a page politely. Returns (html, final_url). Redirects are followed manually so
    each hop is checked for public address, blocklist and robots.txt."""
    for _ in range(MAX_REDIRECTS):
        if not is_public_url(url) or safety.is_blocked_host(url):
            raise ValueError("That URL isn't allowed (must be a public http/https site).")
        if check_robots and not safety.robots_allows(url):
            raise RobotsBlocked(safety.ROBOTS_MESSAGE)
        r = requests.get(url, headers={"User-Agent": UA}, timeout=10, allow_redirects=False, stream=True)
        try:
            if r.is_redirect:
                url = urljoin(url, r.headers.get("Location", ""))
                continue
            body = r.raw.read(MAX_BYTES, decode_content=True).decode(r.encoding or "utf-8", errors="replace")
            if r.status_code in (401, 403, 429, 451, 503):
                block = safety.detect_block(body, r.status_code)
                if block:
                    raise PageBlocked(*block)
            r.raise_for_status()
            if "html" not in r.headers.get("Content-Type", "html"):
                raise ValueError("That URL isn't a web page.")
            return body, url
        finally:
            r.close()
    raise ValueError("Too many redirects.")


def normalize(url: str) -> str | None:
    """Return a canonical watch-page URL for known video hosts, else None."""
    u = urlparse(url)
    h = u.netloc.lower().removeprefix("www.")
    if h in ("youtube.com", "youtube-nocookie.com", "m.youtube.com"):
        vid = parse_qs(u.query).get("v", [None])[0]
        m = re.match(r"/(?:embed|shorts|live|v)/([\w-]{11})", u.path)
        vid = vid or (m.group(1) if m else None)
        return f"https://www.youtube.com/watch?v={vid}" if vid else None
    if h == "youtu.be" and len(u.path.strip("/")) == 11:
        return f"https://www.youtube.com/watch?v={u.path.strip('/')}"
    if h in ("vimeo.com", "player.vimeo.com"):
        m = re.search(r"/(?:video/)?(\d{6,})", u.path)
        return f"https://vimeo.com/{m.group(1)}" if m else None
    if h == "dailymotion.com":
        m = re.search(r"/video/(\w+)", u.path)
        return f"https://www.dailymotion.com/video/{m.group(1)}" if m else None
    return None


def _fallback_title(url: str) -> str:
    name = urlparse(url).path.rsplit("/", 1)[-1]
    if not name or re.fullmatch(r"[\d\w-]{6,}", name) and "." not in name:
        return f"Video from {urlparse(url).netloc.removeprefix('www.')}"
    return name


def extract_videos(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(base_url).netloc.removeprefix("www.")
    found: dict[str, dict] = {}

    def add(raw: str | None, title: str = "", source: str | None = None, force: bool = False):
        if not raw or raw.startswith(("data:", "blob:", "javascript:")):
            return
        full = urljoin(base_url, raw.strip())
        url = normalize(full) or (full if force or VIDEO_FILE.search(urlparse(full).path) else None)
        if not url or url in found:
            return
        title = re.sub(r"\s+", " ", title or "").strip()
        found[url] = {
            "title": title or _fallback_title(url),
            "url": url,
            "source": source or urlparse(url).netloc.removeprefix("www."),
            "duration": "", "description": "", "published": "",
        }

    for t in soup.find_all("iframe"):
        add(t.get("src") or t.get("data-src"), t.get("title", ""))
    for t in soup.find_all("video"):
        label = t.get("title") or t.get("aria-label") or t.get("data-title") or ""
        add(t.get("src"), label, host)
        for s in t.find_all("source"):
            add(s.get("src"), label, host)
    for t in soup.find_all("a", href=True):
        add(t["href"], t.get_text() or t.get("title", "") or (t.img.get("alt", "") if t.img else ""))
    page_title = (soup.title.string or "").strip() if soup.title else ""
    for t in soup.find_all("meta"):
        key = (t.get("property") or t.get("name") or "").lower()
        if key in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player", "twitter:player:stream"):
            add(t.get("content"), page_title, host, force=True)
    for t in soup.find_all("script", type="application/ld+json"):  # schema.org VideoObject
        try:
            data = json.loads(t.string or "")
        except ValueError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                kind = node.get("@type")
                if kind == "VideoObject" or (isinstance(kind, list) and "VideoObject" in kind):
                    name = node.get("name") or page_title
                    add(node.get("contentUrl"), name, host, force=True)
                    add(node.get("embedUrl"), name, host)
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    for t in soup.find_all("embed"):
        add(t.get("src"))
    return list(found.values())


def has_video_metadata(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one('video[src], video source[src], meta[property="og:video"][content], '
                       'meta[property="og:type"][content^="video."]'):
        return True
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            stack = [json.loads(script.get_text())]
        except (ValueError, RecursionError):
            continue
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                if kind == "VideoObject" or isinstance(kind, list) and "VideoObject" in kind:
                    return True
                stack.extend(item.values())
    return False


def infer_video_cards(soup, base_url: str, fetch=fetch_html, skip: int = 0, state: dict | None = None) -> list[dict]:
    """Prioritize repeated card layouts and verify each candidate destination.

    ``skip`` resumes a previous pass after that many candidates. ``state`` (if given) receives
    ``examined`` (candidates handled so far, including skipped ones) and ``complete`` (False when the
    per-pass cap or the caller's page budget stopped the work early).
    """
    origin = urlparse(base_url)
    groups: dict = {}
    for anchor in soup.select("a[href]"):
        image = anchor.find("img")
        if image is None or anchor.find_parent(["header", "nav", "footer"]):
            continue
        url = urljoin(base_url, anchor["href"]).partition("#")[0]
        dest = urlparse(url)
        if (dest.scheme, dest.netloc) != (origin.scheme, origin.netloc) or url == base_url:
            continue
        path = dest.path.rstrip("/")
        shape = (path if dest.query else path.rpartition("/")[0], tuple(sorted(parse_qs(dest.query))),
                 anchor.parent.name, tuple(anchor.parent.get("class", [])))
        title = anchor.get("title") or image.get("alt") or anchor.get_text(" ", strip=True)
        thumb = image.get("data-src") or image.get("src")
        thumb = urljoin(base_url, thumb) if thumb else ""
        groups.setdefault(shape, {})[url] = {
            "title": title or path.rsplit("/", 1)[-1] or dest.netloc, "url": url,
            "thumb": thumb if urlparse(thumb).scheme in ("http", "https") else None,
            "source": dest.netloc, "description": "", "published": "", "duration": "",
        }
    candidates, seen = [], set()
    for group in sorted(groups.values(), key=len, reverse=True):
        for url, card in group.items():
            if url not in seen and not is_listing(card["title"], url):
                seen.add(url)
                candidates.append((url, card))

    state = state if state is not None else {}
    state.update(examined=min(skip, len(candidates)), complete=True)
    found: dict = {}
    checked = 0
    for url, card in candidates[skip:]:
        if checked >= MAX_CARD_CHECKS:
            state["complete"] = False
            break
        try:
            checked += 1
            html, final = fetch(url)
            if urlparse(final).netloc == origin.netloc and not is_listing(card["title"], final):
                detail = BeautifulSoup(html, "html.parser")
                # A listing can embed previews or contain several VideoObjects.
                # Require page-level video evidence or a single structured video.
                if detail.select_one('meta[property="og:type"][content^="video."]') or (
                        not detail.select_one('[itemtype$="ItemList"]')
                        and not re.search(r'"@type"\s*:\s*"ItemList"', html)
                        and len(detail.select("video")) <= 1
                        and len(re.findall(r'"@type"\s*:\s*"VideoObject"', html)) <= 1
                        and has_video_metadata(html)):
                    card["verified_page"] = True
                    found[url] = card
        except ScanBudget:
            state["complete"] = False
            break
        except (ValueError, OSError):
            pass
        state["examined"] += 1
    return list(found.values())


MAX_CARD_CHECKS = 24


def scrape_site(url: str, fetch=fetch_html, skip: int = 0) -> dict:
    """Read one page. ``results`` are its videos; when they were inferred from cards, ``inferred`` is
    True and ``examined`` / ``complete`` say how far a (possibly budget-limited) pass got."""
    html, final = fetch(url)
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title else ""
    next_url = None
    for tag in soup.select('[rel~="next"][href], a.next-page[href], .pagination a.next[href], a[aria-label="Next page" i][href]'):
        target = urljoin(final, tag["href"]).partition("#")[0]
        if urlparse(target)[:2] == urlparse(final)[:2] and target != final:
            next_url = target
            break
    results = extract_videos(html, final)
    state: dict = {"examined": 0, "complete": True}
    inferred = not results
    if inferred:
        results = infer_video_cards(soup, final, fetch, skip, state)
    return {"page_title": title or urlparse(final).netloc, "next": next_url, "final": final, "results": results,
            "inferred": inferred, **state}


def scrape_with_ytdlp(url: str, limit: int = 30) -> list[dict]:
    """Fallback for channels/playlists/other pages yt-dlp understands."""
    import yt_dlp

    # A channel's main page only lists its tabs (Videos/Live/Shorts); open the Videos tab.
    if re.fullmatch(r"https?://(www\.)?youtube\.com/(@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)/?",
                    url):
        url = url.rstrip("/") + "/videos"

    with yt_dlp.YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": limit,
                           "skip_download": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    # A real playlist/channel has entries; a single video has a duration.
    # Anything else (e.g. youtube.com's personalised homepage) is not a video.
    entries = info.get("entries") or ([info] if info.get("duration") else [])
    out = []
    for e in entries:
        if not e or not e.get("url") and not e.get("webpage_url"):
            continue
        if e.get("ie_key") == "YoutubeTab":  # a tab/playlist, not a video
            continue
        link = e.get("webpage_url") or e.get("url")
        if not link.startswith("http") and e.get("ie_key", "").lower() == "youtube":
            link = f"https://www.youtube.com/watch?v={e.get('id')}"
        if not link.startswith("http"):
            continue
        dur = e.get("duration")
        out.append({"title": e.get("title") or link, "url": link,
                    "source": urlparse(link).netloc.removeprefix("www."),
                    "duration": f"{int(dur)//60}:{int(dur)%60:02d}" if dur else "",
                    "description": "", "published": ""})
    return out


STREAM = re.compile(r"\.(m3u8|mpd|mp4|webm|m4v|mov)(\?|$)", re.I)


def scrape_rendered(url: str, allow_private: bool = False, timeout: int = 20) -> dict:
    """Open the page in a headless browser so JavaScript runs, then extract videos.

    Also records video/stream requests the page makes (mp4, webm, m3u8, mpd).
    Needs:  pip install playwright && playwright install chromium
    """
    from playwright.sync_api import sync_playwright

    streams: dict[str, str] = {}
    host_ok: dict = {}

    def allowed(u: str) -> bool:
        p = urlparse(u)
        if p.scheme not in ("http", "https"):
            return True  # data:, blob:, about: never leave the browser
        if p.hostname not in host_ok:
            host_ok[p.hostname] = is_public_url(u)
        return host_ok[p.hostname]

    def handle(route):
        req = route.request
        if not allow_private and not allowed(req.url):
            return route.abort()
        path = urlparse(req.url).path
        if req.resource_type == "media" or STREAM.search(path):
            if not re.search(r"\.(ts|m4s)$", path):
                streams.setdefault(req.url, req.url)
            return route.abort()  # we only need the address, not the bytes
        if req.resource_type in ("image", "font", "stylesheet"):
            return route.abort()
        route.continue_()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"],
                                     executable_path=os.environ.get("CHROMIUM_PATH") or None)
        try:
            ctx = browser.new_context(
                user_agent=UA,
                viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            page.route("**/*", handle)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            try:
                page.wait_for_load_state("networkidle", timeout=7000)
            except Exception:
                pass
            for _ in range(4):  # scroll to trigger lazy-loaded videos
                page.mouse.wheel(0, 2500)
                page.wait_for_timeout(600)
            html, final = page.content(), page.url
            title = page.title()
            try:
                for u in page.evaluate("[...document.querySelectorAll('video')]"
                                       ".map(v => v.currentSrc || v.src).filter(Boolean)"):
                    if u.startswith("http"):
                        streams.setdefault(u, u)
            except Exception:
                pass
        finally:
            browser.close()

    results = extract_videos(html, final)
    if not results and not streams:
        results = infer_video_cards(BeautifulSoup(html, "html.parser"), final)
    have = {r["url"] for r in results}
    host = urlparse(final).netloc.removeprefix("www.")
    for u in streams:
        if u not in have:
            kind = "stream" if re.search(r"\.(m3u8|mpd)", u, re.I) else "video file"
            results.append({"title": f"{title or host} ({kind})", "url": u, "source": host,
                            "duration": "", "description": "", "published": ""})
    return {"page_title": title or host, "results": results, "html": html, "final": final}


VIDEO_PATH = re.compile(r"/(videos?|watch|v|clips?|movies?|films?|play|player|episodes?|tv|reel|reels|media|lessons?)(/|$|\.)", re.I)


def find_video_pages(html: str, base_url: str, limit: int = 12) -> list[str]:
    """Links on the same site that probably lead to individual video pages."""
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(base_url).netloc
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        u = urljoin(base_url, a["href"]).split("#")[0]
        p = urlparse(u)
        if p.netloc != host or u == base_url or u in out or p.path in ("", "/"):
            continue
        # a link that looks like a video page, or that wraps a thumbnail + video-ish word
        if VIDEO_PATH.search(p.path) and p.path.count("/") >= 2 or (a.find("img") and "video" in a.get_text().lower()):
            out.append(u)
        if len(out) >= limit:
            break
    return out


def crawl_video_pages(html: str, base_url: str, limit: int = 12) -> list[dict]:
    """Open the individual video pages a listing links to and collect the video from each."""
    from concurrent.futures import ThreadPoolExecutor

    limit = min(limit, safety.MAX_PAGES_CRAWLED)
    pages = [u for u in find_video_pages(html, base_url, limit) if not safety.is_blocked_host(u)]

    def one(u: str):
        try:
            page_html, final = fetch_html(u)
            found = extract_videos(page_html, final)
            if found:
                t = BeautifulSoup(page_html, "html.parser").title
                best = found[0]
                if t and t.string:
                    best["title"] = re.sub(r"\s+", " ", t.string).strip()
                return best
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(6) as ex:
        results = [r for r in ex.map(one, pages) if r]
    seen, out = set(), []
    for r in results:
        if r["url"] not in seen:
            seen.add(r["url"])
            out.append(r)
    return out


MAX_DOWNLOAD = 2_000_000_000  # 2 GB safety cap


def is_direct_media(url: str) -> bool:
    return bool(VIDEO_FILE.search(urlparse(url).path))


def download_direct(url: str, dest_dir: str, referer: str | None = None,
                    allow_private: bool = False) -> str:
    """Download a plain video file (mp4/webm/...) over HTTP. Many small sites need a Referer."""
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    for _ in range(5):  # follow redirects manually so each hop is checked
        if not allow_private and not is_public_url(url):
            raise ValueError("That URL isn't allowed.")
        r = requests.get(url, headers=headers, timeout=20, allow_redirects=False, stream=True)
        if r.is_redirect:
            url = urljoin(url, r.headers.get("Location", ""))
            continue
        r.raise_for_status()
        name = os.path.basename(urlparse(url).path) or "video.mp4"
        path = os.path.join(dest_dir, re.sub(r"[^\w.\- ]", "_", name)[:100])
        total = 0
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                total += len(chunk)
                if total > MAX_DOWNLOAD:
                    raise ValueError("File is larger than the 2 GB limit.")
                f.write(chunk)
        return path
    raise ValueError("Too many redirects.")
