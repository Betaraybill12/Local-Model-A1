"""The HTTP server: authentication, JSON API, page delivery and range-aware media streaming."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import config, crawl, media, oembed, safety, sources
from .db import connect
from .listing import is_listing
from .netsafe import public_https_url
from .providers import PROVIDERS, POSTER_HOSTS

PAGE = Path(__file__).with_name("index.html")
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}
MAX_BODY = 16384
TICKET_LIFETIME = 6 * 3600
SETTINGS_HEADER = ("X-Molecule-Request", "settings")
ID_PATTERN = re.compile(r"[a-f0-9]{64}")


@dataclass
class AppState:
    """Secrets and mutable state shared by every request."""
    password: str
    pin: str = ""
    tmdb_token: str | None = None
    tls: bool = False
    host: str = "127.0.0.1"
    extra_hosts: tuple[str, ...] = ()
    ticket_secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    auth_failures: safety.RateLimiter = field(default_factory=lambda: safety.RateLimiter(10, 60))
    pin_failures: safety.RateLimiter = field(default_factory=lambda: safety.RateLimiter(10, 60))
    page_cache: dict = field(default_factory=dict)
    page_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def expected_auth(self) -> bytes:
        return b"Basic " + base64.b64encode(f"owner:{self.password}".encode())

    @property
    def loopback_only(self) -> bool:
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    def allowed_hostnames(self) -> set[str]:
        return LOOPBACK_NAMES | {self.host.lower()} | {h.lower() for h in self.extra_hosts}


def page_document(app: AppState) -> dict:
    """index.html with a content-hash CSP and ETag, re-read only when the file changes."""
    stat = PAGE.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    with app.page_lock:
        cache = app.page_cache
        if cache.get("stamp") != stamp:
            body = PAGE.read_bytes()
            text = body.decode("utf-8", errors="replace")

            def digests(tag):
                return " ".join(
                    "'sha256-" + base64.b64encode(hashlib.sha256(m[1].encode()).digest()).decode() + "'"
                    for m in re.finditer(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", text, re.S | re.I))

            csp = ("default-src 'none'; "
                   f"script-src {digests('script')}; style-src {digests('style')}; style-src-attr 'unsafe-inline'; "
                   "img-src 'self' https: data:; media-src 'self' https: http: blob:; frame-src https:; "
                   "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            cache.update(stamp=stamp, body=body, csp=csp, etag='"' + hashlib.sha256(body).hexdigest()[:32] + '"')
        return dict(cache)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60
    app: AppState = None  # set by make_server

    # ------------------------------------------------------------------ plumbing
    def setup(self):
        if self.app.tls:
            # The TLS handshake runs here, in the connection's own thread, so a stalled
            # client cannot block the accept loop.
            self.request.settimeout(self.timeout)
            self.request.do_handshake()
        super().setup()

    def log_message(self, *_):
        pass

    def _send_headers(self, status, headers=(), length=0, kind=None, cache="no-store"):
        self.send_response(status)
        if kind:
            self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        if cache:
            self.send_header("Cache-Control", cache)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        for name, value in headers:
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

    def reply(self, data, status=200, kind="application/json; charset=utf-8", headers=(), cache="no-store"):
        payload = data if isinstance(data, bytes) else json.dumps(data).encode()
        self._send_headers(status, headers, len(payload), kind, cache)
        if self.command != "HEAD":
            try:
                self.wfile.write(payload)
            except OSError:
                self.close_connection = True

    def error(self, message, status=400, headers=()):
        return self.reply({"error": message}, status, headers=headers)

    def reply_empty(self, status, headers=()):
        self._send_headers(status, headers)

    # ------------------------------------------------------------------ security checks
    def host_allowed(self) -> bool:
        """Reject unexpected Host headers while bound to loopback (DNS-rebinding defence)."""
        if not self.app.loopback_only:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        name = host.rsplit(":", 1)[0] if not host.startswith("[") else host[1:].split("]")[0]
        return name.strip("[]") in self.app.allowed_hostnames()

    def origin_allowed(self) -> bool:
        """State-changing requests must come from this page, not another site."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            return urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").lower()
        except ValueError:
            return False

    def authorized(self) -> bool:
        app, address = self.app, self.client_address[0]
        if app.auth_failures.blocked(address):
            self.close_connection = True
            self.reply_empty(429, [("Retry-After", "60")])
            return False
        supplied = self.headers.get("Authorization")
        if supplied and hmac.compare_digest(supplied.encode(), app.expected_auth):
            app.auth_failures.reset(address)
            return True
        if supplied:
            app.auth_failures.hit(address)
        self.close_connection = True
        self.reply_empty(401, [("WWW-Authenticate", 'Basic realm="Molecule", charset="UTF-8"')])
        return False

    def private_library_allowed(self) -> bool:
        app = self.app
        supplied = self.headers.get("X-Library-Pin", "")
        if not app.pin or not supplied or app.pin_failures.blocked():
            return False
        if hmac.compare_digest(supplied.encode(), app.pin.encode()):
            app.pin_failures.reset()
            return True
        app.pin_failures.hit()
        return False

    def ticket(self, key, expiry):
        return hmac.new(self.app.ticket_secret, f"{key}:{expiry}".encode(), hashlib.sha256).hexdigest()

    def valid_ticket(self, ticket, key):
        match = re.fullmatch(r"(\d{1,12})\.([a-f0-9]{64})", ticket or "")
        return bool(self.app.pin and match and int(match[1]) >= time.time()
                    and hmac.compare_digest(match[2], self.ticket(key, match[1])))

    # ------------------------------------------------------------------ GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.host_allowed():
            self.close_connection = True
            return self.error("Unexpected host name.", 421)
        if not self.authorized():
            return
        request = urlsplit(self.path)
        query = parse_qs(request.query)
        private_library = query.get("private_library") == ["1"]
        if private_library and not self.private_library_allowed():
            return self.error("Enter your private PIN. After repeated attempts, wait one minute.", 403)
        path = request.path
        if path == "/":
            return self.reply_page()
        if path == "/api/settings":
            return self.api_settings()
        if path == "/api/library":
            return self.api_library(private_library)
        if path == "/api/lookup":
            return self.lookup(query.get("q", [""])[0].strip())
        if path == "/api/oembed":
            return self.oembed(query.get("url", [""])[0].strip())
        if path.startswith("/play/"):
            return self.play(path.removeprefix("/play/"), query)
        if path.startswith("/subs/"):
            return self.subtitles(path, query)
        return self.error("Page or media unavailable.", 404)

    def reply_page(self):
        document = page_document(self.app)
        headers = [("ETag", document["etag"]), ("Content-Security-Policy", document["csp"])]
        if self.headers.get("If-None-Match") == document["etag"]:
            return self._send_headers(304, headers, cache="no-cache")
        self.reply(document["body"], kind="text/html; charset=utf-8", headers=headers, cache="no-cache")

    def api_settings(self):
        with connect() as db:
            enabled = {row[0] for row in db.execute("SELECT provider FROM provider_shortcuts")}
        self.reply({"providers": [{"id": key, "name": name, "url": url, "saved": key in enabled}
                                  for key, (name, url) in PROVIDERS.items()],
                    "tmdbConfigured": bool(self.app.tmdb_token)})

    def api_library(self, private_library):
        media.invalidate(private_library)
        files = []
        for key, (path, name) in media.index(private_library).items():
            try:
                added = path.stat().st_mtime
            except OSError:
                continue
            files.append({"title": media.title_for(path), "detail": name, "id": key, "added": added})
        with connect() as db:
            db.row_factory = sqlite3.Row
            sources_ = [dict(r) for r in db.execute("SELECT id,url,status FROM auto_sources ORDER BY id")] \
                if private_library else []
            sections = [dict(r) for r in db.execute("SELECT * FROM portal_sections")] if private_library else []
            links = [dict(r) for r in db.execute(
                "SELECT * FROM links WHERE private_library=? ORDER BY title COLLATE NOCASE", (private_library,))]
        if private_library:
            links = [link for link in links if not is_listing(link["title"], link["url"])]
        self.reply({"files": sorted(files, key=lambda item: item["title"].casefold()), "links": links,
                    "sections": sections, "sources": sources_, "private_library": bool(self.app.pin),
                    "lookup": bool(self.app.tmdb_token)})

    def play(self, key, query):
        if not ID_PATTERN.fullmatch(key):
            return self.error("Media unavailable.", 404)
        for restricted in (False, True):
            if restricted and not self.valid_ticket(query.get("ticket", [""])[0], key):
                continue
            found = media.index(restricted).get(key) or media.index(restricted, max_age=2).get(key)
            if found:
                return self.stream(found[0])
        return self.error("Page or media unavailable.", 404)

    def subtitles(self, path, query):
        match = re.fullmatch(r"/subs/([a-f0-9]{64})/(\d{1,2})", path)
        if match:
            key, number = match[1], int(match[2])
            for restricted in (False, True):
                if restricted and not self.valid_ticket(query.get("ticket", [""])[0], key):
                    continue
                found = media.index(restricted).get(key)
                if found:
                    files = media.subtitle_files(found[0], config.settings.roots[restricted])
                    if number < len(files):
                        with contextlib.suppress(OSError, ValueError):
                            return self.reply(media.subtitles_as_vtt(files[number]), kind="text/vtt; charset=utf-8")
                    break
        return self.error("Subtitles unavailable.", 404)

    def lookup(self, term):
        try:
            self.reply(oembed.tmdb_search(term, self.app.tmdb_token))
        except oembed.LookupError_ as error:
            self.error(error.message, error.status)

    def oembed(self, value):
        try:
            self.reply(oembed.oembed(value))
        except oembed.LookupError_ as error:
            self.error(error.message, error.status)

    # ------------------------------------------------------------------ POST
    def read_json(self):
        """Parse the JSON body. Returns the dict or None after sending an error."""
        if self.headers.get_content_type() != "application/json":
            self.error("Expected JSON.", 415)
            return None
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            self.error("Invalid request.", 400)
            return None
        self.close_connection = self._client_closes
        return data

    def do_POST(self):
        # Until the body is read, answering early must also close the connection so unread bytes
        # cannot be mistaken for the next request.
        self._client_closes = self.close_connection
        self.close_connection = True
        if not self.host_allowed():
            return self.error("Unexpected host name.", 421)
        if not self.origin_allowed():
            return self.error("Cross-site requests are not allowed.", 403)
        if not self.authorized():
            return
        data = self.read_json()
        if data is None:
            return
        private_library = data.get("private_library") is True
        if private_library and not self.private_library_allowed():
            return self.error("Enter your private PIN. After repeated attempts, wait one minute.", 403)
        routes = {
            "/api/private/finder": self.post_finder,
            "/api/auto-sources": self.post_sources,
            "/api/settings/providers": self.post_providers,
            "/api/play": self.post_play,
            "/api/links": self.post_links,
            "/api/delete": self.post_delete,
        }
        handler = routes.get(self.path)
        if not handler:
            return self.error("Page unavailable.", 404)
        return handler(data, private_library)

    def settings_request(self) -> bool:
        return self.headers.get(SETTINGS_HEADER[0]) == SETTINGS_HEADER[1]

    def post_finder(self, data, private_library):
        if not private_library or not self.settings_request():
            return self.error("Unlock the private library to use Video Finder.", 403)
        mode, value = data.get("mode"), data.get("value")
        if mode not in ("site", "search") or not isinstance(value, str) or not value.strip():
            return self.error("Enter a website URL or search topic.", 400)
        value = value.strip()
        try:
            if mode == "site":
                return self.reply({"queued": True, "source": sources.save_source(value)})
            if len(value) > safety.MAX_QUERY_CHARS:
                return self.error("Use an HTTPS URL or a search topic of up to 200 characters.", 400)
            return self.reply({"count": crawl.store_catalog(sources.finder_entries(mode, value), verified=True)})
        except ValueError as error:
            return self.error(str(error), 400)

    def post_sources(self, data, private_library):
        if not (private_library or self.private_library_allowed()) or not self.settings_request():
            return self.error("Unlock the private library to manage sources.", 403)
        key = data.get("id")
        valid_key = type(key) is int and 0 < key < 2**63
        with connect() as db:
            if data.get("refresh") is True:
                if "id" in data:
                    if not valid_key:
                        return self.error("Invalid source ID.", 400)
                    if not db.execute("SELECT 1 FROM auto_sources WHERE id=?", (key,)).fetchone():
                        return self.error("Source was removed.", 404)
                    db.execute("UPDATE auto_sources SET status='Queued',next_run=0 "
                               "WHERE id=? AND (next_run<0 OR next_run>?)", (key, time.time()))
                else:
                    db.execute("UPDATE auto_sources SET status='Queued',next_run=0 WHERE next_run>?", (time.time(),))
            elif data.get("remove") is True and valid_key:
                db.execute("DELETE FROM auto_sources WHERE id=?", (key,))
            else:
                try:
                    return self.reply({"ok": True, "source": sources.save_source(data.get("url"),
                                                                                 data.get("prefix") or None)})
                except ValueError as error:
                    return self.error(str(error), 400)
        sources.sync_wakeup.set()
        return self.reply({"ok": True})

    def post_providers(self, data, private_library):
        if not self.settings_request():
            return self.error("Open Settings in Molecule to update your services.", 403)
        provider, saved = data.get("provider"), data.get("saved")
        if (set(data) - {"private_library"} != {"provider", "saved"} or not isinstance(provider, str)
                or provider not in PROVIDERS or type(saved) is not bool):
            return self.error("Select a provider from Settings.", 400)
        with connect() as db:
            if saved:
                db.execute("INSERT OR IGNORE INTO provider_shortcuts VALUES (?)", (provider,))
            else:
                db.execute("DELETE FROM provider_shortcuts WHERE provider=?", (provider,))
        return self.reply({"ok": True})

    def post_play(self, data, private_library):
        key = data.get("id")
        if not isinstance(key, str) or not ID_PATTERN.fullmatch(key):
            return self.error("Invalid media ID.", 400)
        expiry = str(int(time.time()) + TICKET_LIFETIME)
        suffix = f"?ticket={expiry}.{self.ticket(key, expiry)}" if private_library else ""
        subtitles = []
        found = media.index(private_library).get(key)
        if found:
            root = config.settings.roots[int(private_library)]
            for number, subtitle in enumerate(media.subtitle_files(found[0], root)):
                label, language = media.subtitle_label(subtitle, found[0])
                subtitles.append({"url": f"/subs/{key}/{number}{suffix}", "label": label, "lang": language})
        return self.reply({"url": f"/play/{key}{suffix}", "subtitles": subtitles})

    def post_links(self, data, private_library):
        fields = [data.get(name) for name in ("title", "provider", "url")]
        if any(not isinstance(value, str) for value in fields):
            return self.error("Title, provider and URL must be text.", 400)
        title, provider, url = (value.strip() for value in fields)
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme in ("http", "https") and bool(parsed.hostname) and parsed.username is None
                     and len(url) <= 2000 and not re.search(r"[\s\\\x00-\x1f\x7f]", url))
        except ValueError:
            valid = False
        if not title or not provider or not valid or len(title) > 200 or len(provider) > 100:
            return self.error("Enter a title, provider and valid HTTP or HTTPS link.", 400)
        poster = data.get("poster")
        if not (public_https_url(poster) and (urlsplit(poster).hostname or "").endswith(POSTER_HOSTS)):
            poster = None
        with connect() as db:
            db.execute("INSERT INTO links (title,provider,url,private_library,free,added,poster) VALUES (?,?,?,?,?,?,?)",
                       (title, provider, url, private_library, data.get("free") is True, time.time(), poster))
        return self.reply({"ok": True}, 201)

    def post_delete(self, data, private_library):
        key = data.get("id")
        if type(key) is not int or not 0 < key < 2**63:
            return self.error("Invalid link ID.", 400)
        with connect() as db:
            db.execute("DELETE FROM links WHERE id=? AND private_library=?", (key, private_library))
        return self.reply({"ok": True})

    # ------------------------------------------------------------------ streaming
    def stream(self, path: Path):
        try:
            file = path.open("rb")
        except OSError:
            return self.error("Media unavailable.", 404)
        with file:
            size = os.fstat(file.fileno()).st_size
            try:
                start, end, partial = media.parse_range(self.headers.get("Range"), size)
            except media.RangeNotSatisfiable:
                return self.reply_empty(416, [("Content-Range", f"bytes */{size}")])
            headers = [("Accept-Ranges", "bytes")]
            if partial:
                headers.append(("Content-Range", f"bytes {start}-{end}/{size}"))
            kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self._send_headers(206 if partial else 200, headers, end - start + 1, kind)
            if self.command == "HEAD":
                return
            try:
                file.seek(start)
                remaining = end - start + 1
                while remaining:
                    chunk = file.read(min(remaining, media.CHUNK))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                if remaining:
                    self.close_connection = True   # file shrank mid-transfer; the length was already promised
            except OSError:
                self.close_connection = True


class Server(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Dropped connections, failed TLS handshakes and port scans are routine, not bugs.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


def make_server(app: AppState, host: str, port: int, tls_context=None) -> Server:
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = Server((host, port), handler)
    if tls_context:
        server.socket = tls_context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server

