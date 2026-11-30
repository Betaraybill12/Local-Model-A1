import argparse
import base64
import contextlib
import getpass
import gzip
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from video_pages import is_listing

APP = Path(__file__).resolve().parent
BUILD = 'Discovery r11'
PROVIDERS = {
    'netflix': ('Netflix', 'https://www.netflix.com/'),
    'prime-video': ('Prime Video', 'https://www.primevideo.com/'),
    'disney-plus': ('Disney+', 'https://www.disneyplus.com/'),
    'hulu': ('Hulu', 'https://www.hulu.com/'),
    'apple-tv': ('Apple TV', 'https://tv.apple.com/'),
    'tubi': ('Tubi', 'https://tubitv.com/'),
    'youtube': ('YouTube', 'https://www.youtube.com/'),
    'vimeo': ('Vimeo', 'https://vimeo.com/'),
    'dailymotion': ('Dailymotion', 'https://www.dailymotion.com/'),
    'twitch': ('Twitch', 'https://www.twitch.tv/'),
    'internet-archive': ('Internet Archive', 'https://archive.org/'),
}
# Thumbnail hosts Molecule will store for pasted links (from the services' own oEmbed answers).
POSTER_HOSTS = ('.vimeocdn.com', '.ytimg.com', '.dmcdn.net')


def dailymotion_video_id(value):
    """Return the video ID from a Dailymotion page or dai.ly short link."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = (parts.hostname or '').lower().removeprefix('www.')
    if parts.scheme not in ('http', 'https'):
        return None
    if host == 'dai.ly':
        video = parts.path.lstrip('/').split('/')[0]
    elif host == 'dailymotion.com':
        found = re.match(r'/(?:embed/)?video/([A-Za-z0-9]+)', parts.path)
        video = found and found[1]
    else:
        return None
    return video if video and re.fullmatch(r'[A-Za-z0-9]{5,12}', video) else None


def archive_item_id(value):
    """Return the item identifier from an Internet Archive details or embed link."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = (parts.hostname or '').lower().removeprefix('www.')
    found = re.match(r'/(?:details|embed)/([A-Za-z0-9][\w.-]{0,99})', parts.path)
    return found[1] if parts.scheme in ('http', 'https') and host == 'archive.org' and found else None


def canonical_video(value):
    """Map a player or watch URL from a supported service to (service name, canonical page URL)."""
    video = youtube_video_id(value)
    if video:
        return 'YouTube', f'https://www.youtube.com/watch?v={video}'
    vimeo = vimeo_video(value)
    if vimeo:
        return 'Vimeo', f'https://vimeo.com/{vimeo[0]}' + (f'/{vimeo[1]}' if vimeo[1] else '')
    daily = dailymotion_video_id(value)
    if daily:
        return 'Dailymotion', f'https://www.dailymotion.com/video/{daily}'
    item = archive_item_id(value)
    if item:
        return 'Internet Archive', f'https://archive.org/details/{item}'
    return None


def official_embed(value):
    """The service's own embed-player URL for a supported video link, or None."""
    video = youtube_video_id(value)
    if video:
        return f'https://www.youtube-nocookie.com/embed/{video}?rel=0'
    vimeo = vimeo_video(value)
    if vimeo:
        return f'https://player.vimeo.com/video/{vimeo[0]}' + (f'?h={vimeo[1]}' if vimeo[1] else '')
    daily = dailymotion_video_id(value)
    if daily:
        return f'https://www.dailymotion.com/embed/video/{daily}'
    item = archive_item_id(value)
    if item:
        return f'https://archive.org/embed/{item}'
    return None


def youtube_video_id(value):
    """Return the 11-character video ID from a YouTube watch, share, shorts or embed link."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = (parts.hostname or '').lower().removeprefix('www.').removeprefix('m.')
    video = None
    if parts.scheme in ('http', 'https'):
        if host == 'youtu.be':
            video = parts.path.lstrip('/').split('/')[0]
        elif host in ('youtube.com', 'youtube-nocookie.com'):
            if parts.path == '/watch':
                video = (parse_qs(parts.query).get('v') or [''])[0]
            else:
                found = re.match(r'/(?:shorts|embed|live|v)/([^/?]+)', parts.path)
                video = found and found[1]
    return video if video and re.fullmatch(r'[\w-]{11}', video) else None


def vimeo_video(value):
    """Return (id, unlisted_hash_or_None) from a Vimeo page or player link."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = (parts.hostname or '').lower().removeprefix('www.')
    if parts.scheme not in ('http', 'https') or host not in ('vimeo.com', 'player.vimeo.com'):
        return None
    segments = [part for part in parts.path.split('/') if part]
    for position, segment in enumerate(segments):
        if re.fullmatch(r'\d{3,12}', segment):
            following = segments[position + 1] if position + 1 < len(segments) else ''
            key = following if re.fullmatch(r'[0-9a-f]{8,12}', following) else (parse_qs(parts.query).get('h') or [''])[0]
            return segment, key if re.fullmatch(r'[0-9a-f]{8,12}', key) else None
    return None


VIDEO_FORMATS = {'.mp4', '.m4v', '.webm', '.mov', '.mkv', '.avi'}
AUDIO_FORMATS = {'.mp3', '.m4a', '.aac', '.ogg', '.oga', '.opus', '.wav', '.flac'}
FORMATS = VIDEO_FORMATS | AUDIO_FORMATS
# Direct media addresses that the browser player can use (a feed's podcast episode, a page's <video> file).
PLAYABLE_URL_FORMATS = {'.mp4', '.webm', '.m4v'} | AUDIO_FORMATS

def build_parser():
    parser = argparse.ArgumentParser(description='Run your personal Molecule server')
    parser.add_argument('--media', type=Path, default=APP / 'media')
    parser.add_argument('--private-media', type=Path, default=APP / 'personal-media')
    parser.add_argument('--database', type=Path, default=APP / 'library.sqlite3',
                        help='Where saved links and sources are stored (default: library.sqlite3 beside server.py).')
    parser.add_argument('--restore', type=Path, metavar='BACKUP_JSON',
                        help='Merge a backup made with Settings > Export into the library and exit.')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8091)
    parser.add_argument('--tls-cert', type=Path, help='Trusted HTTPS certificate with a matching hostname')
    parser.add_argument('--tls-key', type=Path, help='Private key for the HTTPS certificate')
    parser.add_argument('--import-feed', action='append', metavar='FILE_OR_HTTPS_URL',
                        help='Import an authorized private JSON feed and exit. Repeat for multiple feeds.')
    parser.add_argument('--catalog-page', action='append', metavar='HTTPS_URL',
                        help='Catalog a permitted private watch page. Repeat for up to 25 pages.')
    parser.add_argument('--include-page-media', action='store_true',
                        help='Include direct video URLs when the source permits external playback.')
    parser.add_argument('--discover-sitemap', action='append', metavar='HTTPS_URL',
                        help='Discover watch pages in a permitted sitemap. Repeat for multiple sources.')
    parser.add_argument('--watch-path', metavar='/WATCH/',
                        help='Limit sitemap discovery to this path prefix.')
    parser.add_argument('--discovery-limit', type=int, default=200,
                        help='Maximum discovered watch pages to inspect per run (1–200).')
    parser.add_argument('--portal-home', metavar='HTTPS_URL', help='Map a source homepage and its navigation sections.')
    parser.add_argument('--scan-workers', type=int, choices=(1, 2, 3), default=3,
                        help='Concurrent source scans on distinct hosts (default 3).')
    parser.add_argument('--scan-limit', type=int, default=25,
                        help='Maximum pages an automatic source checks per pass (1-200, default 25).')
    parser.add_argument('--allow-private-hosts', action='store_true',
                        help='Let importers and automatic sources contact hosts on private or loopback addresses.')
    return parser


parser = build_parser()
args = parser.parse_args([])  # defaults only; configure() replaces this with the real command line
tls = None
roots = [args.media.resolve(), args.private_media.resolve()]


def configure(argv=None):
    """Parse the command line and set the module's runtime state (HTTPS context, media folders)."""
    global args, tls, roots, database
    args = parser.parse_args(argv)
    database = args.database
    if (args.discover_sitemap or args.portal_home) and not (args.watch_path and args.watch_path.startswith('/')
                                         and args.watch_path.endswith('/') and '?' not in args.watch_path):
        parser.error('Sitemap discovery requires a path prefix such as --watch-path /watch/.')
    if not 1 <= args.discovery_limit <= 200:
        parser.error('--discovery-limit must be between 1 and 200.')
    if not 1 <= args.scan_limit <= 200:
        parser.error('--scan-limit must be between 1 and 200.')
    if len(args.catalog_page or []) > 25:
        parser.error('Supply at most 25 pages per catalog run.')
    if args.include_page_media and not (args.catalog_page or args.discover_sitemap or args.portal_home):
        parser.error('--include-page-media requires watch pages or sitemap discovery.')
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error('Supply both --tls-cert and --tls-key for HTTPS.')
    tls = None
    if args.tls_cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            tls.load_cert_chain(args.tls_cert, args.tls_key)
        except (OSError, ssl.SSLError) as error:
            parser.error(f'Unable to load HTTPS certificate and key: {error}')
    roots = [args.media.resolve(), args.private_media.resolve()]
    if any(a == b or a in b.parents for a, b in (roots, roots[::-1])):
        parser.error('Choose separate media folders that do not contain each other.')
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)


tmdb_token = os.getenv('TMDB_TOKEN')
ticket_secret = secrets.token_bytes(32)
database = APP / 'library.sqlite3'


@contextlib.contextmanager
def connect():
    """Open the library database, commit on success, and always close the connection."""
    db = sqlite3.connect(database, timeout=15)
    try:
        with db:
            yield db
    finally:
        db.close()


def init_database():
    """Create or upgrade the library tables. Existing rows are kept."""
    with connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS removed_explore_sources (name TEXT PRIMARY KEY)')
        db.execute('CREATE TABLE IF NOT EXISTS provider_shortcuts (provider TEXT PRIMARY KEY)')
        db.execute('BEGIN IMMEDIATE')
        legacy = 'adult' in {row[1] for row in db.execute('PRAGMA table_info(links)')}
        if legacy:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name in ('links', 'auto_sources', 'portal_sections', 'sitemap_visits', 'catalog_setup'):
                if name in tables:
                    db.execute(f'ALTER TABLE {name} RENAME TO legacy_{name}')
        db.execute('CREATE TABLE IF NOT EXISTS sitemap_visits (url TEXT PRIMARY KEY, checked REAL NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY, title TEXT, provider TEXT, url TEXT, private_library INTEGER, free INTEGER, preview TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS portal_sections (home TEXT, section TEXT, label TEXT, url TEXT, PRIMARY KEY(home,section,url))')
        db.execute("CREATE TABLE IF NOT EXISTS auto_sources (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE NOT NULL, prefix TEXT NOT NULL, next_run REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'Queued')")
        if 'listing_cursor' not in {row[1] for row in db.execute('PRAGMA table_info(auto_sources)')}:
            db.execute('ALTER TABLE auto_sources ADD COLUMN listing_cursor TEXT')
            db.execute('ALTER TABLE auto_sources ADD COLUMN listing_offset INTEGER NOT NULL DEFAULT 0')
        if 'failures' not in {row[1] for row in db.execute('PRAGMA table_info(auto_sources)')}:
            db.execute('ALTER TABLE auto_sources ADD COLUMN failures INTEGER NOT NULL DEFAULT 0')
        columns = {row[1] for row in db.execute('PRAGMA table_info(links)')}
        for name in ('preview', 'overview', 'duration', 'embed', 'poster'):
            if name not in columns:
                db.execute(f'ALTER TABLE links ADD COLUMN {name} TEXT')
        if 'verified_video' not in columns:
            db.execute('ALTER TABLE links ADD COLUMN verified_video INTEGER NOT NULL DEFAULT 0')
        if 'added' not in columns:
            db.execute('ALTER TABLE links ADD COLUMN added REAL')
        db.execute('CREATE INDEX IF NOT EXISTS links_lookup ON links (private_library, provider, url)')
        db.execute('CREATE INDEX IF NOT EXISTS links_by_url ON links (private_library, url)')
        if legacy:
            previous = {row[1] for row in db.execute('PRAGMA table_info(legacy_links)')}
            shared = [row[1] for row in db.execute('PRAGMA table_info(links)') if row[1] in previous]
            fields = ','.join(shared)
            db.execute(f'INSERT INTO links ({fields},private_library) '
                       f'SELECT {fields},0 FROM legacy_links WHERE adult=0')


def link_url_ok(value):
    """A saved title link: http or https, a host, no embedded credentials, no whitespace or control characters."""
    if not isinstance(value, str) or len(value) > 2000 or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in ('http', 'https') and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def public_https_url(value):
    if not isinstance(value, str) or len(value) > 2000 or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme == 'https' and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def address_is_public(address):
    """True for a globally routable IP address (IPv4-mapped IPv6 addresses are judged as IPv4)."""
    ip = ipaddress.ip_address(str(address).split('%')[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def require_public_host(url):
    """Refuse to fetch hosts that resolve to private, loopback or link-local addresses."""
    if args.allow_private_hosts:
        return
    host = urlsplit(url).hostname or ''
    try:
        found = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        raise ValueError('Host could not be resolved.') from None
    for info in found:
        if not address_is_public(info[4][0]):
            raise ValueError('Host is not publicly routable.')


class GuardedHTTPSConnection(http.client.HTTPSConnection):
    """Checks the address actually connected to, which closes the gap a DNS-rebinding host could
    use between require_public_host() resolving a name and the request resolving it again."""

    def connect(self):
        super().connect()
        if not args.allow_private_hosts and not address_is_public(self.sock.getpeername()[0]):
            self.sock.close()
            raise ValueError('Host is not publicly routable.')


class GuardedHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(GuardedHTTPSConnection, req, context=self._context)


def crawl_opener(*handlers):
    """An opener for requests to sites we crawl, with the connect-time address check built in."""
    return build_opener(GuardedHTTPSHandler(), *handlers)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def thumbnail_url(value, source):
    for candidate in value if isinstance(value, list) else [value]:
        if isinstance(candidate, dict):
            candidate = candidate.get('contentUrl') or candidate.get('url')
        if isinstance(candidate, str) and candidate.strip():
            try:
                resolved = urljoin(source, candidate.strip())
            except ValueError:
                continue
            if public_https_url(resolved):
                return resolved
    return None


def read_feed(source):
    limit = 1024 * 1024
    if public_https_url(source):
        require_public_host(source)
        request = Request(source, headers={'Accept': 'application/json'})
        with crawl_opener(NoRedirect()).open(request, timeout=10) as response:
            raw = response.read(limit + 1)
    else:
        with Path(source).open('rb') as file:
            raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Feed exceeds the 1 MiB limit.')
    feed = json.loads(raw)
    if not isinstance(feed, list) or len(feed) > 1000:
        raise ValueError('Expected a JSON array with at most 1,000 entries.')
    entries = []
    for number, entry in enumerate(feed, 1):
        if not isinstance(entry, dict):
            raise ValueError(f'Entry {number} must be an object.')
        title, provider = entry.get('title'), entry.get('provider')
        url, preview = entry.get('url'), entry.get('preview')
        free = entry.get('free', False)
        if (not isinstance(title, str) or not title.strip() or len(title) > 200
                or not isinstance(provider, str) or not provider.strip() or len(provider) > 100
                or not public_https_url(url) or (preview is not None and not public_https_url(preview))
                or type(free) is not bool):
            raise ValueError(f'Entry {number} has an invalid title, provider, HTTPS URL, preview, or free flag.')
        entries.append((title.strip(), provider.strip(), url, free, preview, None, None, None,
                        thumbnail_url(entry.get('thumbnailUrl') or entry.get('thumbnail'), url)))
    return entries


class VideoMetadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts = []
        self.poster = None
        self.block = None
        self.social = {}
        self.frames = []
        self.files = []
        self.page_title = None
        self.title_text = None

    def handle_starttag(self, tag, attrs):
        if tag in ('video', 'source') and len(self.files) < 50:
            values = dict(attrs)
            if isinstance(values.get('src'), str) and values['src'].strip():
                self.files.append(values['src'].strip())
            if tag == 'video' and not self.poster and isinstance(values.get('poster'), str):
                self.poster = values['poster']
        if tag in ('iframe', 'embed') and len(self.frames) < 100:
            values = dict(attrs)
            source = values.get('src') or values.get('data-src')
            if isinstance(source, str) and source.strip():
                self.frames.append((source.strip(), values.get('title') or ''))
        if tag == 'title' and self.page_title is None:
            self.title_text = []
        if tag == 'meta':
            values = dict(attrs)
            key = values.get('property') or values.get('name')
            if key and key.startswith(('og:', 'twitter:player')) and isinstance(values.get('content'), str):
                self.social.setdefault(key, values['content'])
            if (values.get('property') or values.get('name')) in ('og:image', 'twitter:image') and not self.poster:
                self.poster = values.get('content')
        if tag == 'script' and dict(attrs).get('type') == 'application/ld+json':
            self.block = []

    def handle_data(self, data):
        if self.block is not None:
            self.block.append(data)
        if self.title_text is not None:
            self.title_text.append(data)

    def handle_endtag(self, tag):
        if tag == 'title' and self.title_text is not None:
            self.page_title = ' '.join(''.join(self.title_text).split())[:200] or None
            self.title_text = None
        if tag == 'script' and self.block is not None:
            self.scripts.append(''.join(self.block))
            self.block = None


def video_objects(markup, limit=5000):
    """Every schema.org VideoObject in a page's JSON-LD (lists and nested graphs included), in order."""
    seen = 0
    for block in markup.scripts:
        try:
            data = json.loads(block)
        except (ValueError, RecursionError):
            continue
        pending = [data]
        while pending and seen < limit:
            item = pending.pop()
            seen += 1
            if isinstance(item, list):
                pending.extend(reversed(item))
                continue
            if not isinstance(item, dict):
                continue
            kind = item.get('@type')
            if kind == 'VideoObject' or isinstance(kind, list) and 'VideoObject' in kind:
                yield item
            for key in reversed(('@graph', 'mainEntity', 'itemListElement', 'item', 'hasPart', 'video')):
                if key in item:
                    pending.append(item[key])


def video_entry(item, page_url, link_url, include_media, poster_fallback=None):
    title = item.get('name')
    if not isinstance(title, str) or not title.strip():
        return None
    description, duration = item.get('description'), item.get('duration')
    preview = None
    media = item.get('contentUrl')
    if include_media and isinstance(media, str):
        resolved = urljoin(page_url, media)
        if public_https_url(resolved):
            parsed = urlsplit(resolved)
            if not parsed.query and not parsed.fragment and Path(parsed.path).suffix.lower() in {'.mp4', '.webm', '.m4v'}:
                preview = resolved
    embed = item.get('embedUrl')
    embed = urljoin(page_url, embed) if include_media and isinstance(embed, str) else None
    if embed and public_https_url(embed):
        # A supported service's player is always usable; any other embed must be on the page's own origin.
        embed = official_embed(embed) or (
            embed if urlsplit(embed).netloc.lower() == urlsplit(page_url).netloc.lower() else None)
    else:
        embed = None
    return (title.strip()[:200], urlsplit(link_url).hostname[:100], link_url,
            item.get('isAccessibleForFree') is True, preview,
            description.strip()[:2000] if isinstance(description, str) else None,
            duration.strip()[:32] if isinstance(duration, str) else None, embed,
            thumbnail_url(item.get('thumbnailUrl'), page_url) or poster_fallback)


def page_entries(markup, source, include_media, limit=50):
    """All videos a page describes. A video with its own same-site URL gets that link; one without
    shares the page URL, and only the first such video is kept because they could not be told apart."""
    items = list(video_objects(markup))
    poster = thumbnail_url(markup.poster, source) if len(items) == 1 else None
    entries, used = [], set()
    for item in items:
        if len(entries) >= limit:
            break
        target = source
        own = item.get('url')
        if isinstance(own, str):
            try:
                resolved = urljoin(source, own).partition('#')[0]
            except ValueError:
                resolved = ''
            if public_https_url(resolved) and site_key(resolved) == site_key(source):
                target = resolved
        if target in used:
            continue
        entry = video_entry(item, source, target, include_media, poster)
        if entry:
            entries.append(entry)
            used.add(target)
    return entries


def page_entry(document, source, include_media, markup=None):
    """The first video a page describes (JSON-LD, then Open Graph), or None."""
    if markup is None:
        markup = VideoMetadata()
        markup.feed(document)
    found = page_entries(markup, source, include_media, limit=1)
    return found[0] if found else social_entry(markup, source, include_media)


def social_entry(markup, source, include_media):
    """Fallback for pages that publish Open Graph or Twitter player tags instead of JSON-LD."""
    tags = markup.social
    title = tags.get('og:title')
    kind = tags.get('og:type', '')
    candidates = [tags[key] for key in ('og:video:secure_url', 'og:video:url', 'og:video', 'twitter:player')
                  if tags.get(key)]
    if not (isinstance(title, str) and title.strip() and (kind.startswith('video') or candidates)):
        return None
    preview = embed = None
    if include_media:
        for candidate in candidates:
            resolved = urljoin(source, candidate)
            if not public_https_url(resolved):
                continue
            parsed = urlsplit(resolved)
            if (preview is None and not parsed.query and not parsed.fragment
                    and Path(parsed.path).suffix.lower() in {'.mp4', '.webm', '.m4v'}):
                preview = resolved
            embed = embed or official_embed(resolved)
    description = tags.get('og:description')
    return (title.strip()[:200], urlsplit(source).hostname[:100], source, False, preview,
            description.strip()[:2000] if description else None, None, embed,
            thumbnail_url(tags.get('og:image'), source))


def site_key(url):
    """Host and port with a leading 'www.' ignored, so example.com and www.example.com match."""
    netloc = urlsplit(url).netloc.lower()
    return netloc[4:] if netloc.startswith('www.') else netloc


class PageRedirect(HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_https_url(newurl) or site_key(newurl) != site_key(req.full_url):
            return None
        require_public_host(newurl)
        if req.headers.get('Accept') in ('text/html', 'application/xml,text/xml') and not robots_allows(newurl):
            raise ValueError('Blocked by robots.txt.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


robots_cache = {}
robots_failures = {}
ROBOTS_FAILURE_PAUSE = 300
CRAWLER_AGENT = 'Molecule/1.0'


def robots_policy(url):
    """Read the origin's current crawl rules and sitemap declarations.

    A robots.txt that cannot be read is remembered for a few minutes, so a failing site is not
    asked again for every page of a scan. Such a site is skipped, never crawled without its rules."""
    from vendor.protego import Protego
    parts = urlsplit(url)
    origin = f'{parts.scheme}://{parts.netloc}'
    now = time.monotonic()
    cached = robots_cache.get(origin)
    if cached and now < cached[0]:
        return cached[1]
    failed = robots_failures.get(origin)
    if failed and now < failed[0]:
        raise failed[1]
    require_public_host(url)
    request = Request(origin + '/robots.txt', headers={'User-Agent': CRAWLER_AGENT, 'Accept': 'text/plain'})
    try:
        with crawl_opener(PageRedirect()).open(request, timeout=10) as response:
            document = response.read(512 * 1024).decode('utf-8-sig', errors='replace')
    except HTTPError as error:
        if error.code not in (404, 410):
            robots_failures[origin] = (now + ROBOTS_FAILURE_PAUSE, error)
            raise
        document = ''
    except (OSError, ValueError) as error:
        robots_failures[origin] = (now + ROBOTS_FAILURE_PAUSE, error)
        raise
    policy = Protego.parse(document)
    robots_cache[origin] = (now + 3600, policy)
    robots_failures.pop(origin, None)
    return policy


def robots_allows(url):
    return robots_policy(url).can_fetch(url, 'Molecule')


MIN_CRAWL_DELAY = 0.5      # seconds between requests to one site, whatever robots.txt says
MAX_CRAWL_DELAY = 10.0     # a larger Crawl-delay is honoured up to this, so one scan cannot stall for minutes
host_clock = {}
host_clock_lock = threading.Lock()


def crawl_delay(url):
    """Seconds to leave between requests to this site: its robots.txt Crawl-delay, within our limits."""
    try:
        requested = robots_policy(url).crawl_delay('Molecule')
    except (OSError, ValueError):
        requested = None
    try:
        requested = float(requested or 0)
    except (TypeError, ValueError):
        requested = 0.0
    return min(MAX_CRAWL_DELAY, max(MIN_CRAWL_DELAY, requested))


def polite_pause(url):
    """Wait until it is polite to make the next request to this site. Safe to call from several scan
    threads: each caller reserves the next free slot for the host."""
    delay = crawl_delay(url)
    key = site_key(url)
    with host_clock_lock:
        now = time.monotonic()
        start = max(now, host_clock.get(key, 0.0))
        host_clock[key] = start + delay
    if start > now:
        time.sleep(start - now)


def robots_sitemaps(url):
    return [address for address in robots_policy(url).sitemaps
            if public_https_url(address) and site_key(address) == site_key(url)][:3]


def section_failure(error):
    if isinstance(error, HTTPError):
        if error.code in (301, 302, 303, 307, 308):
            return f'HTTP {error.code}, redirected to a different site or an insecure address (not followed)'
        return f'HTTP {error.code}'
    if isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError):
        return 'request timed out'
    if isinstance(error, ET.ParseError):
        return 'sitemap XML could not be read'
    if isinstance(error, ValueError):
        if isinstance(error, ScanFailed):
            return str(error).rstrip('.')
        if str(error) in ('Response is not an HTML page.', 'Page exceeds the 4 MiB limit.', 'Document exceeds the size limit.',
                          'Host is not publicly routable.', 'Host could not be resolved.',
                          'Blocked by robots.txt.'):
            return str(error).rstrip('.')
        return 'invalid URL or page markup'
    return 'network connection failed'


class AgeVerificationRequired(Exception):
    pass


def has_verification_prompt(document):
    for heading in re.findall(r'<(?:title|h1)\b[^>]*>(.*?)</(?:title|h1)>', document, re.I | re.S):
        text = ' '.join(re.sub(r'<[^>]+>', ' ', heading).split())
        if re.search(r'^(?:age verification(?: required)?|verify your age|confirm your age)(?:$|[.!? |:–—-])', text, re.I):
            return True
    return False


def read_page(source):
    if not public_https_url(source):
        raise ValueError('Expected an HTTPS watch page without embedded credentials.')
    require_public_host(source)
    if not robots_allows(source):
        raise ValueError('Blocked by robots.txt.')
    polite_pause(source)
    request = Request(source, headers={'Accept': 'text/html', 'User-Agent': CRAWLER_AGENT})
    with crawl_opener(PageRedirect()).open(request, timeout=10) as response:
        if response.headers.get_content_type() not in ('text/html', 'application/xhtml+xml'):
            raise ValueError('Response is not an HTML page.')
        limit = 4 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Page exceeds the 4 MiB limit.')
        try:
            encoding = response.headers.get_content_charset() or 'utf-8'
            document = raw.decode(encoding, errors='replace')
        except LookupError:
            document = raw.decode('utf-8', errors='replace')
        if has_verification_prompt(document):
            raise AgeVerificationRequired()
        return response.geturl(), document


def embedded_entries(markup, source, limit=20):
    """Videos a page embeds from supported services, as entries that play through each official embed."""
    found = {}
    for raw, label in markup.frames:
        try:
            known = canonical_video(urljoin(source, raw))
        except ValueError:
            continue
        if known and known[1] not in found:
            found[known[1]] = (known[0], ' '.join(label.split()))
        if len(found) >= limit:
            break
    base = markup.page_title or f'Video from {urlsplit(source).hostname}'
    entries = []
    for number, (url, (service, label)) in enumerate(found.items(), 1):
        title = label or (base if len(found) == 1 else f'{base} (video {number})')
        entries.append((title[:200], service, url, False, None, None, None, None, None))
    return entries


def direct_files(markup, source):
    """Direct HTTPS video files named by the page's <video> and <source> tags."""
    found = []
    for raw in markup.files:
        try:
            resolved = urljoin(source, raw)
        except ValueError:
            continue
        if public_https_url(resolved):
            parsed = urlsplit(resolved)
            if not parsed.query and not parsed.fragment and Path(parsed.path).suffix.lower() in {'.mp4', '.webm', '.m4v'}:
                found.append(resolved)
    return list(dict.fromkeys(found))[:10]


def catalog_page(source, include_media):
    """Return the catalog entries found on a page: the videos it describes, its own player or
    video file, or the supported players it embeds."""
    final_url, document = read_page(source)
    markup = VideoMetadata()
    markup.feed(document)
    entries = page_entries(markup, final_url, include_media)
    if not entries:
        fallback = social_entry(markup, final_url, include_media)
        entries = [fallback] if fallback else []
    files = direct_files(markup, final_url) if include_media else []
    frame = None
    if include_media:
        frame = next((found for raw, _ in markup.frames
                      if (found := official_embed(urljoin(final_url, raw)))), None)
    if len(entries) == 1 and entries[0][2] == final_url:
        entry = entries[0]
        if files and not entry[4]:
            entry = (*entry[:4], files[0], *entry[5:])
        if frame and not entry[7]:
            entry = (*entry[:7], frame, *entry[8:])
        entries = [entry]
    if not entries:
        entries = embedded_entries(markup, final_url)
    if not entries and files:
        title = markup.social.get('og:title') or markup.page_title
        if title:
            entries = [(title.strip()[:200], urlsplit(final_url).hostname[:100], final_url, False, files[0],
                        (markup.social.get('og:description') or '').strip()[:2000] or None, None, None,
                        thumbnail_url(markup.poster, final_url))]
    if final_url != source:
        # Navigation sections refer to the originally discovered watch URL.
        entries = [(*entry[:2], source, *entry[3:]) if entry[2] == final_url else entry for entry in entries]
    return entries


class PageLinks(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.source = source
        self.menu = {}
        self.urls = {}
        self.in_nav = 0
        self.href = None
        self.label = []
        self.next = None
        self.feeds = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'nav':
            self.in_nav += 1
        if tag in ('a', 'link') and self.next is None and 'next' in (values.get('rel') or '').lower().split():
            following = values.get('href')
            if following:
                url = urljoin(self.source, following).partition('#')[0]
                if public_https_url(url) and site_key(url) == site_key(self.source):
                    self.next = url
        if tag == 'link' and 'alternate' in (values.get('rel') or '').lower().split() and len(self.feeds) < 5 \
                and (values.get('type') or '').lower() in ('application/rss+xml', 'application/atom+xml') and values.get('href'):
            advertised = urljoin(self.source, values['href']).partition('#')[0]
            if public_https_url(advertised) and advertised not in self.feeds:
                self.feeds.append(advertised)
        if tag == 'a':
            self.href = None
            self.label = []
            target = values.get('href')
            if target:
                url = urljoin(self.source, target).partition('#')[0]
                if public_https_url(url) and site_key(url) == site_key(self.source):
                    self.href = url
                    self.urls[url] = None
                    if values.get('aria-label'):
                        self.label.append(values['aria-label'])

    def handle_data(self, data):
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == 'nav':
            self.in_nav = max(0, self.in_nav - 1)
        if tag == 'a':
            label = ' '.join(' '.join(self.label).split())
            if self.in_nav and self.href and label:
                self.menu[self.href] = label[:100]
            self.href = None


def watch_candidate(url, prefix):
    parsed = urlsplit(url)
    return parsed.path.startswith(prefix)


def read_listing(url, pages=3):
    """Read a listing page and follow its rel="next" links on the same site, up to `pages` pages in all."""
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
        try:
            final_url, document = read_page(following)
        except (OSError, ValueError):
            break
        page.source = final_url
        page.feed(document)
    return page


def map_portal(home, prefix, warnings=None, feeds=None):
    page = read_listing(home)
    if feeds is not None:
        feeds.extend(page.feeds)
    sections = [(home, 'Home', page)]
    for url, label in list(page.menu.items())[:12]:
        if url == home or (prefix != '/' and urlsplit(url).path.startswith(prefix)):
            continue
        try:
            sections.append((url, label, read_listing(url)))
        except (OSError, ValueError) as error:
            detail = f'{label} ({section_failure(error)})'
            print(f'Skipped section {detail}.')
            if warnings is not None:
                warnings.append(detail)
    return store_sections(home, prefix, sections)


def store_sections(home, prefix, sections):
    candidates = {}
    with connect() as db:
        for section_url, label, section in sections:
            titles = [url for url in section.urls if watch_candidate(url, prefix)]
            db.execute('DELETE FROM portal_sections WHERE home=? AND section=?', (home, section_url))
            db.executemany('INSERT INTO portal_sections VALUES (?,?,?,?)',
                           ((home, section_url, label, url) for url in titles))
            candidates.update(dict.fromkeys(titles))
    return candidates


def discover_sitemap(source, prefix):
    if not public_https_url(source):
        raise ValueError('Expected an HTTPS sitemap URL.')
    require_public_host(source)
    authority = site_key(source)
    pending = [source]
    seen = set()
    pages = {}
    opener = crawl_opener(NoRedirect())
    while pending and len(seen) < 8:
        sitemap = pending.pop()
        if sitemap in seen:
            continue
        seen.add(sitemap)
        polite_pause(sitemap)
        limit = 2 * 1024 * 1024
        request = Request(sitemap, headers={'Accept': 'application/xml,text/xml', 'User-Agent': CRAWLER_AGENT})
        with opener.open(request, timeout=10) as response:
            raw = response.read(limit + 1)
        if raw[:2] == b'\x1f\x8b':
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as packed:
                    raw = packed.read(limit + 1)
            except (OSError, EOFError):
                raise ValueError('Sitemap could not be decompressed.') from None
        if len(raw) > limit or b'<!DOCTYPE' in raw.upper().replace(b'\x00', b''):
            raise ValueError('Sitemap exceeds the size limit or contains a document type.')
        root = ET.fromstring(raw)
        kind = root.tag.rsplit('}', 1)[-1]
        if kind not in {'sitemapindex', 'urlset'}:
            raise ValueError('Expected a sitemap index or URL set.')
        for entry in root.findall('./*'):
            node = entry.find('{*}loc')
            if node is None:
                continue
            address = (node.text or '').strip()
            if not public_https_url(address):
                continue
            parsed = urlsplit(address)
            if site_key(address) != authority or parsed.fragment:
                continue
            if kind == 'sitemapindex':
                pending.append(address)
            elif watch_candidate(address, prefix):
                pages[address] = (entry.findtext('{*}lastmod') or '').strip()[:40]
    return pages


RECHECK_AFTER = 30 * 86400   # an unchanged page is still looked at again after this long (refreshes artwork)


def sitemap_time(stamp):
    """A sitemap <lastmod> value as epoch seconds, or None when it is missing or unreadable."""
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        when = datetime.fromisoformat(stamp.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def next_discovery_pages(pages, limit, now=None):
    """Pick the pages to check next: never-visited first, newest first, then the longest-unvisited.

    A page the sitemap says has not changed since our last visit is left alone until RECHECK_AFTER has
    passed, so a large site settles instead of being fetched again on every pass."""
    now = time.time() if now is None else now
    with connect() as db:
        visited = dict(db.execute('SELECT url, checked FROM sitemap_visits'))
    stamps = pages if isinstance(pages, dict) else {}

    def unchanged(url):
        seen, changed = visited.get(url), sitemap_time(stamps.get(url))
        return bool(seen) and changed is not None and changed <= seen and now - seen < RECHECK_AFTER

    ordered = sorted((url for url in pages if not unchanged(url)), key=lambda url: stamps.get(url) or '', reverse=True)
    ordered.sort(key=lambda url: visited.get(url, 0))
    return ordered[:limit]


BACKUP_LINK_FIELDS = ('title', 'provider', 'url', 'free', 'preview', 'overview', 'duration', 'embed', 'poster',
                      'verified_video', 'added')
MAX_BACKUP_BYTES = 8 * 1024 * 1024


def backup_document(private_library):
    """Everything saved in one library as JSON: links, and the sources (private) or shortcuts (public).
    Local media files stay where they are and are not part of the backup."""
    with connect() as db:
        db.row_factory = sqlite3.Row
        links = [{name: (bool(row[name]) if name in ('free', 'verified_video') else row[name]) for name in BACKUP_LINK_FIELDS}
                 for row in db.execute('SELECT * FROM links WHERE private_library=? ORDER BY id', (private_library,))]
        sources = ([{'url': row['url'], 'prefix': row['prefix']} for row in db.execute('SELECT url,prefix FROM auto_sources ORDER BY id')]
                   if private_library else [])
        shortcuts = [] if private_library else [row[0] for row in db.execute('SELECT provider FROM provider_shortcuts ORDER BY provider')]
    return {'format': 'molecule-backup', 'version': 1, 'library': 'private' if private_library else 'public',
            'exported_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'links': links, 'sources': sources, 'shortcuts': shortcuts}


def read_backup(path):
    """Load and validate a backup file. Raises ValueError with a readable message; nothing is stored here."""
    with Path(path).open('rb') as file:
        raw = file.read(MAX_BACKUP_BYTES + 1)
    if len(raw) > MAX_BACKUP_BYTES:
        raise ValueError('Backup exceeds the 8 MiB limit.')
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise ValueError('The backup is not valid JSON.') from error
    if (not isinstance(document, dict) or document.get('format') != 'molecule-backup' or document.get('version') != 1
            or document.get('library') not in ('public', 'private')):
        raise ValueError('This is not a Molecule backup (format, version 1, library public or private).')
    links, sources, shortcuts = document.get('links', []), document.get('sources', []), document.get('shortcuts', [])
    if not all(isinstance(x, list) for x in (links, sources, shortcuts)) or len(links) > 20000 or len(sources) > 200:
        raise ValueError('The backup lists are malformed or too long.')
    clean_links = []
    for number, link in enumerate(links, 1):
        if not isinstance(link, dict):
            raise ValueError(f'Link {number} must be an object.')
        title, provider, url = link.get('title'), link.get('provider'), link.get('url')
        if (not isinstance(title, str) or not title.strip() or len(title) > 200 or not isinstance(provider, str)
                or not provider.strip() or len(provider) > 100 or not link_url_ok(url)):
            raise ValueError(f'Link {number} has an invalid title, provider or address.')
        media = {name: link.get(name) if public_https_url(link.get(name)) else None for name in ('preview', 'embed', 'poster')}
        text = {name: value.strip()[:limit] if isinstance(value := link.get(name), str) and value.strip() else None
                for name, limit in (('overview', 2000), ('duration', 32))}
        added = link.get('added')
        clean_links.append((title.strip(), provider.strip(), url, link.get('free') is True, media['preview'], text['overview'],
                            text['duration'], media['embed'], media['poster'], link.get('verified_video') is True,
                            float(added) if isinstance(added, (int, float)) and not isinstance(added, bool) else time.time()))
    clean_sources = []
    for number, source in enumerate(sources, 1):
        prefix = source.get('prefix', '/') if isinstance(source, dict) else None
        if not isinstance(source, dict) or not public_https_url(source.get('url')) or not isinstance(prefix, str) \
                or not prefix.startswith('/') or len(prefix) > 500:
            raise ValueError(f'Source {number} has an invalid address or path.')
        clean_sources.append((source['url'], prefix))
    unknown = [name for name in shortcuts if name not in PROVIDERS]
    if unknown:
        raise ValueError(f'Unknown streaming service in the backup: {unknown[0]!r}.')
    return document['library'] == 'private', clean_links, clean_sources, list(dict.fromkeys(shortcuts))


def restore_backup(private_library, links, sources, shortcuts):
    """Merge a validated backup into the database: existing links with the same address are updated, nothing is deleted."""
    added = updated = 0
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for title, provider, url, free, preview, overview, duration, embed, poster, verified, stamp in links:
            existing = db.execute('SELECT id FROM links WHERE private_library=? AND url=? ORDER BY id LIMIT 1',
                                  (private_library, url)).fetchone()
            if existing:
                db.execute('UPDATE links SET title=?,provider=?,free=?,preview=COALESCE(?,preview),overview=COALESCE(?,overview),'
                           'duration=COALESCE(?,duration),embed=COALESCE(?,embed),poster=COALESCE(?,poster),'
                           'verified_video=MAX(verified_video,?) WHERE id=?',
                           (title, provider, free, preview, overview, duration, embed, poster, verified, existing[0]))
                updated += 1
            else:
                db.execute('INSERT INTO links (title,provider,url,private_library,free,preview,overview,duration,embed,poster,added,'
                           'verified_video) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           (title, provider, url, private_library, free, preview, overview, duration, embed, poster, stamp, verified))
                added += 1
        if private_library:
            db.executemany('INSERT INTO auto_sources(url,prefix) VALUES (?,?) ON CONFLICT(url) DO NOTHING', sources)
        else:
            db.executemany('INSERT OR IGNORE INTO provider_shortcuts VALUES (?)', [(name,) for name in shortcuts])
    if private_library:
        unhide_sources(*(link[1] for link in links))       # restoring is deliberate: do not leave the titles hidden
    return added, updated, len(sources), len(shortcuts)


# ------------------------------------------------------------------------ feeds and the Internet Archive
XML_ACCEPT = 'application/xml,text/xml'      # the value PageRedirect re-checks robots.txt for on every redirect hop
MEDIA_NS = '{http://search.yahoo.com/mrss/}'
ATOM_NS = '{http://www.w3.org/2005/Atom}'
ITUNES_NS = '{http://www.itunes.com/dtds/podcast-1.0.dtd}'
YOUTUBE_NS = '{http://www.youtube.com/xml/schemas/2015}'
FEED_PATH = re.compile(r'(?:\.(?:rss|atom)|/(?:feed|rss|atom)(?:\.xml)?|/feeds?/[\w.-]+\.xml|\.xml)/?$', re.I)
MAX_FEED_ITEMS = 200


def read_document(source, accept, limit=2 * 1024 * 1024):
    """Fetch a non-HTML document (a feed, an API answer) under the same rules as a page: public hosts only,
    robots.txt, pacing, same-site redirects. Returns (final URL, content type, bytes)."""
    if not public_https_url(source):
        raise ValueError('Expected an HTTPS address without embedded credentials.')
    require_public_host(source)
    if not robots_allows(source):
        raise ValueError('Blocked by robots.txt.')
    polite_pause(source)
    request = Request(source, headers={'Accept': accept, 'User-Agent': CRAWLER_AGENT})
    with crawl_opener(PageRedirect()).open(request, timeout=10) as response:
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Document exceeds the size limit.')
        return response.geturl(), response.headers.get_content_type(), raw


def parse_xml(raw):
    """Parse feed XML. A document type declaration is refused outright (entity-expansion attacks)."""
    if b'<!DOCTYPE' in raw.upper().replace(b'\x00', b''):
        raise ScanFailed('The feed contains a document type declaration, which is not allowed.')
    try:
        return ET.fromstring(raw)
    except ET.ParseError as error:
        raise ScanFailed('The feed could not be read (it is not valid XML).') from error


def plain_text(value, limit):
    """Feed descriptions are often HTML: drop the tags, decode entities, collapse whitespace."""
    if not isinstance(value, str):
        return None
    text = ' '.join(unescape(re.sub(r'<[^>]*>', ' ', value)).split())
    return text[:limit] or None


def seconds_text(value):
    """A podcast or media duration ('3725', '1:02:05', '62:05') as h:mm:ss or m:ss, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if re.fullmatch(r'\d{1,2}:\d{2}(?::\d{2})?', value):
        parts = [int(x) for x in value.split(':')]
        total = parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else parts[0] * 60 + parts[1]
    elif re.fullmatch(r'\d{1,6}(?:\.\d+)?', value):
        total = int(float(value))
    else:
        return None
    hours, rest = divmod(total, 3600)
    return (f'{hours}:{rest // 60:02d}:{rest % 60:02d}' if hours else f'{rest // 60}:{rest % 60:02d}') if total > 0 else None


def media_address(url, kind=''):
    """An https media file address the browser player can use, or None."""
    if not public_https_url(url):
        return None
    suffix = Path(urlsplit(url).path).suffix.lower()
    return url if suffix in PLAYABLE_URL_FORMATS or (kind.startswith(('video/', 'audio/')) and not suffix) else None


def feed_item(item, base):
    """One feed item as a catalog entry (title, provider, url, free, preview, overview, duration, embed, poster), or None."""
    title = plain_text(item.findtext('title') or item.findtext(f'{ATOM_NS}title') or item.findtext(f'{MEDIA_NS}title'), 200)
    link = (item.findtext('link') or '').strip()
    for node in item.findall(f'{ATOM_NS}link'):
        if node.get('rel') in (None, 'alternate') and node.get('href'):
            link = node.get('href').strip()
            break
    video_id = item.findtext(f'{YOUTUBE_NS}videoId')
    if video_id and re.fullmatch(r'[\w-]{11}', video_id):
        link = f'https://www.youtube.com/watch?v={video_id}'
    groups = [item, *item.findall(f'{MEDIA_NS}group')]
    candidates = []
    for node in item.findall('enclosure'):
        candidates.append((node.get('url') or '', node.get('type') or ''))
    for group in groups:
        for node in group.findall(f'{MEDIA_NS}content'):
            candidates.append((node.get('url') or '', node.get('type') or node.get('medium') or ''))
    preview = next((found for found in (media_address(url.strip(), kind) for url, kind in candidates) if found), None)
    poster = None
    for group in groups:
        for node in group.findall(f'{MEDIA_NS}thumbnail') + group.findall(f'{ITUNES_NS}image'):
            candidate = urljoin(base, (node.get('url') or node.get('href') or '').strip())
            if public_https_url(candidate):
                poster = candidate
                break
    description = plain_text(item.findtext('description') or item.findtext(f'{ATOM_NS}summary')
                             or item.findtext(f'{ATOM_NS}content') or item.findtext(f'{MEDIA_NS}description')
                             or next((g.findtext(f'{MEDIA_NS}description') for g in groups[1:] if g.findtext(f'{MEDIA_NS}description')), None), 2000)
    duration = seconds_text(item.findtext(f'{ITUNES_NS}duration')) or next(
        (seconds_text(node.get('duration')) for node in item.iter(f'{MEDIA_NS}content') if node.get('duration')), None)
    address = urljoin(base, link) if link else ''
    if not public_https_url(address):
        address = preview or ''
    if not title or not public_https_url(address):
        return None
    embed = official_embed(address)
    return (title, urlsplit(address).hostname[:100], address, False, preview, description, duration, embed, poster)


def feed_entries(root, base):
    """All usable items of an RSS 2.0, RSS 1.0 or Atom feed (de-duplicated by address, at most MAX_FEED_ITEMS)."""
    kind = root.tag.rsplit('}', 1)[-1]
    if kind == 'rss':
        items = root.findall('./channel/item')
    elif kind == 'feed':
        items = root.findall(f'{ATOM_NS}entry')
    elif kind == 'RDF':
        items = [node for node in root if node.tag.rsplit('}', 1)[-1] == 'item']
    else:
        raise ScanFailed('That address is not an RSS or Atom feed.')
    entries = {}
    for item in items:
        entry = feed_item(item, base) if kind != 'RDF' else feed_item(_strip_namespaces(item), base)
        if entry:
            entries.setdefault(entry[2], entry)
        if len(entries) >= MAX_FEED_ITEMS:
            break
    return list(entries.values())


def _strip_namespaces(node):
    """RSS 1.0 puts its elements in the RDF namespace; give them plain names so feed_item can read them."""
    for element in node.iter():
        if isinstance(element.tag, str) and element.tag.startswith('{') and not element.tag.startswith(
                (MEDIA_NS, ATOM_NS, ITUNES_NS, YOUTUBE_NS)):
            element.tag = element.tag.rsplit('}', 1)[-1]
    return node


def feed_source_url(home):
    """The feed address when this source is a known kind of feed (a YouTube channel or playlist, or an address
    that looks like a feed), otherwise None."""
    parts = urlsplit(home)
    host = site_key(home)
    query = parse_qs(parts.query)
    if host in ('youtube.com', 'm.youtube.com'):
        playlist = (query.get('list') or [''])[0]
        channel = re.fullmatch(r'/channel/(UC[\w-]{22})/?', parts.path)
        if parts.path == '/feeds/videos.xml':
            return home
        if parts.path == '/playlist' and re.fullmatch(r'[\w-]{10,64}', playlist):
            return 'https://www.youtube.com/feeds/videos.xml?playlist_id=' + playlist
        if channel:
            return 'https://www.youtube.com/feeds/videos.xml?channel_id=' + channel[1]
        return None
    return home if FEED_PATH.search(parts.path) and 'sitemap' not in parts.path.lower() else None


def sync_feed(feed_url):
    final, _, raw = read_document(feed_url, XML_ACCEPT)
    entries = feed_entries(parse_xml(raw), final)
    if not entries:
        raise ScanFailed('The feed has no items with a title and a link.')
    return f'Feed scan found or refreshed {store_catalog(entries, verified=True)} items.'


ARCHIVE_ID = re.compile(r'[A-Za-z0-9][\w.-]{0,99}')


def archive_source(home):
    """('collection', id) or ('search', text) for an archive.org address, otherwise None."""
    parts = urlsplit(home)
    if (parts.hostname or '').removeprefix('www.') != 'archive.org':
        return None
    segments = [part for part in parts.path.split('/') if part]
    if len(segments) >= 2 and segments[0] == 'details' and ARCHIVE_ID.fullmatch(segments[1]):
        return 'collection', segments[1]
    text = ' '.join(((parse_qs(parts.query).get('query') or [''])[0]).split())[:200]
    if segments[:1] == ['search'] and text:
        return 'search', text
    return None


def sync_archive(kind, value):
    """Videos and audio in an Internet Archive collection (or matching a search) through its official search API.
    A /details/ address that is a single item rather than a collection is saved as that one item."""
    def fetch(query):
        params = [('q', f'{query} AND mediatype:(movies OR audio)')] + [('fl[]', name) for name in (
            'identifier', 'title', 'description', 'runtime')] + [('rows', str(MAX_FEED_ITEMS)), ('sort[]', 'addeddate desc'),
                                                                 ('output', 'json')]
        _, _, raw = read_document('https://archive.org/advancedsearch.php?' + urlencode(params), 'application/json')
        try:
            found = json.loads(raw)['response']['docs']
        except (ValueError, KeyError, TypeError, RecursionError) as error:
            raise ScanFailed('The Internet Archive returned an unexpected answer.') from error
        return found if isinstance(found, list) else []

    docs = fetch(f'collection:({value})' if kind == 'collection' else f'({value})')
    if not docs and kind == 'collection':
        docs = fetch(f'identifier:({value})')
    first = lambda field: (field[0] if isinstance(field, list) and field else field)       # noqa: E731
    entries = {}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        ident = doc.get('identifier')
        title = plain_text(first(doc.get('title')), 200)
        if not (isinstance(ident, str) and ARCHIVE_ID.fullmatch(ident) and title):
            continue
        address = f'https://archive.org/details/{ident}'
        entries[address] = (title, 'Internet Archive', address, True, None, plain_text(first(doc.get('description')), 2000),
                            seconds_text(str(first(doc.get('runtime')) or '')), f'https://archive.org/embed/{ident}',
                            f'https://archive.org/services/img/{ident}')
    if not entries:
        raise ScanFailed('The Internet Archive has no playable items for that address.')
    return f'Internet Archive scan found or refreshed {store_catalog(list(entries.values()), verified=True)} items.'


def merge_entries(entries):
    """One entry per (provider, URL). When the same video appears twice in a batch, the later title
    wins but a missing preview, description, duration, embed or thumbnail never erases a known one."""
    unique = {}
    for entry in entries:
        if is_listing(entry[0], entry[2]):
            continue
        key = (entry[1], entry[2])
        earlier = unique.get(key)
        if earlier:
            entry = (entry[0], entry[1], entry[2], earlier[3] or entry[3],
                     *(new if new is not None else old for new, old in zip(entry[4:], earlier[4:], strict=True)))
        unique[key] = entry
    return unique


def store_catalog(entries, verified=False):
    unique = merge_entries(entries)
    now = time.time()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for title, provider, url, free, preview, overview, duration, embed, poster in unique.values():
            existing = db.execute('SELECT id FROM links WHERE private_library=1 AND provider=? AND url=? ORDER BY id LIMIT 1',
                                  (provider, url)).fetchone()
            if existing:
                db.execute(
                    'UPDATE links SET verified_video=MAX(verified_video,?), title=?, free=?, preview=COALESCE(?,preview), '
                    'overview=COALESCE(?,overview), duration=COALESCE(?,duration), embed=COALESCE(?,embed), poster=COALESCE(?,poster) WHERE id=?',
                    (verified, title, free, preview, overview, duration, embed, poster, existing[0]))
            else:
                db.execute('INSERT INTO links (title,provider,url,private_library,free,preview,overview,duration,embed,poster,added,verified_video) VALUES (?,?,?,1,?,?,?,?,?,?,?,?)',
                           (title, provider, url, free, preview, overview, duration, embed, poster, now, verified))
    return len(unique)


def run_import():
    """Run the one-shot importers named on the command line, then exit."""
    entries = []
    skipped = 0
    try:
        for source in args.import_feed or []:
            entries.extend(read_feed(source))
        discovered = map_portal(args.portal_home, args.watch_path) if args.portal_home else {}
        for number, sitemap in enumerate(args.discover_sitemap or [], 1):
            try:
                discovered.update(discover_sitemap(sitemap, args.watch_path))
            except (OSError, ValueError, ET.ParseError):
                skipped += 1
                print(f'Skipped sitemap {number}: unavailable or unsupported XML.')
        pages = list(dict.fromkeys(args.catalog_page or []))
        discovered = next_discovery_pages({url: stamp for url, stamp in discovered.items() if url not in pages},
                                          args.discovery_limit)
        visits = []
        for number, source in enumerate(pages + discovered, 1):
            try:
                found = catalog_page(source, args.include_page_media)
            except (OSError, ValueError):
                found = []
            if number > len(pages):
                visits.append((source, time.time()))
            if not found:
                skipped += 1
                print(f'Skipped page {number}: unavailable or missing supported video metadata.')
            else:
                entries.extend(found)
        count = store_catalog(entries)
        with connect() as db:
            db.executemany('INSERT INTO sitemap_visits (url,checked) VALUES (?,?) '
                           'ON CONFLICT(url) DO UPDATE SET checked=excluded.checked', visits)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f'private import failed ({type(error).__name__}). Check the source and format.\n')
    print(f'Imported or updated {count} titles in the private library.')
    raise SystemExit(1 if skipped else 0)


def run_restore():
    """Merge a backup file into the library, then exit."""
    try:
        private_library, links, sources, shortcuts = read_backup(args.restore)
        added, updated, source_count, shortcut_count = restore_backup(private_library, links, sources, shortcuts)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f'restore failed: {error}\n')
    print(f'Restored the {"private" if private_library else "public"} library: {added} links added, {updated} updated, '
          f'{source_count} sources and {shortcut_count} service shortcuts merged.')
    raise SystemExit(0)


def check_network_binding():
    """Refuse to listen on the network without HTTPS."""
    if tls is None and args.host != 'localhost':
        try:
            local_only = ipaddress.ip_address(args.host).is_loopback
        except ValueError:
            local_only = False
        if not local_only:
            parser.error('Network access requires --tls-cert and --tls-key. Use 127.0.0.1 for local HTTP.')


password = ''
pin = ''


def prompt_credentials():
    """Read the library password and optional private PIN from the environment or the terminal."""
    global password, pin
    password = (os.getenv('MOLECULE_PASSWORD') or os.getenv('WATCHROOM_PASSWORD')
                or getpass.getpass('Library password: '))
    pin = (os.getenv('MOLECULE_PIN') or os.getenv('WATCHROOM_PIN')
           or getpass.getpass('private PIN (blank disables the section): '))
    if not password or ':' in password:
        parser.error('Use a nonempty library password without colons.')
    if pin and not re.fullmatch(r'[0-9]{4,12}', pin):
        parser.error('Use a PIN of 4 to 12 digits.')


sync_wakeup = threading.Event()
pin_failures = deque()
pin_lock = threading.Lock()


def finder_entries(mode, value):
    try:
        from finder import find_videos
        rows = find_videos(mode, value)
    except ImportError as error:
        raise ValueError('Install the Video Finder dependencies with python -m pip install -r requirements.txt.') from error
    except Exception as error:
        status = getattr(getattr(error, 'response', None), 'status_code', None)
        if status in (401, 403):
            raise ValueError(f'The source declined the signed-out request (HTTP {status}).') from error
        if isinstance(error, ValueError):
            raise
        raise ValueError('Video Finder could not finish the request. Check the source and try again.') from error
    return catalog_rows(rows)


def catalog_rows(rows):
    entries = []
    for row in rows:
        url = row.get('url')
        if not public_https_url(url):
            continue
        provider = urlsplit(url).hostname
        preview = url if Path(urlsplit(url).path).suffix.lower() in {'.mp4', '.webm', '.m4v'} else None
        if public_https_url(row.get('play')):
            preview = row['play']
        embed = row.get('embed')
        if is_listing(row.get('title'), url) or not (preview or embed or row.get('verified_page')):
            continue
        entries.append(((row.get('title') or provider)[:200], provider, url, False, preview,
                        row.get('description'), row.get('duration'), embed if public_https_url(embed) else None,
                        thumbnail_url(row.get('thumb'), url)))
    return entries


def sync_source(home, prefix):
    if urlsplit(home).hostname in ('www.reddit.com', 'reddit.com', 'old.reddit.com'):
        from finder import decorate, reddit_source, safety
        listing = reddit_source.parse_listing(home)
        if listing:
            sub, sort, period = listing
            if not re.fullmatch(r'[A-Za-z0-9_]{1,32}', sub):
                raise ValueError('Invalid subreddit name.')
            endpoint = f'https://www.reddit.com/r/{sub}/{sort}.json'
            if not robots_allows(endpoint):
                raise ValueError('Blocked by robots.txt.')
            try:
                batch = reddit_source.fetch_listing(sub, sort, period, want=200, max_pages=min(args.scan_limit, 4))
            except RuntimeError as error:
                raise ScanFailed(str(error)) from error
            rows, _ = safety.filter_results(batch['results'])
            count = store_catalog(catalog_rows([decorate(row) for row in rows]), verified=True)
            return f'Reddit scan found or refreshed {count} videos.'
    feed = feed_source_url(home)
    if feed:
        return sync_feed(feed)
    archive = archive_source(home)
    if archive:
        return sync_archive(*archive)
    warnings = []
    found = {}
    visited = set()
    page_count = 0
    requested = 0
    with connect() as db:
        source = db.execute('SELECT id,listing_cursor,listing_offset FROM auto_sources WHERE url=? AND prefix=?',
                            (home, prefix)).fetchone()
    listing = source[1] if source and source[1] and site_key(source[1]) == site_key(home) else home
    offset = source[2] if source and listing == source[1] else 0
    if listing == home and urlsplit(home).path == '/' and site_key(home) in ('xnxx.com', 'fapello.com'):
        listing = urljoin(home, {'xnxx.com': '/best', 'fapello.com': '/videos/'}.get(site_key(home), '/'))

    def fetch_listing(address):
        nonlocal requested
        if requested >= args.scan_limit:
            raise ValueError('Scan page budget reached.')
        requested += 1
        final, html = read_page(address)
        return html, final

    try:
        from finder import decorate, site_scraper
        while listing and listing not in visited and page_count < 12 and requested < args.scan_limit:
            visited.add(listing)
            page = site_scraper.scrape_site(listing, fetch=fetch_listing)
            visited.add(page['final'])
            page_count += 1
            rows = catalog_rows([decorate(row) for row in page['results']])
            for index in range(offset, len(rows)):
                entry = rows[index]
                if urlsplit(entry[2]).path.startswith(prefix):
                    found.setdefault(entry[2], entry)
                    if len(found) >= 200:
                        break
            else:
                index = len(rows)
            offset = index + 1 if index + 1 < len(rows) else 0
            if not offset:
                listing = page['next']
                if listing in visited:
                    listing = None
            if len(found) >= 200:
                break
    except ModuleNotFoundError as error:
        warnings.append(f'Video Finder module {error.name!r} is missing. Run py -m pip install -r requirements.txt from the Molecule folder.')
    except (ValueError, OSError) as error:
        if source and listing != home and isinstance(error, HTTPError) and error.code in (404, 410):
            listing, offset = None, 0
            with connect() as db:
                db.execute('UPDATE auto_sources SET listing_cursor=NULL,listing_offset=0 WHERE id=?', (source[0],))
        warnings.append(f'Video Finder ({section_failure(error)})')
    finder_rows = list(found.values())
    if finder_rows and (site_key(home) == 'sheeshfans.com' or prefix == '/' or len(finder_rows) == 200 or requested >= args.scan_limit):
        count = store_catalog(finder_rows, verified=True)
        if source:
            with connect() as db:
                db.execute('UPDATE auto_sources SET listing_cursor=?,listing_offset=? WHERE id=? AND prefix=?',
                           (listing, offset, source[0], prefix))
        status = f'Video Finder found or refreshed {count} videos across {page_count} listing page(s).'
        return status + (' A later page could not be loaded.' if warnings else '')
    if site_key(home) == 'sheeshfans.com':
        if warnings:
            raise ScanFailed('SheeshFans scan could not finish: ' + '; '.join(warnings))
        return (f'SheeshFans checked {requested} page request(s). No matching video cards found. '
                'Use a video or listing URL and check the watch-page path filter.')
    feeds = []
    candidates = map_portal(home, prefix, warnings, feeds)
    if feeds and not candidates:
        # The site has no watch pages we can recognise but advertises a feed: use it (same site, or YouTube's own feed).
        for advertised in feeds:
            if site_key(advertised) == site_key(home) or site_key(advertised) in ('youtube.com', 'feeds.feedburner.com'):
                try:
                    return sync_feed(advertised)
                except (OSError, ValueError) as error:
                    warnings.append(f'feed ({section_failure(error)})')
    try:
        for sitemap in robots_sitemaps(home):
            candidates.update(discover_sitemap(sitemap, prefix))
    except (OSError, ValueError, ET.ParseError) as error:
        warnings.append(f'sitemap ({section_failure(error)})')
    pages = next_discovery_pages(candidates, max(0, args.scan_limit - requested))
    entries = list(finder_rows)
    visits = []
    failures = {}
    missing_metadata = 0
    for number, page in enumerate(pages, 1):
        with connect() as db:
            db.execute('UPDATE auto_sources SET status=? WHERE url=?',
                       (f'Checking page {number} of {len(pages)}. {len(entries)} videos found so far.', home))
        try:
            found = catalog_page(page, True)
            if not found:
                missing_metadata += 1
        except (OSError, ValueError, RecursionError) as error:
            reason = section_failure(error)
            failures[reason] = failures.get(reason, 0) + 1
            found = []
        entries.extend(found)
        visits.append((page, time.time()))
    unique = {(e[1], e[2]): e for e in entries if not is_listing(e[0], e[2])}
    count = store_catalog(list(unique.values())[:200], verified=True)
    with connect() as db:
        db.executemany('INSERT INTO sitemap_visits VALUES (?,?) ON CONFLICT(url) '
                       'DO UPDATE SET checked=excluded.checked', visits)
    status = f'Checked {len(pages)} pages. Found or refreshed {count} videos.'
    if missing_metadata:
        status += f' Pages without recognized video metadata: {missing_metadata}.'
    if failures:
        status += ' Fetch or parse failures: ' + ', '.join(f'{reason} ({n})' for reason, n in failures.items()) + '.'
    if warnings:
        status += ' Skipped sections: ' + ', '.join(warnings) + '.'
    return status


def provider_key(value):
    """A provider or site name as a comparable key: lower case, without 'www.' and without a port, so that
    'WWW.Example.com', 'example.com' and 'example.com:8443' are the same source."""
    text = str(value or '').strip().lower().removeprefix('www.')
    match = re.fullmatch(r'([^:]+):\d{1,5}', text)
    return match[1] if match else text


def unhide_sources(*names):
    """Forget earlier "remove from Explore" choices for these providers: something was just added on purpose."""
    keys = {provider_key(name) for name in names if name}
    if keys:
        with connect() as db:
            db.executemany('DELETE FROM removed_explore_sources WHERE name=?', [(key,) for key in keys])


def save_source(home, prefix=None):
    if not isinstance(home, str):
        raise ValueError('Enter a website address.')
    home = home.strip()
    if re.match(r'^/?r/[A-Za-z0-9_]+(?:/|$)', home):
        home = 'https://www.reddit.com/' + home.lstrip('/')
    if '://' not in home:
        home = 'https://' + home
    if not public_https_url(home):
        raise ValueError('Enter a valid HTTPS website address.')
    parts = urlsplit(home)
    home = parts._replace(netloc=parts.netloc.lower(), path=parts.path or '/', fragment='').geturl()
    if prefix is not None and (not isinstance(prefix, str) or len(prefix) > 500 or not prefix.startswith('/')):
        raise ValueError('Enter a watch-page path beginning with /.')
    with connect() as db:
        db.execute('DELETE FROM removed_explore_sources WHERE name=?', (provider_key(urlsplit(home).netloc),))
        db.execute("INSERT INTO auto_sources(url,prefix) VALUES (?,?) ON CONFLICT(url) DO UPDATE SET "
                   "listing_cursor=CASE WHEN COALESCE(?,prefix)!=prefix THEN NULL ELSE listing_cursor END,"
                   "listing_offset=CASE WHEN COALESCE(?,prefix)!=prefix THEN 0 ELSE listing_offset END,"
                   "prefix=COALESCE(?,prefix),next_run=0,status='Queued'", (home, prefix or '/', prefix, prefix, prefix))
    sync_wakeup.set()
    return home


active_sites = set()
scan_lock = threading.Lock()


def claim_source():
    with scan_lock, connect() as db:
        due = db.execute('SELECT id,url,prefix,listing_cursor,listing_offset FROM auto_sources '
                         'WHERE next_run BETWEEN 0 AND ? ORDER BY next_run,id', (time.time(),))
        for source in due:
            key = site_key(source[1])
            if key not in active_sites:
                db.execute("UPDATE auto_sources SET status='Checking site' WHERE id=?", (source[0],))
                db.commit()
                active_sites.add(key)
                return source
    return None


class ScanFailed(Exception):
    """A scan could not complete for a reason worth showing to the user as-is."""


RETRY_BASE = 3600      # first retry after a failed scan
RETRY_MAX = 86400      # a source that keeps failing is tried once a day, not once an hour


def retry_delay(failures):
    """Seconds to wait after this many failed scans in a row: 1, 2, 4, 8, 16 hours, then daily."""
    return min(RETRY_MAX, RETRY_BASE * 2 ** max(0, failures - 1))


def describe_delay(seconds):
    hours = round(seconds / 3600)
    return f'{hours} hour' + ('' if hours == 1 else 's')


def record_scan_result(source, status, outcome):
    """Store a finished scan's status and schedule the next one.

    outcome is 'ok', 'failed' or 'paused'. A failure backs off (see retry_delay) so a dead, blocking or
    misconfigured site is not asked again every hour; a success resets the count."""
    with connect() as db:
        row = db.execute('SELECT listing_cursor,listing_offset,failures FROM auto_sources WHERE id=?',
                         (source[0],)).fetchone()
        if row is None:                       # the source was removed while it was being scanned
            return
        failures = row[2]
        if outcome == 'paused':
            next_run = -1
        elif outcome == 'failed':
            failures += 1
            delay = retry_delay(failures)
            status += f' Retrying in {describe_delay(delay)}.'
            next_run = time.time() + delay
        else:
            failures = 0
            filling = row[0] and tuple(row[:2]) != tuple(source[3:5]) and db.execute(
                'SELECT count(*) FROM links WHERE private_library=1 AND verified_video=1').fetchone()[0] < 3000
            next_run = time.time() + (60 if filling else 3600)
        db.execute('UPDATE auto_sources SET status=?,next_run=?,failures=? WHERE id=?',
                   (status, next_run, failures, source[0]))


def sync_worker():
    while True:
        sync_wakeup.clear()
        source = None
        try:
            source = claim_source()
            if source:
                outcome = 'ok'
                try:
                    status = sync_source(source[1], source[2])
                except AgeVerificationRequired:
                    outcome = 'paused'
                    status = 'Age verification required. Open the provider to complete its check. Background scans use a separate signed-out session.'
                except ScanFailed as error:
                    outcome, status = 'failed', str(error)
                except (OSError, ValueError) as error:
                    outcome, status = 'failed', f'Site check failed: {section_failure(error)}.'
                except ModuleNotFoundError as error:
                    status = (f'Missing Python module {error.name!r}. Extract the complete Molecule ZIP, '
                              'run py -m pip install -r requirements.txt, restart Molecule, then refresh this source.')
                except Exception as error:
                    outcome, status = 'failed', f'Could not finish checking this site ({type(error).__name__}). Will retry.'
                record_scan_result(source, status, outcome)
                continue
        except sqlite3.Error:
            pass
        finally:
            if source:
                with scan_lock:
                    active_sites.discard(site_key(source[1]))
        sync_wakeup.wait(30)


def media_id(private_library, name):
    value = f'{int(private_library)}:{name}'.encode()
    return hashlib.sha256(value).hexdigest()


DOWNLOAD_LIMIT = 2 * 1024**3
download_lock = threading.Lock()
swipe_resolvers = threading.BoundedSemaphore(2)


def sheeshfans_video_id(url):
    if not public_https_url(url) or site_key(url) != 'sheeshfans.com':
        return None
    match = re.fullmatch(r'/video/([0-9]{1,16})(?:/[a-zA-Z0-9_-]+)?/?', urlsplit(url).path)
    return match[1] if match else None


def supported_sheeshfans_mp4(watch):
    from bs4 import BeautifulSoup

    try:
        final, html = read_page(watch)
    except (OSError, ValueError):
        return None
    if sheeshfans_video_id(final) != sheeshfans_video_id(watch):
        return None
    for link in BeautifulSoup(html, 'html.parser').select('.btn-holder .hidden-box a[href]'):
        if not link.get_text(' ', strip=True).lower().startswith('mp4'):
            continue
        media = urljoin(final, link['href'])
        if public_https_url(media) and site_key(media) == 'sheeshfans.com':
            path = urlsplit(media).path.lower()
            if path.startswith('/get_file/') or path.endswith('.mp4'):
                return media
    return None


class PublicMediaRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_https_url(newurl):
            raise ValueError('Media requests require a public HTTPS address.')
        require_public_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve_provider_mp4(watch):
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.networking.common import Response
        from yt_dlp.networking.exceptions import HTTPError as ExtractorHTTPError
    except ImportError:
        raise ValueError('Saving or streaming from this page needs yt-dlp. Run py -m pip install -r requirements.txt, then restart Molecule.') from None

    class MediaResolver(YoutubeDL):
        def urlopen(self, request):
            if not public_https_url(request.url):
                raise ValueError('Media requests require a public HTTPS address.')
            require_public_host(request.url)
            headers = dict(request.headers)
            headers['Accept-Encoding'] = 'identity'
            req = Request(request.url, data=request.data, headers=headers, method=request.method)
            try:
                stream = opener.open(req, timeout=12)
            except HTTPError as error:
                raise ExtractorHTTPError(Response(error, error.url, error.headers, error.code)) from error
            return Response(stream, stream.url, stream.headers, stream.status)

    options = {'quiet': True, 'no_warnings': True, 'noplaylist': True, 'cachedir': False, 'socket_timeout': 12,
               'playlistend': 1, 'format': 'best[ext=mp4][protocol=https]', 'retries': 0, 'extractor_retries': 0}
    try:
        with MediaResolver(options) as resolver:
            opener = crawl_opener(ProxyHandler({}), PublicMediaRedirect(), HTTPCookieProcessor(resolver.cookiejar))
            info = resolver.extract_info(watch, download=False)
    except Exception as error:
        raise ValueError('yt-dlp could not resolve a downloadable HTTPS MP4 for this video.') from error
    if not info or info.get('has_drm') or info.get('ext') != 'mp4' or not public_https_url(info.get('url')):
        raise ValueError('This provider did not return a downloadable HTTPS MP4.')
    headers = info.get('http_headers') or {}
    return info['url'], {key: headers[key] for key in ('User-Agent', 'Referer') if headers.get(key)}


def download_name(url):
    if video_id := sheeshfans_video_id(url):
        return f'SheeshFans-{video_id}.mp4'
    if public_https_url(url):
        return 'Molecule-' + hashlib.sha256(url.encode()).hexdigest() + '.mp4'
    return None


DOWNLOAD_CONFIG = APP / 'download-folder.txt'


def download_folder():
    """Where downloaded videos are saved: the absolute path in download-folder.txt, else the private media folder."""
    config = DOWNLOAD_CONFIG
    if config.is_file():
        # Notepad adds a byte-order mark, and paths are often pasted with quotes: accept both. The first line that is
        # not blank and not a # comment is the folder.
        lines = (line.strip() for line in config.read_text(encoding='utf-8-sig').splitlines())
        text = next((line for line in lines if line and not line.startswith('#')), '').strip('"\'')
        if not text:
            raise ValueError('download-folder.txt is empty. Put the full path of the folder in it.')
        path = Path(text)
        if not path.is_absolute():
            raise ValueError('Set an absolute path in download-folder.txt, for example D:\\Molecule Quarantine.')
        return path
    return roots[1]

POSTER_LIMIT = 5 * 1024 * 1024


def poster_type(data):
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def local_poster(path):
    sidecar = path.with_suffix('.thumb')
    if sidecar.is_symlink() or not sidecar.is_file():
        return None
    try:
        with sidecar.open('rb') as file:
            data = file.read(POSTER_LIMIT + 1)
    except OSError:
        return None
    kind = poster_type(data)
    return (data, kind) if kind and len(data) <= POSTER_LIMIT else None


def save_download_poster(video, url):
    target = video.with_suffix('.thumb')
    if target.is_symlink():
        return False
    if local_poster(video):
        return True
    if not public_https_url(url):
        return False
    part = None
    try:
        require_public_host(url)
        request = Request(url, headers={'Accept': 'image/jpeg,image/png,image/webp',
                                        'User-Agent': CRAWLER_AGENT})
        with crawl_opener(PageRedirect()).open(request, timeout=10) as response:
            data = response.read(POSTER_LIMIT + 1)
        if len(data) > POSTER_LIMIT or not poster_type(data):
            return False
        with tempfile.NamedTemporaryFile(dir=video.parent, suffix='.part', delete=False) as output:
            part = Path(output.name)
            output.write(data)
        part.replace(target)
        return True
    except (ValueError, OSError, http.client.HTTPException):
        return False
    finally:
        if part:
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)


def supported_download_url(watch):
    if sheeshfans_video_id(watch):
        return supported_sheeshfans_mp4(watch)
    from bs4 import BeautifulSoup
    try:
        final, html = read_page(watch)
    except HTTPError as error:
        if error.code in (401, 403, 429):
            raise
        return None
    except ValueError as error:
        if str(error) in ('Response is not an HTML page.', 'Page exceeds the 4 MiB limit.'):
            return None                     # not a page that can advertise a download: let the extractor have a go
        raise                               # robots.txt, private addresses and the like still stop the download
    for link in BeautifulSoup(html, 'html.parser').select('a[href]'):
        address = urljoin(final, link['href'])
        label = link.get_text(' ', strip=True).lower()
        advertised = link.has_attr('download') or 'download' in label or label.startswith('mp4')
        if advertised and public_https_url(address) and urlsplit(address).path.lower().endswith('.mp4'):
            return address
    return None


def write_mp4(dest, url, headers):
    require_public_host(url)
    req = Request(url, headers=headers)
    with crawl_opener(ProxyHandler({}), PublicMediaRedirect()).open(req, timeout=20) as response:
        length = response.headers.get('Content-Length')
        try:
            expected = int(length) if length is not None else None
        except ValueError:
            raise ValueError('The provider sent an invalid file size.') from None
        if response.status != 200 or expected is not None and not 0 < expected <= DOWNLOAD_LIMIT:
            raise ValueError('Expected a complete MP4 file of up to 2 GiB.')
        first = response.read(12)
        if first[4:8] != b'ftyp' or len(first) != 12:
            raise ValueError('The provider did not return an MP4 file.')
        part = None
        try:
            with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.part', delete=False) as output:
                part = Path(output.name)
                output.write(first)
                total = len(first)
                while chunk := response.read(256 * 1024):
                    total += len(chunk)
                    if total > DOWNLOAD_LIMIT:
                        raise ValueError('The file exceeds the 2 GiB download limit.')
                    output.write(chunk)
                if expected is not None and total != expected:
                    raise ValueError('Incomplete download. Try again.')
            part.replace(dest)
        finally:
            if part:
                part.unlink(missing_ok=True)


STALE_PART_SECONDS = 24 * 3600


def remove_stale_parts(folder):
    """Delete temporary download files an interrupted download (for example a stopped server) left behind."""
    cutoff = time.time() - STALE_PART_SECONDS
    for part in folder.glob('tmp*.part'):
        with contextlib.suppress(OSError):
            if part.is_file() and not part.is_symlink() and part.stat().st_mtime < cutoff:
                part.unlink()


def save_mp4(url, poster=None):
    name = download_name(url)
    if not name:
        raise ValueError('Select a saved HTTPS video link.')
    folder = download_folder()
    if not folder.is_dir():
        raise ValueError('The configured video download folder is unavailable.')
    remove_stale_parts(folder)
    dest = folder / name
    if dest.is_symlink():
        raise ValueError('Invalid download destination.')
    if not dest.is_file():
        headers = {'Accept': 'video/mp4', 'User-Agent': CRAWLER_AGENT}
        if urlsplit(url).path.lower().endswith('.mp4'):
            write_mp4(dest, url, headers)
        else:
            supported = supported_download_url(url)
            if supported:
                try:
                    write_mp4(dest, supported, headers | {'Referer': url})
                except (HTTPError, ValueError, http.client.HTTPException):
                    pass
            if not dest.is_file():
                media, extra_headers = resolve_provider_mp4(url)
                write_mp4(dest, media, headers | extra_headers)
    save_download_poster(dest, poster)
    with media_lock:
        media_cache.pop(True, None)
    return media_id(True, name)


MEDIA_TRASH = '.molecule-trash'


def delete_local_video(path):
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    sidecar = path.with_suffix('.thumb')
    if not sidecar.is_symlink():
        sidecar.unlink(missing_ok=True)
    path.unlink()


def scan(private_library):
    root = roots[private_library]
    for path in root.rglob('*'):
        if path.suffix.lower() not in FORMATS or path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            continue
        relative = path.relative_to(root)
        if MEDIA_TRASH in relative.parts:
            continue
        name = relative.as_posix()
        yield media_id(private_library, name), path, name
    if private_library:
        yield from scan_downloads()


def scan_downloads():
    try:
        folder = download_folder()
        if folder == roots[1] or not folder.is_dir():
            return
        for path in folder.glob('*.mp4'):
            if (re.fullmatch(r'(?:Molecule-[a-f0-9]{64}|SheeshFans-[0-9]{1,16})\.mp4', path.name)
                    and not path.is_symlink() and path.is_file()):
                yield media_id(True, path.name), path, path.name
    except (OSError, ValueError):
        return

SUBTITLE_TYPES = {'.vtt', '.srt'}


def subtitle_files(video, root):
    """Subtitle files beside a video that share its name, such as Movie.srt or Movie.en.srt."""
    found = []
    try:
        for other in sorted(video.parent.iterdir()):
            if (other.suffix.lower() in SUBTITLE_TYPES and other.name.lower().startswith(video.stem.lower() + '.')
                    and not other.is_symlink() and other.is_file() and other.resolve().is_relative_to(root)):
                found.append(other)
    except OSError:
        pass
    return found[:10]


def subtitle_label(subtitle, video):
    rest = subtitle.name[len(video.stem) + 1:]
    middle = rest.rsplit('.', 1)[0] if '.' in rest else ''
    language = re.fullmatch(r'([A-Za-z]{2,3})(?:[-_][A-Za-z]{2,4})?', middle)
    return (middle.upper() if language else middle or 'Subtitles'), (language[1].lower() if language else '')


def subtitles_as_vtt(path):
    """Read a .srt or .vtt file and return WebVTT bytes the browser can show."""
    limit = 2 * 1024 * 1024
    with path.open('rb') as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Subtitle file is too large.')
    for encoding in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if not text.lstrip().startswith('WEBVTT'):
        text = 'WEBVTT\n\n' + re.sub(r'(\d{2}:\d{2}:\d{2}),(\d{3})', r'\1.\2', text)
    return text.encode()


media_cache = {}
media_lock = threading.Lock()


def media_index(private_library, max_age=10):
    """Map media IDs to files. Cached briefly so seeking in a video does not rescan the disk."""
    with media_lock:
        stamp, index = media_cache.get(private_library, (0, None))
        if index is None or time.monotonic() - stamp > max_age:
            index = {key: (path, name) for key, path, name in scan(private_library)}
            media_cache[private_library] = (time.monotonic(), index)
        return index


page_cache = {}


def page_document():
    """Return index.html with a content-hash CSP and ETag, re-read only when the file changes."""
    path = APP / 'index.html'
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    if page_cache.get('stamp') != stamp:
        # HTML parsers normalize newlines before checking inline CSP hashes.
        body = path.read_bytes().replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        text = body.decode('utf-8', errors='replace')

        def digests(tag):
            return ' '.join("'sha256-" + base64.b64encode(hashlib.sha256(m[1].encode()).digest()).decode() + "'"
                            for m in re.finditer(rf'<{tag}(?:\s[^>]*)?>(.*?)</{tag}>', text, re.S | re.I))
        csp = ("default-src 'none'; "
               f"script-src {digests('script')}; style-src {digests('style')}; style-src-attr 'unsafe-inline'; "
               "img-src 'self' https: data:; media-src 'self' https: http: blob:; frame-src https:; "
               "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        page_cache.update(stamp=stamp, body=body, csp=csp,
                          etag='"' + hashlib.sha256(body).hexdigest()[:32] + '"')
    return page_cache


auth_failures = {}
auth_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    timeout = 60
    head_only = False      # set for HEAD requests: send the same headers as GET, but no body

    def setup(self):
        if tls:
            # The TLS handshake runs here, in the connection's own thread, so a stalled
            # client cannot block the accept loop.
            self.request.settimeout(self.timeout)
            self.request.do_handshake()
        super().setup()

    def authorized(self):
        address = self.client_address[0]
        supplied = self.headers.get('Authorization')
        with auth_lock:
            recent = auth_failures.get(address)
            now = time.monotonic()
            while recent and now - recent[0] >= 60:
                recent.popleft()
            if not recent:
                auth_failures.pop(address, None)
            if recent and len(recent) >= 10:
                self.send_response(429)
                self.send_header('Retry-After', '60')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return False
        expected = base64.b64encode(f'owner:{password}'.encode()).decode()
        if supplied and hmac.compare_digest(supplied.encode(), f'Basic {expected}'.encode()):
            with auth_lock:
                auth_failures.pop(address, None)
            return True
        if supplied:
            with auth_lock:
                auth_failures.setdefault(address, deque()).append(time.monotonic())
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="Molecule", charset="UTF-8"')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return False

    def private_library_allowed(self):
        supplied = self.headers.get('X-Library-Pin', '')
        if not pin or not supplied:
            return False
        with pin_lock:
            now = time.monotonic()
            while pin_failures and now - pin_failures[0] >= 60:
                pin_failures.popleft()
            if len(pin_failures) >= 10:
                return False
            if hmac.compare_digest(supplied.encode(), pin.encode()):
                pin_failures.clear()
                return True
            pin_failures.append(now)
            return False

    def reply(self, data, status=200, kind='application/json; charset=utf-8', headers=()):
        payload = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(payload)))
        if not any(name == 'Cache-Control' for name, _ in headers):
            self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.head_only:
            return
        try:
            self.wfile.write(payload)
        except OSError:
            pass

    def reply_page(self):
        document = page_document()
        headers = (('Cache-Control', 'no-cache'), ('ETag', document['etag']),
                   ('Content-Security-Policy', document['csp']))
        if self.headers.get('If-None-Match') == document['etag']:
            self.send_response(304)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        self.reply(document['body'], kind='text/html; charset=utf-8', headers=headers)

    def do_HEAD(self):
        # Some TV and cast browsers probe media with HEAD before streaming it.
        self.head_only = True
        self.do_GET()

    def do_GET(self):
        if not self.authorized():
            return
        request = urlsplit(self.path)
        query = parse_qs(request.query)
        private_library = query.get('private_library') == ['1']
        if private_library and not self.private_library_allowed():
            return self.reply({'error': 'Enter your private PIN. After repeated attempts, wait one minute.'}, 403)
        if request.path == '/':
            return self.reply_page()
        if request.path == '/api/settings':
            with connect() as db:
                enabled = {row[0] for row in db.execute('SELECT provider FROM provider_shortcuts')}
            return self.reply({
                'providers': [{'id': key, 'name': name, 'url': url, 'saved': key in enabled}
                              for key, (name, url) in PROVIDERS.items()],
                'tmdbConfigured': bool(tmdb_token),
            })
        if request.path == '/api/library':
            with media_lock:
                media_cache.pop(private_library, None)
            files = []
            for key, (path, name) in media_index(private_library).items():
                try:
                    added = path.stat().st_mtime
                except OSError:
                    continue
                item = {'title': re.sub(r'[._]+', ' ', path.stem).strip() or path.stem,
                        'detail': name, 'id': key, 'added': added}
                expiry = str((int(time.time()) // 3600 + 6) * 3600)
                item['swipe_url'] = '/play/' + key
                if private_library:
                    item['swipe_url'] += f'?ticket={expiry}.{self.ticket(key, expiry)}'
                sidecar = path.with_suffix('.thumb')
                if private_library and not sidecar.is_symlink() and sidecar.is_file():
                    expiry = str((int(time.time()) // 3600 + 6) * 3600)
                    item['poster'] = f'/posters/{key}?ticket={expiry}.{self.ticket("poster:" + key, expiry)}'
                files.append(item)
            with connect() as db:
                db.row_factory = sqlite3.Row
                sources = [dict(row) for row in db.execute('SELECT id,url,status FROM auto_sources ORDER BY id')] if private_library else []
                sections = [dict(row) for row in db.execute('SELECT * FROM portal_sections')] if private_library else []
                removed = ({provider_key(row[0]) for row in db.execute('SELECT name FROM removed_explore_sources')}
                           if private_library else set())
                links = [dict(row) for row in db.execute(
                    'SELECT * FROM links WHERE private_library=? ORDER BY title COLLATE NOCASE', (private_library,))]
            if private_library:
                links = [link for link in links if not is_listing(link['title'], link['url'])]
                saved_files = {item['detail']: item for item in files}
                expiry = str((int(time.time()) // 3600 + 6) * 3600)
                for link in links:
                    key = str(link['id'])
                    link['swipe_url'] = f'/swipe-media/{key}?ticket={expiry}.{self.ticket("swipe:" + key, expiry)}'
                    if saved := saved_files.get(download_name(link['url'])):
                        link['local_id'] = saved['id']
                        link['swipe_url'] = saved['swipe_url']
                        saved['title'] = link['title']
                        if saved.get('poster'):
                            link['poster'] = saved['poster']
                # Only catalog entries a scan produced (verified) are hidden. Links you saved or imported by hand keep
                # showing even when they share the provider's name.
                links = [link for link in links
                         if not link['verified_video'] or provider_key(link['provider']) not in removed]
            return self.reply({'files': sorted(files, key=lambda item: item['title'].casefold()),
                               'links': links, 'sections': sections, 'sources': sources, 'private_library': bool(pin), 'lookup': bool(tmdb_token)})
        if request.path == '/api/export':
            name = 'molecule-private-backup.json' if private_library else 'molecule-backup.json'
            return self.reply(backup_document(private_library), headers=(
                ('Content-Disposition', f'attachment; filename="{name}"'),))
        if request.path == '/api/lookup':
            return self.lookup(query.get('q', [''])[0].strip())
        if request.path == '/api/oembed':
            return self.oembed(query.get('url', [''])[0].strip())
        if match := re.fullmatch(r'/swipe-media/([1-9][0-9]{0,18})', request.path):
            key = match[1]
            if not self.valid_ticket(query.get('ticket', [''])[0], 'swipe:' + key):
                return self.reply({'error': 'Video unavailable.'}, 403)
            with connect() as db:
                row = db.execute('SELECT url FROM links WHERE id=? AND private_library=1', (key,)).fetchone()
            if not row or not public_https_url(row[0]):
                return self.reply({'error': 'Video unavailable.'}, 404)
            if not swipe_resolvers.acquire(blocking=False):
                return self.reply({'error': 'Another video is loading.'}, 429)
            try:
                media, _ = resolve_provider_mp4(row[0])
                require_public_host(media)
                return self.reply(b'', 307, headers=(('Location', media),))
            except (ValueError, OSError, ImportError):
                return self.reply({'error': 'No direct MP4 available for this video.'}, 422)
            finally:
                swipe_resolvers.release()
        if request.path.startswith('/play/'):
            key = request.path.removeprefix('/play/')
            if not re.fullmatch(r'[a-f0-9]{64}', key):
                return self.reply({'error': 'Media unavailable.'}, 404)
            for restricted in (False, True):
                if restricted and not self.valid_ticket(query.get('ticket', [''])[0], key):
                    continue
                found = media_index(restricted).get(key) or media_index(restricted, max_age=2).get(key)
                if found:
                    return self.stream(found[0])
        if match := re.fullmatch(r'/posters/([a-f0-9]{64})', request.path):
            key = match[1]
            if self.valid_ticket(query.get('ticket', [''])[0], 'poster:' + key):
                media = media_index(True).get(key)
                if media and (poster := local_poster(media[0])):
                    return self.reply(poster[0], kind=poster[1])
            return self.reply({'error': 'Thumbnail unavailable.'}, 404)
        if request.path.startswith('/subs/'):
            match = re.fullmatch(r'/subs/([a-f0-9]{64})/(\d{1,2})', request.path)
            if match:
                key, number = match[1], int(match[2])
                for restricted in (False, True):
                    if restricted and not self.valid_ticket(query.get('ticket', [''])[0], key):
                        continue
                    media = media_index(restricted).get(key)
                    if media:
                        subtitles = subtitle_files(media[0], roots[restricted])
                        if number < len(subtitles):
                            try:
                                return self.reply(subtitles_as_vtt(subtitles[number]), kind='text/vtt; charset=utf-8')
                            except (OSError, ValueError):
                                pass
                        break
            return self.reply({'error': 'Subtitles unavailable.'}, 404)
        return self.reply({'error': 'Page or media unavailable.'}, 404)

    def ticket(self, key, expiry):
        return hmac.new(ticket_secret, f'{key}:{expiry}'.encode(), hashlib.sha256).hexdigest()

    def valid_ticket(self, ticket, key):
        match = re.fullmatch(r'(\d{1,12})\.([a-f0-9]{64})', ticket)
        return bool(pin and match and int(match[1]) >= time.time()
                    and hmac.compare_digest(match[2], self.ticket(key, match[1])))

    def do_POST(self):
        if not self.authorized():
            return
        if self.headers.get_content_type() != 'application/json':
            return self.reply({'error': 'Expected JSON.'}, 415)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 16384:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            return self.reply({'error': 'Invalid request.'}, 400)
        private_library = data.get('private_library') is True
        if private_library and not self.private_library_allowed():
            return self.reply({'error': 'Enter your private PIN. After repeated attempts, wait one minute.'}, 403)
        if self.path == '/api/explore-source/remove':
            if not private_library or self.headers.get('X-Molecule-Request') != 'settings':
                return self.reply({'error': 'Unlock the private library to remove a source.'}, 403)
            label = data.get('source')
            if not isinstance(label, str) or not label.strip() or len(label) > 255:
                return self.reply({'error': 'Invalid source.'}, 400)
            name = provider_key(label)
            with connect() as db:
                db.execute('INSERT OR IGNORE INTO removed_explore_sources VALUES (?)', (name,))
                ids = [(key,) for key, url in db.execute('SELECT id,url FROM auto_sources')
                       if provider_key(urlsplit(url).netloc) == name]
                db.executemany('DELETE FROM auto_sources WHERE id=?', ids)
            return self.reply({'ok': True})
        if self.path == '/api/local-video/remove':
            if data.get('permanent') is not True:
                return self.reply({'error': 'Reload Molecule to confirm permanent deletion.'}, 409)
            if self.headers.get('X-Molecule-Request') != 'settings':
                return self.reply({'error': 'Open Molecule to remove a local video.'}, 403)
            key = data.get('id')
            if not isinstance(key, str) or not re.fullmatch(r'[a-f0-9]{64}', key):
                return self.reply({'error': 'Invalid video ID.'}, 400)
            if not download_lock.acquire(blocking=False):
                return self.reply({'error': 'Wait for the current download or removal to finish.'}, 409)
            try:
                found = media_index(private_library).get(key)
                if not found or found[0].suffix.lower() in AUDIO_FORMATS:
                    return self.reply({'error': 'Local video no longer available.'}, 404)
                delete_local_video(found[0])
                with media_lock:
                    media_cache.pop(private_library, None)
                return self.reply({'ok': True})
            except FileNotFoundError:
                return self.reply({'error': 'Local video no longer available.'}, 404)
            except (OSError, ValueError):
                return self.reply({'error': 'Could not delete this video. Close any player using it and try again.'}, 409)
            finally:
                download_lock.release()
        if self.path == '/api/private/download':
            if not private_library or self.headers.get('X-Molecule-Request') != 'settings':
                return self.reply({'error': 'Unlock the private library to download.'}, 403)
            key = data.get('id')
            if type(key) is not int or not 0 < key < 2**63:
                return self.reply({'error': 'Invalid link ID.'}, 400)
            with connect() as db:
                row = db.execute('SELECT url,poster FROM links WHERE private_library=1 AND id=?', (key,)).fetchone()
            if not row:
                return self.reply({'error': 'Private link no longer exists.'}, 404)
            if not download_lock.acquire(blocking=False):
                return self.reply({'error': 'Another download is in progress.'}, 409)
            try:
                return self.reply({'id': save_mp4(row[0], row[1])})
            except ValueError as error:
                return self.reply({'error': str(error)}, 400)
            except (OSError, http.client.HTTPException):
                return self.reply({'error': 'Could not finish the download. Check the link and available disk space.'}, 502)
            finally:
                download_lock.release()
        if self.path == '/api/private/finder':
            if not private_library or self.headers.get('X-Molecule-Request') != 'settings':
                return self.reply({'error': 'Unlock the private library to use Video Finder.'}, 403)
            mode, value = data.get('mode'), data.get('value')
            if mode not in ('site', 'search') or not isinstance(value, str) or not value.strip():
                return self.reply({'error': 'Enter a website URL or search topic.'}, 400)
            value = value.strip()
            if mode == 'site':
                try:
                    home = save_source(value)
                except ValueError as error:
                    return self.reply({'error': str(error)}, 400)
                return self.reply({'queued': True, 'source': home})
            if len(value) > 200:
                return self.reply({'error': 'Use an HTTPS URL or a search topic of up to 200 characters.'}, 400)
            try:
                entries = finder_entries(mode, value)
                count = store_catalog(entries, verified=True)
                unhide_sources(*{entry[1] for entry in entries})
            except ValueError as error:
                return self.reply({'error': str(error)}, 400)
            return self.reply({'count': count})
        if self.path == '/api/auto-sources':
            if not (private_library or self.private_library_allowed()) or self.headers.get('X-Molecule-Request') != 'settings':
                return self.reply({'error': 'Unlock the private library to manage sources.'}, 403)
            with connect() as db:
                if data.get('refresh') is True:
                    if 'id' in data:
                        key = data['id']
                        if type(key) is not int or not 0 < key < 2**63:
                            return self.reply({'error': 'Invalid source ID.'}, 400)
                        if not db.execute('SELECT 1 FROM auto_sources WHERE id=?', (key,)).fetchone():
                            return self.reply({'error': 'Source was removed.'}, 404)
                        db.execute("UPDATE auto_sources SET status='Queued',next_run=0 WHERE id=? AND (next_run<0 OR next_run>?)", (key, time.time()))
                    else:
                        db.execute("UPDATE auto_sources SET status='Queued',next_run=0 WHERE next_run>?", (time.time(),))
                elif data.get('remove') is True and type(data.get('id')) is int and 0 < data['id'] < 2**63:
                    db.execute('DELETE FROM auto_sources WHERE id=?', (data['id'],))
                else:
                    try:
                        home = save_source(data.get('url'), data.get('prefix') or None)
                        return self.reply({'ok': True, 'source': home})
                    except ValueError as error:
                        return self.reply({'error': str(error)}, 400)
            sync_wakeup.set()
            return self.reply({'ok': True})
        if self.path == '/api/settings/providers':
            if self.headers.get('X-Molecule-Request') != 'settings':
                return self.reply({'error': 'Open Settings in Molecule to update your services.'}, 403)
            provider, saved = data.get('provider'), data.get('saved')
            if (set(data) != {'provider', 'saved'} or not isinstance(provider, str)
                    or provider not in PROVIDERS or type(saved) is not bool):
                return self.reply({'error': 'Select a provider from Settings.'}, 400)
            with connect() as db:
                if saved:
                    db.execute('INSERT OR IGNORE INTO provider_shortcuts VALUES (?)', (provider,))
                else:
                    db.execute('DELETE FROM provider_shortcuts WHERE provider=?', (provider,))
            return self.reply({'ok': True})
        if self.path == '/api/play':
            key = data.get('id')
            if not isinstance(key, str) or not re.fullmatch(r'[a-f0-9]{64}', key):
                return self.reply({'error': 'Invalid media ID.'}, 400)
            expiry = str(int(time.time()) + 6 * 3600)
            suffix = f'?ticket={expiry}.{self.ticket(key, expiry)}' if private_library else ''
            subtitles = []
            media = media_index(private_library).get(key)
            if media:
                for number, subtitle in enumerate(subtitle_files(media[0], roots[private_library])):
                    label, language = subtitle_label(subtitle, media[0])
                    subtitles.append({'url': f'/subs/{key}/{number}{suffix}', 'label': label, 'lang': language})
            return self.reply({'url': f'/play/{key}{suffix}', 'subtitles': subtitles})
        if self.path == '/api/links':
            fields = [data.get(field) for field in ('title', 'provider', 'url')]
            if any(not isinstance(value, str) for value in fields):
                return self.reply({'error': 'Title, provider and URL must be text.'}, 400)
            title, provider, url = (value.strip() for value in fields)
            if not title or not provider or not link_url_ok(url) or len(title) > 200 or len(provider) > 100:
                return self.reply({'error': 'Enter a title, provider and valid HTTP or HTTPS link.'}, 400)
            poster = data.get('poster')
            if not (public_https_url(poster) and (urlsplit(poster).hostname or '').endswith(POSTER_HOSTS)):
                poster = None
            free = data.get('free') is True
            key = data.get('id')
            if key is not None and (type(key) is not int or not 0 < key < 2**63):
                return self.reply({'error': 'Invalid link ID.'}, 400)
            with connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if key is not None:                                   # edit one saved link
                    current = db.execute('SELECT url FROM links WHERE id=? AND private_library=?', (key, private_library)).fetchone()
                    if not current:
                        return self.reply({'error': 'That link was removed.'}, 404)
                    # Only a change of address can collide. (Older versions could save one address twice; those copies
                    # must stay editable.)
                    if url != current[0] and db.execute('SELECT 1 FROM links WHERE private_library=? AND url=? AND id!=?',
                                                        (private_library, url, key)).fetchone():
                        return self.reply({'error': 'Another saved link already uses that address.'}, 409)
                    db.execute('UPDATE links SET title=?,provider=?,url=?,free=?,poster=COALESCE(?,poster) WHERE id=?',
                               (title, provider, url, free, poster, key))
                    return self.reply({'ok': True, 'updated': True})
                existing = db.execute('SELECT id FROM links WHERE private_library=? AND url=? ORDER BY id LIMIT 1',
                                      (private_library, url)).fetchone()
                if existing:                                          # saving the same address again refreshes it
                    db.execute('UPDATE links SET title=?,provider=?,free=?,poster=COALESCE(?,poster) WHERE id=?',
                               (title, provider, free, poster, existing[0]))
                    return self.reply({'ok': True, 'updated': True})
                db.execute('INSERT INTO links (title,provider,url,private_library,free,added,poster) VALUES (?,?,?,?,?,?,?)',
                           (title, provider, url, private_library, free, time.time(), poster))
            return self.reply({'ok': True}, 201)
        if self.path == '/api/delete':
            key = data.get('id')
            if type(key) is not int or not 0 < key < 2**63:
                return self.reply({'error': 'Invalid link ID.'}, 400)
            with connect() as db:
                db.execute('DELETE FROM links WHERE id=? AND private_library=?', (key, private_library))
            return self.reply({'ok': True})
        return self.reply({'error': 'Page unavailable.'}, 404)

    def oembed(self, value):
        """Look up a title through the official oEmbed endpoint of YouTube or Vimeo."""
        video, vimeo = youtube_video_id(value), vimeo_video(value)
        daily = dailymotion_video_id(value)
        if daily:
            service = 'Dailymotion'
            target = 'https://www.dailymotion.com/services/oembed?' + urlencode(
                {'url': f'https://www.dailymotion.com/video/{daily}', 'format': 'json'})
        elif video:
            service = 'YouTube'
            target = 'https://www.youtube.com/oembed?' + urlencode(
                {'url': f'https://www.youtube.com/watch?v={video}', 'format': 'json'})
        elif vimeo:
            service = 'Vimeo'
            page = f'https://vimeo.com/{vimeo[0]}' + (f'/{vimeo[1]}' if vimeo[1] else '')
            target = 'https://vimeo.com/api/oembed.json?' + urlencode({'url': page})
        elif archive_item_id(value):
            service = 'Internet Archive'
            target = 'https://archive.org/advancedsearch.php?' + urlencode(
                [('q', f'identifier:{archive_item_id(value)}'), ('fl[]', 'title'), ('fl[]', 'creator'),
                 ('rows', '1'), ('output', 'json')])
        else:
            return self.reply({'error': 'Enter a YouTube, Vimeo, Dailymotion or Internet Archive link.'}, 400)
        request = Request(target, headers={'Accept': 'application/json'})
        try:
            with build_opener(NoRedirect()).open(request, timeout=8) as response:
                data = json.loads(response.read(65536))
        except (OSError, ValueError):
            return self.reply({'error': f'{service} returned no details. The video may be private or removed.'}, 502)
        if service == 'Internet Archive' and isinstance(data, dict):
            docs = (data.get('response') or {}).get('docs') if isinstance(data.get('response'), dict) else None
            doc = docs[0] if isinstance(docs, list) and docs and isinstance(docs[0], dict) else {}
            creator = doc.get('creator')
            data = {'title': doc.get('title'),
                    'author_name': ', '.join(creator) if isinstance(creator, list) else creator}
        if not isinstance(data, dict):
            return self.reply({'error': f'{service} returned an unexpected response.'}, 502)
        def text(key, limit):
            return data[key].strip()[:limit] if isinstance(data.get(key), str) else ''

        thumbnail = data.get('thumbnail_url')
        host = urlsplit(thumbnail).hostname or '' if public_https_url(thumbnail) else ''
        trusted = host.endswith(POSTER_HOSTS)
        return self.reply({'title': text('title', 200), 'author': text('author_name', 100),
                           'thumbnail': thumbnail if trusted else None})

    def lookup(self, term):
        if not tmdb_token:
            return self.reply({'error': 'Set TMDB_TOKEN to enable online title lookup.'}, 503)
        if not 1 <= len(term) <= 200:
            return self.reply({'error': 'Enter a title of up to 200 characters.'}, 400)
        params = urlencode({'query': term, 'include_adult': 'false'})
        request = Request(f'https://api.themoviedb.org/3/search/multi?{params}',
                          headers={'Authorization': f'Bearer {tmdb_token}', 'Accept': 'application/json'})
        try:
            with build_opener(NoRedirect()).open(request, timeout=8) as response:
                results = json.load(response)['results']
        except (OSError, ValueError, KeyError, TypeError):
            return self.reply({'error': 'TMDB lookup failed. Check your token or try again.'}, 502)
        if not isinstance(results, list):
            return self.reply({'error': 'Unexpected TMDB response.'}, 502)
        items = []
        for row in results:
            if not isinstance(row, dict) or type(row.get('id')) is not int:
                continue
            kind = row.get('media_type')
            if kind not in ('movie', 'tv') or row.get('adult'):
                continue
            poster_path = row.get('poster_path')
            poster = (f'https://image.tmdb.org/t/p/w342{poster_path}'
                      if isinstance(poster_path, str) and re.fullmatch(r'/[a-zA-Z0-9._-]+', poster_path)
                      else None)
            items.append({'poster': poster, 'overview': row.get('overview'),
                          'type': 'Movie' if kind == 'movie' else 'TV show', 'title': row.get('title') or row.get('name'),
                          'year': (row.get('release_date') or row.get('first_air_date') or '')[:4],
                          'url': f"https://www.themoviedb.org/{kind}/{int(row['id'])}/watch"})
        return self.reply(items)

    def stream(self, path):
        try:
            file = path.open('rb')
        except OSError:
            return self.reply({'error': 'Media unavailable.'}, 404)
        with file:
            size = os.fstat(file.fileno()).st_size
            start, end = 0, size - 1
            requested = self.headers.get('Range')
            if requested:
                match = re.fullmatch(r'bytes=(\d{0,20})-(\d{0,20})', requested)
                if match and any(match.groups()):
                    first, last = match.groups()
                    if first:
                        start = int(first)
                        end = min(end, int(last)) if last else end
                    else:
                        start = max(0, size - int(last))
                if not match or not any(match.groups()) or start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.end_headers()
                    return
            self.send_response(206 if requested else 200)
            self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
            self.send_header('Content-Length', str(end - start + 1))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if requested:
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.end_headers()
            if self.head_only:
                return
            try:
                if not requested:
                    shutil.copyfileobj(file, self.wfile)
                    return
                file.seek(start)
                remaining = end - start + 1
                while remaining:
                    chunk = file.read(min(remaining, 256 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except OSError:
                pass

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def handle_error(self, request, client_address):
        # Dropped connections, failed TLS handshakes and port scans are routine, not bugs.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


def serve():
    """Start the background scanners and serve until interrupted."""
    with Server((args.host, args.port), Handler) as server:
        if tls:
            server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        print(f'Molecule is listening on {"https" if tls else "http"}://{args.host}:{args.port}. '
              'Sign in as owner. Press Ctrl+C to stop.', flush=True)
        print(f'Molecule build {BUILD} | {APP}', flush=True)
        if pin:
            with connect() as db:
                db.execute("UPDATE auto_sources SET next_run=0,status='Queued after update' WHERE status=?",
                           ('Could not finish checking this site (ModuleNotFoundError). Will retry.',))
            for number in range(args.scan_workers):
                threading.Thread(target=sync_worker, name=f'catalog-sync-{number}', daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print('\nMolecule stopped.')


def main(argv=None):
    configure(argv)
    init_database()
    if args.restore:
        run_restore()
    if args.import_feed or args.catalog_page or args.discover_sitemap or args.portal_home:
        run_import()
    check_network_binding()
    prompt_credentials()
    serve()


if __name__ == '__main__':
    main()
