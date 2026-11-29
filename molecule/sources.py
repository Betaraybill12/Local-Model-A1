"""Automatic video sources: saved sites and subreddits that are re-scanned on a schedule."""
from __future__ import annotations

import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from urllib.error import HTTPError
from urllib.parse import urlsplit

from . import config, crawl, robots, safety
from .db import connect
from .htmlmeta import Entry, thumbnail_url
from .listing import is_listing
from .netsafe import failure_reason, public_https_url, site_key

REDDIT_HOSTS = ("www.reddit.com", "reddit.com", "old.reddit.com")
MAX_FOUND = 200
FILLING_TARGET = 3000        # keep scanning each minute until this many verified titles exist
sync_wakeup = threading.Event()
active_sites: set[str] = set()
scan_lock = threading.Lock()


def catalog_rows(rows) -> list[Entry]:
    """Turn Video Finder result dicts into catalog entries."""
    entries = []
    for row in rows:
        url = row.get("url")
        if not public_https_url(url):
            continue
        provider = urlsplit(url).hostname
        preview = url if crawl_direct(url) else None
        if public_https_url(row.get("play")):
            preview = row["play"]
        embed = row.get("embed")
        if is_listing(row.get("title"), url) or not (preview or embed or row.get("verified_page")):
            continue
        entries.append(Entry((row.get("title") or provider)[:200], provider, url, False, preview,
                             row.get("description"), row.get("duration"),
                             embed if public_https_url(embed) else None, thumbnail_url(row.get("thumb"), url)))
    return entries


def crawl_direct(url: str) -> bool:
    from .htmlmeta import direct_media_url
    return direct_media_url(url)


def finder_entries(mode: str, value: str) -> list[Entry]:
    """Run a Video Finder web search and convert its results. Raises ValueError with a readable message."""
    try:
        from finder import find_videos
        rows = find_videos(mode, value)
    except ImportError as error:
        raise ValueError("Install the Video Finder dependencies with python -m pip install -r requirements.txt.") from error
    except Exception as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        if status in (401, 403):
            raise ValueError(f"The source declined the signed-out request (HTTP {status}).") from error
        if isinstance(error, ValueError):
            raise
        raise ValueError("Video Finder could not finish the request. Check the source and try again.") from error
    return catalog_rows(rows)


def normalize_source(home, prefix=None) -> tuple[str, str | None]:
    """Validate and canonicalise a source address typed into Settings."""
    if not isinstance(home, str):
        raise ValueError("Enter a website address.")
    home = home.strip()
    if re.match(r"^/?r/[A-Za-z0-9_]+(?:/|$)", home):
        home = "https://www.reddit.com/" + home.lstrip("/")
    if "://" not in home:
        home = "https://" + home
    if not public_https_url(home):
        raise ValueError("Enter a valid HTTPS website address.")
    safety.check_source(home)
    parts = urlsplit(home)
    home = parts._replace(netloc=parts.netloc.lower(), path=parts.path or "/", fragment="").geturl()
    if prefix is not None and (not isinstance(prefix, str) or len(prefix) > 500 or not prefix.startswith("/")):
        raise ValueError("Enter a watch-page path beginning with /.")
    return home, prefix


def save_source(home, prefix=None) -> str:
    home, prefix = normalize_source(home, prefix)
    with connect() as db:
        db.execute("INSERT INTO auto_sources(url,prefix) VALUES (?,?) ON CONFLICT(url) DO UPDATE SET "
                   "listing_cursor=CASE WHEN COALESCE(?,prefix)!=prefix THEN NULL ELSE listing_cursor END,"
                   "listing_offset=CASE WHEN COALESCE(?,prefix)!=prefix THEN 0 ELSE listing_offset END,"
                   "prefix=COALESCE(?,prefix),next_run=0,status='Queued'", (home, prefix or "/", prefix, prefix, prefix))
    sync_wakeup.set()
    return home


# ----------------------------------------------------------------------------- scanning

def _sync_reddit(home: str):
    from finder import decorate, reddit_source
    listing = reddit_source.parse_listing(home)
    if not listing:
        return None
    sub, sort, period = listing
    try:
        batch = reddit_source.fetch_listing(sub, sort, period, want=MAX_FOUND,
                                            max_pages=min(config.settings.scan_limit, 4))
    except RuntimeError as error:
        return str(error)
    rows, _ = safety.filter_results(batch["results"])
    count = crawl.store_catalog(catalog_rows([decorate(row) for row in rows]), verified=True)
    return f"Reddit scan found or refreshed {count} videos."


def sync_source(home: str, prefix: str) -> str:
    """Scan one saved source and return a status line for Settings."""
    if urlsplit(home).hostname in REDDIT_HOSTS:
        status = _sync_reddit(home)
        if status:
            return status
    limit = config.settings.scan_limit
    warnings: list[str] = []
    found: dict[str, Entry] = {}
    visited: set[str] = set()
    page_count = requested = 0
    with connect() as db:
        source = db.execute("SELECT id,listing_cursor,listing_offset FROM auto_sources WHERE url=? AND prefix=?",
                            (home, prefix)).fetchone()
    listing = source[1] if source and source[1] and site_key(source[1]) == site_key(home) else home
    offset = source[2] if source and listing == source[1] else 0

    def fetch_listing(address):
        nonlocal requested
        if requested >= limit:
            raise crawl.ScanBudget("Scan page budget reached.")
        requested += 1
        final, html = crawl.read_page(address)
        return html, final

    try:
        from finder import decorate, site_scraper
        while listing and listing not in visited and page_count < 12 and requested < limit:
            visited.add(listing)
            page = site_scraper.scrape_site(listing, fetch=fetch_listing, skip=offset)
            visited.add(page["final"])
            page_count += 1
            rows = catalog_rows([decorate(row) for row in page["results"]])
            if page.get("inferred"):
                # Card verification resumes by candidate count; an unfinished pass stays on this page.
                for entry in rows:
                    if urlsplit(entry.url).path.startswith(prefix):
                        found.setdefault(entry.url, entry)
                offset = 0 if page["complete"] else page["examined"]
            else:
                index = len(rows)
                for index in range(offset, len(rows)):
                    entry = rows[index]
                    if urlsplit(entry.url).path.startswith(prefix):
                        found.setdefault(entry.url, entry)
                        if len(found) >= MAX_FOUND:
                            break
                else:
                    index = len(rows)
                offset = index + 1 if index + 1 < len(rows) else 0
            if not offset:
                listing = page["next"]
                if listing in visited:
                    listing = None
            if len(found) >= MAX_FOUND:
                break
            if offset:
                break                       # budget spent mid-page: resume here next pass
            if listing and listing not in visited:
                crawl.pause(listing)
    except ModuleNotFoundError as error:
        warnings.append(f"Video Finder module {error.name!r} is missing. "
                        "Run py -m pip install -r requirements.txt from the Molecule folder.")
    except (ValueError, OSError) as error:
        if source and listing != home and isinstance(error, HTTPError) and error.code in (404, 410):
            listing, offset = None, 0
            with connect() as db:
                db.execute("UPDATE auto_sources SET listing_cursor=NULL,listing_offset=0 WHERE id=?", (source[0],))
        warnings.append(f"Video Finder ({failure_reason(error)})")
    finder_rows = list(found.values())
    if finder_rows and (prefix == "/" or len(finder_rows) == MAX_FOUND or requested >= limit):
        count = crawl.store_catalog(finder_rows, verified=True)
        if source:
            with connect() as db:
                db.execute("UPDATE auto_sources SET listing_cursor=?,listing_offset=? WHERE id=? AND prefix=?",
                           (listing, offset, source[0], prefix))
        status = f"Video Finder found or refreshed {count} videos across {page_count} listing page(s)."
        return status + (" A later page could not be loaded." if warnings else "")
    return _sync_portal(home, prefix, finder_rows, warnings, max(0, limit - requested))


def _sync_portal(home, prefix, seed: list[Entry], warnings: list[str], budget: int) -> str:
    """Fallback scan: map the homepage's sections and sitemaps, then check watch pages one by one."""
    candidates = crawl.map_portal(home, prefix, warnings)
    try:
        for sitemap in robots.sitemaps(home):
            crawl.pause(sitemap)
            candidates.update(crawl.discover_sitemap(sitemap, prefix))
    except (OSError, ValueError, ET.ParseError) as error:
        warnings.append(f"sitemap ({failure_reason(error)})")
    pages = crawl.next_discovery_pages(candidates, budget)
    entries = list(seed)
    visits, failures, missing = [], {}, 0
    for number, page in enumerate(pages, 1):
        with connect() as db:
            db.execute("UPDATE auto_sources SET status=? WHERE url=?",
                       (f"Checking page {number} of {len(pages)}. {len(entries)} videos found so far.", home))
        crawl.pause(page)
        try:
            found = crawl.catalog_page(page, True)
            missing += not found
        except (OSError, ValueError, RecursionError) as error:
            reason = failure_reason(error)
            failures[reason] = failures.get(reason, 0) + 1
            found = []
        entries.extend(found)
        visits.append((page, time.time()))
    unique = {(e.provider, e.url): e for e in entries if not is_listing(e.title, e.url)}
    count = crawl.store_catalog(list(unique.values())[:MAX_FOUND], verified=True)
    crawl.record_visits(visits)
    status = f"Checked {len(pages)} pages. Found or refreshed {count} videos."
    if missing:
        status += f" Pages without recognized video metadata: {missing}."
    if failures:
        status += " Fetch or parse failures: " + ", ".join(f"{reason} ({n})" for reason, n in failures.items()) + "."
    if warnings:
        status += " Skipped sections: " + ", ".join(warnings) + "."
    return status


# ----------------------------------------------------------------------------- scheduling

def claim_source():
    """Atomically pick the next due source whose site is not already being scanned."""
    with scan_lock, connect() as db:
        due = db.execute("SELECT id,url,prefix,listing_cursor,listing_offset FROM auto_sources "
                         "WHERE next_run BETWEEN 0 AND ? ORDER BY next_run,id", (time.time(),)).fetchall()
        for source in due:
            key = site_key(source[1])
            if key not in active_sites:
                db.execute("UPDATE auto_sources SET status='Checking site' WHERE id=?", (source[0],))
                active_sites.add(key)
                return source
    return None


def scan_status(home: str, prefix: str) -> tuple[bool, str]:
    """Run one scan. Returns (paused, status line); never raises for expected failures."""
    try:
        return False, sync_source(home, prefix)
    except crawl.AgeVerificationRequired:
        return True, ("Age verification required. Open the provider to complete its check. "
                      "Background scans use a separate signed-out session.")
    except (OSError, ValueError) as error:
        return False, f"Site check failed: {failure_reason(error)}. Next scheduled check in one hour."
    except ModuleNotFoundError as error:
        return False, (f"Missing Python module {error.name!r}. Extract the complete Molecule ZIP, "
                       "run py -m pip install -r requirements.txt, restart Molecule, then refresh this source.")
    except Exception as error:  # a broken source must never kill the worker thread
        return False, f"Could not finish checking this site ({type(error).__name__}). Will retry."


def run_one() -> bool:
    """Claim and scan one due source. Returns True if a source was processed."""
    source = None
    try:
        source = claim_source()
        if not source:
            return False
        paused, status = scan_status(source[1], source[2])
        with connect() as db:
            checkpoint = db.execute("SELECT listing_cursor,listing_offset FROM auto_sources WHERE id=?",
                                    (source[0],)).fetchone()
            filling = checkpoint and checkpoint[0] and tuple(checkpoint) != tuple(source[3:]) and db.execute(
                "SELECT count(*) FROM links WHERE private_library=1 AND verified_video=1").fetchone()[0] < FILLING_TARGET
            db.execute("UPDATE auto_sources SET status=?,next_run=? WHERE id=?",
                       (status, -1 if paused else time.time() + (60 if filling else 3600), source[0]))
        return True
    except sqlite3.Error:
        return False
    finally:
        if source:
            with scan_lock:
                active_sites.discard(site_key(source[1]))


def sync_worker(stop: threading.Event | None = None) -> None:
    while not (stop and stop.is_set()):
        sync_wakeup.clear()
        if run_one():
            continue
        sync_wakeup.wait(30)


def start_workers(count: int) -> list[threading.Thread]:
    threads = [threading.Thread(target=sync_worker, name=f"catalog-sync-{n}", daemon=True) for n in range(count)]
    for thread in threads:
        thread.start()
    return threads
