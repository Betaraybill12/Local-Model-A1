"""Polite, permission-respecting cataloging of watch pages, listings, sitemaps and JSON feeds.

Every page request checks robots.txt, refuses non-public hosts, never follows a redirect off the
site and never runs page scripts or downloads video.
"""
from __future__ import annotations

import gzip
import io
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request

from . import CRAWLER_AGENT, robots, safety
from .db import connect
from .htmlmeta import (Entry, PageLinks, direct_files, embedded_entries, page_entries, parse, social_entry,
                       thumbnail_url)
from .listing import is_listing
from .netsafe import NoRedirect, failure_reason, open_url, read_limited, public_https_url, require_public_host, site_key
from .providers import official_embed

PAGE_LIMIT = 4 * 1024 * 1024
__all__ = ["AgeVerificationRequired", "ScanBudget", "catalog_page", "discover_sitemap", "map_portal", "next_discovery_pages",
           "read_feed", "read_listing", "read_page", "record_visits", "run_import", "store_catalog", "pause"]


class ScanBudget(ValueError):
    """The per-pass page budget is spent; the scan should stop and resume next time."""


class AgeVerificationRequired(Exception):
    """A site asked a signed-out visitor to verify their age. Molecule reports this and stops."""


def pause(url: str) -> None:
    """Wait between requests to one site: 0.5 s, or the site's own Crawl-delay if longer."""
    try:
        time.sleep(robots.delay(url))
    except (OSError, ValueError, HTTPError):
        time.sleep(0.5)


class PageRedirect(HTTPRedirectHandler):
    """Follow redirects only within the same site, re-checking host and robots.txt on each hop."""
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_https_url(newurl) or site_key(newurl) != site_key(req.full_url):
            return None
        require_public_host(newurl)
        if req.headers.get("Accept") in ("text/html", "application/xml,text/xml") and not robots.allows(newurl):
            raise ValueError("Blocked by robots.txt.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_VERIFY_HEADING = re.compile(r"<(?:title|h1)\b[^>]*>(.*?)</(?:title|h1)>", re.I | re.S)
_VERIFY_TEXT = re.compile(r"^(?:age verification(?: required)?|verify your age|confirm your age)(?:$|[.!? |:–—-])", re.I)


def has_verification_prompt(document: str) -> bool:
    for heading in _VERIFY_HEADING.findall(document):
        if _VERIFY_TEXT.search(" ".join(re.sub(r"<[^>]+>", " ", heading).split())):
            return True
    return False


def read_page(source: str) -> tuple[str, str]:
    """Fetch an HTML page politely. Returns (final_url, document)."""
    if not public_https_url(source):
        raise ValueError("Expected an HTTPS watch page without embedded credentials.")
    require_public_host(source)
    if not robots.allows(source):
        raise ValueError("Blocked by robots.txt.")
    request = Request(source, headers={"Accept": "text/html", "User-Agent": CRAWLER_AGENT})
    with open_url(request, PageRedirect()) as response:
        if response.headers.get_content_type() != "text/html":
            raise ValueError("Response is not an HTML page.")
        raw = read_limited(response, PAGE_LIMIT)
        if len(raw) > PAGE_LIMIT:
            raise ValueError("Page exceeds the 4 MiB limit.")
        try:
            document = raw.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            document = raw.decode("utf-8", errors="replace")
        if has_verification_prompt(document):
            raise AgeVerificationRequired()
        return response.geturl(), document


def catalog_page(source: str, include_media: bool) -> list[Entry]:
    """Catalog entries on a page: the videos it describes, its own player or file, or the supported
    players it embeds."""
    final_url, document = read_page(source)
    markup = parse(document)
    entries = page_entries(markup, final_url, include_media)
    if not entries:
        fallback = social_entry(markup, final_url, include_media)
        entries = [fallback] if fallback else []
    files = direct_files(markup, final_url) if include_media else []
    frame = None
    if include_media:
        frame = next((found for raw, _ in markup.frames
                      if (found := official_embed(_join(final_url, raw)))), None)
    if len(entries) == 1 and entries[0].url == final_url:
        entry = entries[0]
        if files and not entry.preview:
            entry = entry._replace(preview=files[0])
        if frame and not entry.embed:
            entry = entry._replace(embed=frame)
        entries = [entry]
    if not entries:
        entries = embedded_entries(markup, final_url)
    if not entries and files:
        title = markup.social.get("og:title") or markup.page_title
        if title:
            entries = [Entry(title.strip()[:200], urlsplit(final_url).hostname[:100], final_url, False, files[0],
                             (markup.social.get("og:description") or "").strip()[:2000] or None, None, None,
                             thumbnail_url(markup.poster, final_url))]
    if final_url != source:
        # Navigation sections refer to the originally discovered watch URL.
        entries = [entry._replace(url=source) if entry.url == final_url else entry for entry in entries]
    return entries


def _join(base, raw):
    try:
        return urljoin(base, raw)
    except ValueError:
        return ""


def read_listing(url: str, pages: int = 3) -> PageLinks:
    """Read a listing page and follow its rel="next" links on the same site, up to ``pages`` pages."""
    final_url, document = read_page(url)
    page = PageLinks(final_url)
    page.feed(document)
    seen = {url, final_url}
    for _ in range(pages - 1):
        following = page.next
        if not following or following in seen:
            break
        page.next = None
        seen.add(following)
        pause(following)
        try:
            final_url, document = read_page(following)
        except (OSError, ValueError):
            break
        page.source = final_url
        page.feed(document)
    return page


def watch_candidate(url: str, prefix: str) -> bool:
    return urlsplit(url).path.startswith(prefix)


def map_portal(home: str, prefix: str, warnings: list | None = None, reader=read_listing) -> dict:
    """Map a site's homepage and up to twelve navigation sections to candidate watch pages."""
    page = reader(home)
    sections = [(home, "Home", page)]
    for url, label in list(page.menu.items())[:12]:
        if url == home or (prefix != "/" and urlsplit(url).path.startswith(prefix)):
            continue
        try:
            pause(url)
            sections.append((url, label, reader(url)))
        except (OSError, ValueError) as error:
            detail = f"{label} ({failure_reason(error)})"
            if warnings is not None:
                warnings.append(detail)
    return store_sections(home, prefix, sections)


def store_sections(home, prefix, sections) -> dict:
    candidates: dict = {}
    with connect() as db:
        for section_url, label, section in sections:
            titles = [url for url in section.urls if watch_candidate(url, prefix)]
            db.execute("DELETE FROM portal_sections WHERE home=? AND section=?", (home, section_url))
            db.executemany("INSERT OR IGNORE INTO portal_sections VALUES (?,?,?,?)",
                           ((home, section_url, label, url) for url in titles))
            candidates.update(dict.fromkeys(titles))
    return candidates


def discover_sitemap(source: str, prefix: str) -> dict[str, str]:
    """Watch-page URLs (with their lastmod stamps) from a sitemap or sitemap index on the same host."""
    if not public_https_url(source):
        raise ValueError("Expected an HTTPS sitemap URL.")
    require_public_host(source)
    authority = site_key(source)
    pending, seen, pages = [source], set(), {}
    limit = 2 * 1024 * 1024
    while pending and len(seen) < 8:
        sitemap = pending.pop()
        if sitemap in seen:
            continue
        if seen:
            pause(sitemap)
        seen.add(sitemap)
        request = Request(sitemap, headers={"Accept": "application/xml,text/xml", "User-Agent": CRAWLER_AGENT})
        with open_url(request, NoRedirect()) as response:
            raw = read_limited(response, limit)
        if raw[:2] == b"\x1f\x8b":
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as packed:
                    raw = packed.read(limit + 1)
            except (OSError, EOFError):
                raise ValueError("Sitemap could not be decompressed.") from None
        if len(raw) > limit or b"<!DOCTYPE" in raw.upper().replace(b"\x00", b""):
            raise ValueError("Sitemap exceeds the size limit or contains a document type.")
        root = ET.fromstring(raw)
        kind = root.tag.rsplit("}", 1)[-1]
        if kind not in {"sitemapindex", "urlset"}:
            raise ValueError("Expected a sitemap index or URL set.")
        for entry in root.findall("./*"):
            node = entry.find("{*}loc")
            if node is None:
                continue
            address = (node.text or "").strip()
            if not public_https_url(address) or site_key(address) != authority or urlsplit(address).fragment:
                continue
            if kind == "sitemapindex":
                pending.append(address)
            elif watch_candidate(address, prefix):
                pages[address] = (entry.findtext("{*}lastmod") or "").strip()[:40]
    return pages


def next_discovery_pages(pages, limit: int) -> list[str]:
    """Newest sitemap entries first, with pages not yet visited ahead of visited ones."""
    with connect() as db:
        visited = dict(db.execute("SELECT url, checked FROM sitemap_visits"))
    stamps = pages if isinstance(pages, dict) else {}
    ordered = sorted(pages, key=lambda url: stamps.get(url) or "", reverse=True)
    ordered.sort(key=lambda url: visited.get(url, 0))
    return ordered[:limit]


def record_visits(visits) -> None:
    with connect() as db:
        db.executemany("INSERT INTO sitemap_visits (url,checked) VALUES (?,?) "
                       "ON CONFLICT(url) DO UPDATE SET checked=excluded.checked", visits)


def read_feed(source: str) -> list[Entry]:
    """Entries from an authorized JSON feed (a file path or an HTTPS URL)."""
    limit = 1024 * 1024
    if public_https_url(source):
        require_public_host(source)
        with open_url(Request(source, headers={"Accept": "application/json", "User-Agent": CRAWLER_AGENT}),
                      NoRedirect()) as response:
            raw = read_limited(response, limit)
    else:
        with Path(source).open("rb") as file:
            raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Feed exceeds the 1 MiB limit.")
    feed = json.loads(raw)
    if not isinstance(feed, list) or len(feed) > 1000:
        raise ValueError("Expected a JSON array with at most 1,000 entries.")
    entries = []
    for number, item in enumerate(feed, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Entry {number} must be an object.")
        title, provider, url = item.get("title"), item.get("provider"), item.get("url")
        preview, free = item.get("preview"), item.get("free", False)
        if (not isinstance(title, str) or not title.strip() or len(title) > 200
                or not isinstance(provider, str) or not provider.strip() or len(provider) > 100
                or not public_https_url(url) or (preview is not None and not public_https_url(preview))
                or type(free) is not bool):
            raise ValueError(f"Entry {number} has an invalid title, provider, HTTPS URL, preview, or free flag.")
        entries.append(Entry(title.strip(), provider.strip(), url, free, preview, None, None, None,
                             thumbnail_url(item.get("thumbnailUrl") or item.get("thumbnail"), url)))
    return entries


def acceptable(entry: Entry) -> bool:
    """Drop listing/navigation pages and anything the clean-results rules refuse."""
    return not (is_listing(entry.title, entry.url) or safety.is_blocked_host(entry.url)
                or safety.is_blocked_name(entry.provider or "")
                or safety.looks_adult(f"{entry.title} {entry.overview or ''}"))


def store_catalog(entries, verified: bool = False) -> int:
    """Insert or refresh private-library titles. Returns how many distinct titles were kept."""
    unique = {(entry[1], entry[2]): Entry(*entry) for entry in entries}
    unique = {key: entry for key, entry in unique.items() if acceptable(entry)}
    now = time.time()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for e in unique.values():
            existing = db.execute("SELECT id FROM links WHERE private_library=1 AND provider=? AND url=? "
                                  "ORDER BY id LIMIT 1", (e.provider, e.url)).fetchone()
            if existing:
                db.execute("UPDATE links SET verified_video=MAX(verified_video,?), title=?, free=?, "
                           "preview=COALESCE(?,preview), overview=COALESCE(?,overview), "
                           "duration=COALESCE(?,duration), embed=COALESCE(?,embed), poster=COALESCE(?,poster) "
                           "WHERE id=?", (verified, e.title, e.free, e.preview, e.overview, e.duration, e.embed,
                                          e.poster, existing[0]))
            else:
                db.execute("INSERT INTO links (title,provider,url,private_library,free,preview,overview,duration,"
                           "embed,poster,added,verified_video) VALUES (?,?,?,1,?,?,?,?,?,?,?,?)",
                           (e.title, e.provider, e.url, e.free, e.preview, e.overview, e.duration, e.embed,
                            e.poster, now, verified))
    return len(unique)


def run_import(config) -> tuple[int, int]:
    """Run the one-shot --import-feed / --catalog-page / --discover-sitemap / --portal-home commands.

    Returns (titles stored, sources skipped). Raises OSError/ValueError/sqlite3.Error on fatal problems.
    """
    entries: list[Entry] = []
    skipped = 0
    for source in config.import_feed:
        entries.extend(read_feed(source))
    discovered = map_portal(config.portal_home, config.watch_path) if config.portal_home else {}
    for number, sitemap in enumerate(config.discover_sitemap, 1):
        try:
            discovered.update(discover_sitemap(sitemap, config.watch_path))
        except (OSError, ValueError, ET.ParseError):
            skipped += 1
            print(f"Skipped sitemap {number}: unavailable or unsupported XML.")
    pages = list(dict.fromkeys(config.catalog_page))
    chosen = next_discovery_pages({u: s for u, s in discovered.items() if u not in pages}, config.discovery_limit)
    visits = []
    for number, source in enumerate(pages + chosen, 1):
        if number > 1:
            pause(source)
        try:
            found = catalog_page(source, config.include_page_media)
        except (OSError, ValueError):
            found = []
        if number > len(pages):
            visits.append((source, time.time()))
        if not found:
            skipped += 1
            print(f"Skipped page {number}: unavailable or missing supported video metadata.")
        else:
            entries.extend(found)
    count = store_catalog(entries)
    record_visits(visits)
    return count, skipped

