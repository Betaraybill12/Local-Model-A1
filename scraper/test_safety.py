"""Offline tests for the companion app's safety behaviour. Run with:  py test_safety.py

The safety rules themselves (queries, blocklists, robots.txt, block-page detection, rate limits) are
shared with the main server and are tested in ../tests/test_finder.py. These tests check that the
companion's web endpoints apply them. No internet is needed: network calls are replaced with fakes.
"""
import io

import app as web
import pytest
import requests
import site_scraper

from finder import safety


class _Raw(io.BytesIO):
    def read(self, n=-1, decode_content=True):  # same signature as the real network stream
        return super().read(n)


class FakeResp:
    def __init__(self, status=200, text=""):
        self.status_code, self.text = status, text
        self.headers = {"Content-Type": "text/html"}
        self.is_redirect, self.encoding = False, "utf-8"
        self.raw = _Raw(text.encode())

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def client():
    safety._hits.clear()
    safety._robots.clear()
    yield web.app.test_client()
    safety._hits.clear()
    safety._robots.clear()


@pytest.fixture
def offline(monkeypatch):
    """Every host counts as public and robots.txt allows everything; yt-dlp finds nothing."""
    monkeypatch.setattr(site_scraper, "is_public_url", lambda url: True)
    monkeypatch.setattr(safety, "robots_allows", lambda url: True)
    monkeypatch.setattr(site_scraper, "scrape_with_ytdlp", lambda *a, **k: [])


def test_refused_requests(client):
    assert client.get("/api/search?q=free+porn").status_code == 400
    assert client.get("/api/search?q=").status_code == 400
    assert client.get("/api/site?url=https://www.pornhub.com/").status_code == 400
    assert client.get("/api/site?url=r/nsfw_videos").status_code == 400
    assert client.get("/api/download?url=https://xvideos.com/video1").status_code == 400
    assert client.get("/api/download?url=http://127.0.0.1/x").status_code == 400


def test_robots_txt_says_no(client, offline, monkeypatch):
    fetched = []
    monkeypatch.setattr(safety, "robots_allows", lambda url: False)
    monkeypatch.setattr(requests, "get", lambda *a, **k: fetched.append(a) or FakeResp(200, "<html></html>"))
    body = client.get("/api/site?url=https://nobots.example/videos").get_json()
    assert body["results"] == [] and "robots.txt" in body["hint"] and not fetched


def test_captcha_is_reported_not_bypassed(client, offline, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(403, '<div class="g-recaptcha"></div>'))
    body = client.get("/api/site?url=https://captcha.example/").get_json()
    assert body["blocked"] == "captcha" and "Open original" in body["hint"], body


def test_age_check_is_reported_not_bypassed(client, offline, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(200, "<html><h1>Are you over 18?</h1></html>"))
    monkeypatch.setattr(site_scraper, "scrape_rendered", lambda url, **k: {
        "page_title": "x", "results": [], "html": "<h1>Are you over 18?</h1>", "final": url})
    body = client.get("/api/site?url=https://agegate.example/").get_json()
    assert body["blocked"] == "age_gate" and body["results"] == [], body


def test_ordinary_pages_still_work(client, offline, monkeypatch):
    page = '<html><title>T</title><iframe src="https://www.youtube.com/embed/9zBsdzdE4sM"></iframe></html>'
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(200, page))
    body = client.get("/api/site?url=https://ok.example/").get_json()
    assert len(body["results"]) == 1 and "hint" not in body
    assert body["results"][0]["embed"] == "https://www.youtube-nocookie.com/embed/9zBsdzdE4sM"


def test_the_companion_never_lists_adult_providers(client, offline, monkeypatch):
    """Unlike the private catalog, the companion does not understand adult-provider listings."""
    page = '<a href="/video.abc123/title">A video</a>'
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(200, page))
    assert client.get("/api/site?url=https://www.xvideos.com/").status_code == 400
    assert web.decorate({"url": "https://www.xvideos.com/video.abc123/title"})["embed"] is None


def test_rate_limit_applies_to_the_api(client):
    codes = [client.get("/api/version").status_code for _ in range(safety.REQUESTS_PER_MINUTE + 1)]
    assert codes[0] == 200 and codes[-1] == 429


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
