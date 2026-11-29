"""Find every video on a given web page (the companion app's version: it never lists adult sites)."""
import json
import os
import re
from urllib.parse import parse_qs, urljoin, urlparse

import _bootstrap  # noqa: F401  (puts the shared finder package on sys.path)
import requests
from bs4 import BeautifulSoup

from finder import safety
from finder.formatting import format_duration
from finder.safety import PageBlocked, is_public_url  # noqa: F401  (re-exported: app.py uses them)

UA = f"Mozilla/5.0 (compatible; {safety.BOT_NAME}/1.0)"  # honest: says who we are
MAX_BYTES = 3_000_000
VIDEO_FILE = re.compile(r"\.(mp4|webm|ogv|ogg|m4v|mov)(\?|#|$)", re.I)


def fetch_html(url: str) -> tuple[str, str]:
    """Download a page safely. Returns (html, final_url)."""
    for _ in range(5):  # follow redirects manually so each hop is checked
        if not is_public_url(url):
            raise ValueError("That URL isn't allowed (must be a public http/https site).")
        if not safety.robots_allows(url):
            raise ValueError(safety.ROBOTS_MESSAGE)
        r = requests.get(url, headers={"User-Agent": UA}, timeout=10,
                         allow_redirects=False, stream=True)
        if r.is_redirect:
            url = urljoin(url, r.headers.get("Location", ""))
            continue
        body = r.raw.read(MAX_BYTES, decode_content=True).decode(r.encoding or "utf-8", errors="replace")
        if r.status_code in (401, 403, 429, 451, 503):
            raise PageBlocked(*safety.detect_block(body, r.status_code))
        r.raise_for_status()
        if "html" not in r.headers.get("Content-Type", "html"):
            raise ValueError("That URL isn't a web page.")
        return body, url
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


def scrape_site(url: str) -> dict:
    html, final = fetch_html(url)
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title else ""
    return {"page_title": title or urlparse(final).netloc,
            "results": extract_videos(html, final), "html": html}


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
                    "duration": format_duration(dur),
                    "description": "", "published": ""})
    return out


STREAM = re.compile(r"\.(m3u8|mpd|mp4|webm|m4v|mov)(\?|$)", re.I)


def chromium_args() -> list[str]:
    """Chromium's sandbox stays on unless it cannot work (running as root, or MOLECULE_NO_SANDBOX=1)."""
    as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    return ["--no-sandbox"] if as_root or os.environ.get("MOLECULE_NO_SANDBOX") == "1" else []


def scrape_rendered(url: str, allow_private: bool = False, timeout: int = 20) -> dict:
    """Open the page in a headless browser so JavaScript runs, then extract videos.

    Also records video/stream requests the page makes (mp4, webm, m3u8, mpd).
    Needs:  pip install playwright && playwright install chromium
    """
    from playwright.sync_api import sync_playwright

    if not safety.robots_allows(url):
        raise ValueError(safety.ROBOTS_MESSAGE)
    streams: dict[str, str] = {}
    host_ok: dict[str, bool] = {}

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
        browser = pw.chromium.launch(args=chromium_args(),
                                     executable_path=os.environ.get("CHROMIUM_PATH") or None)
        try:
            ctx = browser.new_context(
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            f"(KHTML, like Gecko) Chrome/124.0 Safari/537.36 {safety.BOT_NAME}/1.0"),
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
    have = {r["url"] for r in results}
    host = urlparse(final).netloc.removeprefix("www.")
    for u in streams:
        if u not in have:
            kind = "stream" if re.search(r"\.(m3u8|mpd)", u, re.I) else "video file"
            results.append({"title": f"{title or host} ({kind})", "url": u, "source": host,
                            "duration": "", "description": "", "published": ""})
    return {"page_title": title or host, "results": results, "html": html, "final": final}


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
    pages = [u for u in find_video_pages(html, base_url, limit)
             if not safety.is_blocked_host(u) and safety.robots_allows(u)]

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
