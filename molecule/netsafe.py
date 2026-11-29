"""Outbound-request safety: only public HTTPS hosts, checked at connection time.

``require_public_host`` resolves a name up front for a friendly error. Resolution can change
between that check and the actual connection (DNS rebinding), so connections opened through
:func:`open_url` are also verified against the address the socket really reached.
"""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from . import config

_BAD_URL_CHARS = re.compile(r"[\s\\\x00-\x1f\x7f]")


def public_https_url(value) -> bool:
    """True for an HTTPS URL with a host, no credentials and no control characters."""
    if not isinstance(value, str) or len(value) > 2000 or _BAD_URL_CHARS.search(value):
        return False
    try:
        parsed = urlsplit(value)
        parsed.port  # noqa: B018  (raises ValueError for a non-numeric or out-of-range port)
        return parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def is_global_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def require_public_host(url: str) -> None:
    """Refuse hosts that resolve to private, loopback or link-local addresses."""
    if config.settings.allow_private_hosts:
        return
    host = urlsplit(url).hostname or ""
    try:
        found = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        raise ValueError("Host could not be resolved.") from None
    for info in found:
        if not is_global_address(info[4][0]):
            raise ValueError("Host is not publicly routable.")


class PublicHTTPSConnection(http.client.HTTPSConnection):
    """Closes the connection if the peer address is not public (defeats DNS rebinding)."""

    def connect(self):
        super().connect()
        if config.settings.allow_private_hosts:
            return
        try:
            peer = self.sock.getpeername()[0]
            ok = is_global_address(peer)
        except (OSError, ValueError):
            ok = False
        if not ok:
            self.close()
            raise ValueError("Host is not publicly routable.")


class PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PublicHTTPSConnection, req, context=self._context)


class NoRedirect(HTTPRedirectHandler):
    """Refuse every redirect so a feed or sitemap cannot bounce the importer elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


#: Trust store for outbound HTTPS. ``None`` means the system default; tests point this at a private CA.
client_context: ssl.SSLContext | None = None
sleep = time.sleep
TRANSIENT_STATUS = (500, 502, 504)
RETRY_AFTER_STATUS = (429, 503)
MAX_RETRY_WAIT = 10.0


def _retry_wait(error: Exception, attempt: int) -> float | None:
    """Seconds to wait before retrying after ``error``, or None if the failure is not transient."""
    if isinstance(error, HTTPError):
        if error.code in RETRY_AFTER_STATUS:
            value = (error.headers.get("Retry-After") if error.headers else None) or ""
            if value.strip().isdigit():
                return min(float(value), MAX_RETRY_WAIT)
            return 0.5 * 2 ** attempt if error.code == 503 else None
        return 0.5 * 2 ** attempt if error.code in TRANSIENT_STATUS else None
    if isinstance(error, (TimeoutError, ConnectionError, URLError)) and not isinstance(error, ssl.SSLCertVerificationError):
        reason = getattr(error, "reason", None)
        if isinstance(reason, ssl.SSLCertVerificationError) or (
                isinstance(reason, ValueError)):
            return None
        return 0.5 * 2 ** attempt
    return None


def open_url(request: Request, redirects: HTTPRedirectHandler | None = None, timeout: float | None = None,
             retries: int | None = None):
    """Open ``request`` with peer-address checking and a few polite retries for transient failures.

    Redirects are refused unless a handler is given. Non-public hosts (ValueError), certificate
    problems and ordinary 4xx answers are never retried.
    """
    timeout = config.settings.request_timeout if timeout is None else timeout
    retries = config.settings.retries if retries is None else retries
    context = client_context or ssl.create_default_context()
    for attempt in range(retries + 1):
        opener = build_opener(PublicHTTPSHandler(context=context), redirects or NoRedirect())
        try:
            return opener.open(request, timeout=timeout)
        except Exception as error:
            wait = _retry_wait(error, attempt)
            if wait is None or attempt >= retries:
                raise
            sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def read_limited(response, limit: int) -> bytes:
    """Read up to ``limit`` + 1 bytes, turning a connection cut mid-body into an ordinary OSError."""
    try:
        data = response.read(limit + 1)
    except http.client.HTTPException as error:   # IncompleteRead, BadStatusLine, ...
        raise ConnectionError("The connection broke before the response finished.") from error
    declared = (response.headers.get("Content-Length") or "").strip()
    # http.client hands back a short read without complaint when the peer hangs up early.
    if declared.isdigit() and len(data) < min(int(declared), limit + 1):
        raise ConnectionError("The connection broke before the response finished.")
    return data


def site_key(url: str) -> str:
    """Host and port with a leading 'www.' ignored, so example.com and www.example.com match."""
    netloc = urlsplit(url).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def failure_reason(error: Exception) -> str:
    """A short, user-facing description of why a fetch failed."""
    if isinstance(error, HTTPError):
        if error.code in (301, 302, 303, 307, 308):
            return f"HTTP {error.code}, redirected to a different site or an insecure address (not followed)"
        return f"HTTP {error.code}"
    if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError):
        return "request timed out"
    if isinstance(error, ConnectionError):
        return "connection broke before the response finished"
    if error.__class__.__name__ == "ParseError":
        return "sitemap XML could not be read"
    if isinstance(error, ValueError):
        known = ("Response is not an HTML page.", "Page exceeds the 4 MiB limit.", "Host is not publicly routable.",
                 "Host could not be resolved.", "Blocked by robots.txt.")
        if str(error) in known:
            return str(error).rstrip(".")
        return "invalid URL or page markup"
    return "network connection failed"
