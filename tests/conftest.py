"""Shared fixtures: a real Molecule server on a loopback port, with a throwaway database and media."""
import base64
import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402  (importing it has no side effects)

PASSWORD = 'correct horse'
PIN = '2468'


class Client:
    """A tiny HTTP client that talks to the test server the way a browser would."""

    def __init__(self, port):
        self.port = port

    def request(self, method, path, body=None, *, password=PASSWORD, pin=None, headers=None, raw=None):
        sent = dict(headers or {})
        if password is not None:
            sent['Authorization'] = 'Basic ' + base64.b64encode(f'owner:{password}'.encode()).decode()
        if pin is not None:
            sent['X-Library-Pin'] = pin
        payload = raw
        if body is not None:
            payload = json.dumps(body).encode()
            sent.setdefault('Content-Type', 'application/json')
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            connection.request(method, path, body=payload, headers=sent)
            response = connection.getresponse()
            data = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, data
        finally:
            connection.close()

    def json(self, method, path, body=None, **kwargs):
        status, headers, data = self.request(method, path, body, **kwargs)
        return status, (json.loads(data) if data else None)


@pytest.fixture
def media_dirs(tmp_path):
    public, private = tmp_path / 'media', tmp_path / 'personal-media'
    public.mkdir()
    private.mkdir()
    return public, private


@pytest.fixture
def app(tmp_path, media_dirs, monkeypatch):
    public, private = media_dirs
    monkeypatch.setattr(server, 'database', tmp_path / 'library.sqlite3')
    monkeypatch.setattr(server, 'roots', [public.resolve(), private.resolve()])
    monkeypatch.setattr(server, 'password', PASSWORD)
    monkeypatch.setattr(server, 'pin', PIN)
    monkeypatch.setattr(server, 'tls', None)
    for state in (server.media_cache, server.auth_failures):
        state.clear()
    server.pin_failures.clear()
    server.init_database()
    httpd = server.Server(('127.0.0.1', 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield Client(httpd.server_address[1])
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture
def allow_private(monkeypatch):
    """Let crawler code talk to fake hosts in tests (no DNS or sockets are used)."""
    monkeypatch.setattr(server.args, 'allow_private_hosts', True)
