"""Find every video on a given web page.

Every automated request here announces itself honestly, honours robots.txt, stays on public
addresses, and reports captcha / age-check / login pages instead of trying to get past them.
"""
import json
import os
import re
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from video_pages import FILTER_LABEL, is_listing

from . import safety
from .formatting import format_duration
from .safety import PageBlocked, is_public_url  # noqa: F401  (re-exported for callers and tests)

UA = f"Mozilla/5.0 (compatible; {safety.BOT_NAME}/1.0)"  # honest: says who we are
MAX_BYTES = 3_000_000
VIDEO_FILE = re.compile(r"\.(mp4|webm|ogv|ogg|m4v|mov)(\?|#|$)", re.I)


def fetch_html(url: str) -> tuple[str, str]:
    """Download a page safely. Returns (html, final_url).

    Redirects are followed by hand so every hop is checked against the public-address and
    robots.txt rules. A captcha, age check, login wall or bot block raises PageBlocked.
    """
    for _ in range(5):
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


LISTING_HOSTS = {"xvideos.com", "pornhub.com", "xhamster.com"}


def watch_reference(url: str):
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    if parsed.scheme not in ("http", "https") or host not in LISTING_HOSTS:
        return None
    clean = parsed._replace(scheme="https", query="", fragment="").geturl()
    if host == "pornhub.com":
        key = parse_qs(parsed.query).get("viewkey", [""])[0]
        if parsed.path == "/view_video.php" and re.fullmatch(r"[a-zA-Z0-9]+", key):
            return key, f"{clean}?viewkey={key}", f"https://www.pornhub.com/embed/{key}"
    elif host == "xhamster.com":
        match = re.fullmatch(r"/videos/(?:[^/]+-)?(xh[A-Za-z0-9]+|[0-9]+)/?", parsed.path)
        if match:
            key = match[1]
            return key, clean, f"https://xhamster.com/embed/{key}"
    else:
        match = re.fullmatch(r"/(?:video\.([A-Za-z0-9_-]+)|video(\d+)|embedframe/([A-Za-z0-9_-]+))(?:/.*)?", parsed.path)
        if match:
            key = next(value for value in match.groups() if value)
            return key, clean, f"https://www.xvideos.com/embedframe/{key}"
    return None


def extract_listing(soup, base_url: str) -> list[dict]:
    host = urlparse(base_url).netloc.lower().removeprefix("www.")
    items = {}

    def record(url, title="", thumb=""):
        ref = watch_reference(url)
        if not ref or urlparse(url).netloc.lower().removeprefix("www.") != host:
            return
        entry = items.setdefault(ref[0], {
            "url": ref[1],
            "title": "", "thumb": None, "source": host,
            "duration": "", "description": "", "published": "",
        })
        if title and not FILTER_LABEL.fullmatch(title.strip()) and not entry["title"]:
            entry["title"] = " ".join(title.split())
        if thumb and not entry["thumb"]:
            image = urljoin(base_url, thumb)
            if urlparse(image).scheme == "https":
                entry["thumb"] = image

    if watch_reference(base_url):
        title = soup.select_one('meta[property="og:title"]')
        image = soup.select_one('meta[property="og:image"]')
        record(base_url, (title or {}).get("content") or (soup.title.get_text(strip=True) if soup.title else ""),
               (image or {}).get("content"))
    else:
        for link in soup.select("a[href]"):
            img = link.img or {}
            record(urljoin(base_url, link["href"]), link.get("title") or img.get("alt") or link.get_text(" ", strip=True),
                   img.get("data-mediumthumb") or img.get("data-src") or img.get("src"))
        if host == "xhamster.com":
            script = soup.select_one("script#initials-script")
            if script:
                payload = script.get_text().strip().removeprefix("window.initials=").strip()
                try:
                    state, _ = json.JSONDecoder().raw_decode(payload)
                except (ValueError, RecursionError):
                    state = {}
                for key in ("layoutPage", "videoListProps", "videoThumbProps"):
                    state = state.get(key) if isinstance(state, dict) else None
                for card in state if isinstance(state, list) else []:
                    if isinstance(card, dict) and isinstance(card.get("pageURL"), str):
                        title = card.get("title")
                        thumb = card.get("thumbURL") or card.get("imageURL")
                        record(urljoin(base_url, card["pageURL"]), title if isinstance(title, str) else "",
                               thumb if isinstance(thumb, str) else "")
    for video_id, entry in items.items():
        if not entry["title"]:
            entry["title"] = f"Video {video_id}"
    return list(items.values())


def page_poster(soup, base_url):
    for tag in soup.select('meta[property="og:image"][content], meta[name="twitter:image"][content], video[poster]'):
        value = (tag.get('content') or tag.get('poster') or '').strip()
        image = urljoin(base_url, value)
        if value and urlparse(image).scheme == 'https':
            return image
    return None


def extract_videos(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(base_url).netloc.removeprefix("www.")
    if host in LISTING_HOSTS:
        listing = extract_listing(soup, base_url)
        if listing:
            return listing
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


def infer_video_cards(soup, base_url: str, fetch=fetch_html) -> list[dict]:
    """Prioritize repeated card layouts and verify each candidate destination."""
    origin = urlparse(base_url)
    groups = {}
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

    found = {}
    checked = 0
    for group in sorted(groups.values(), key=len, reverse=True):
        for url, card in group.items():
            if is_listing(card["title"], url) or url in found:
                continue
            if checked >= 24:
                return list(found.values())
            checked += 1
            try:
                html, final = fetch(url)
                if urlparse(final).netloc != origin.netloc or is_listing(card["title"], final):
                    continue
                detail = BeautifulSoup(html, "html.parser")
                # A listing can embed previews or contain several VideoObjects.
                # Require page-level video evidence or a single structured video.
                if detail.select_one('meta[property="og:type"][content^="video."]') or (
                        not detail.select_one('[itemtype$="ItemList"]')
                        and not re.search(r'"@type"\s*:\s*"ItemList"', html)
                        and len(detail.select("video")) <= 1
                        and len(re.findall(r'"@type"\s*:\s*"VideoObject"', html)) <= 1
                        and has_video_metadata(html)):
                    card["thumb"] = page_poster(detail, final) or card.get("thumb")
                    card["verified_page"] = True
                    found[url] = card
            except (ValueError, OSError):
                continue
    return list(found.values())


SHEESHFANS_HOSTS = {"sheeshfans.com", "www.sheeshfans.com"}
SHEESHFANS_WATCH = re.compile(r"/video/(\d+)(?:/[^/]+)?/?")


def is_sheeshfans(url: str) -> bool:
    return urlparse(url).hostname in SHEESHFANS_HOSTS


def sheeshfans_cards(soup, url: str, fetch) -> list[dict]:
    def card(detail, watch_url):
        def meta(*names):
            for name in names:
                tag = detail.find("meta", attrs={"property": name}) or detail.find("meta", attrs={"name": name})
                if tag and tag.get("content"):
                    return tag["content"].strip()
            return ""

        heading = detail.find("h1")
        title = meta("og:title") or (heading.get_text(" ", strip=True) if heading else "")
        share = any(button.get_text(" ", strip=True) == "Share" for button in detail.find_all("button"))
        if not title or not (meta("og:type").startswith("video") or detail.find("video") or share):
            return None
        thumb = meta("og:image", "twitter:image")
        duration = meta("video:duration", "og:video:duration")
        return {
            "title": title, "url": watch_url, "source": "sheeshfans.com",
            "thumb": urljoin(watch_url, thumb) if thumb else None,
            "description": meta("og:description", "description"),
            "duration": format_duration(int(duration)) if duration.isdecimal() and len(duration) <= 8 else "",
            "published": "", "verified_page": True,
        }

    if SHEESHFANS_WATCH.fullmatch(urlparse(url).path):
        result = card(soup, url)
        return [result] if result else []

    candidates = {}
    for anchor in soup.select("a[href]"):
        target = urlparse(urljoin(url, anchor["href"]))
        match = SHEESHFANS_WATCH.fullmatch(target.path)
        if target.scheme == "https" and target.netloc in SHEESHFANS_HOSTS and match:
            candidates.setdefault(match[1], target._replace(query="", fragment="").geturl())
        if len(candidates) == 12:
            break

    results = []
    for video_id, target in candidates.items():
        try:
            html, final = fetch(target)
        except (ValueError, OSError):
            continue
        match = SHEESHFANS_WATCH.fullmatch(urlparse(final).path)
        if is_sheeshfans(final) and match and match[1] == video_id:
            result = card(BeautifulSoup(html, "html.parser"), final)
            if result:
                results.append(result)
    return results


def listing_cards(soup, base):
    host = urlparse(base).netloc.lower().removeprefix('www.')
    pattern = {'xnxx.com': r'/video-[^/]+(?:/[^/]*)?/?', 'fapello.com': r'/[^/]+/[0-9]+/'}.get(host)
    if not pattern or (host == 'fapello.com' and not urlparse(base).path.startswith(('/videos/', '/video/'))):
        return []
    cards = {}
    for anchor in soup.select('a[href]'):
        target = urlparse(urljoin(base, anchor['href']))
        if target.scheme != 'https' or target.netloc.lower().removeprefix('www.') != host or not re.fullmatch(pattern, target.path):
            continue
        url = target._replace(query='', fragment='').geturl()
        image = anchor.find('img')
        title = anchor.get('title') or (image.get('alt') if image else '') or anchor.get_text(' ', strip=True)
        thumb = (image.get('data-src') or image.get('data-original') or image.get('src')) if image else None
        card = cards.setdefault(url, {'url': url, 'source': host, 'verified_page': True})
        if title and not card.get('title'):
            card['title'] = title
        if thumb and not thumb.startswith('data:'):
            card['thumb'] = urljoin(base, thumb)
    return [card for card in cards.values() if card.get('title') or card.get('thumb')]


def scrape_site(url: str, fetch=fetch_html) -> dict:
    html, final = fetch(url)
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title else ""
    next_url = None
    for tag in soup.select('[rel~="next"][href], a.next-page[href], .pagination a.next[href], a[aria-label="Next page" i][href]'):
        target = urljoin(final, tag['href']).partition('#')[0]
        if urlparse(target)[:2] == urlparse(final)[:2] and target != final:
            next_url = target
            break
    return {"page_title": title or urlparse(final).netloc, "next": next_url, "final": final,
            "results": (sheeshfans_cards(soup, final, fetch) if is_sheeshfans(url) and is_sheeshfans(final)
                        else listing_cards(soup, final) or extract_videos(html, final) or infer_video_cards(soup, final, fetch))}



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
    pages = find_video_pages(html, base_url, limit)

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
