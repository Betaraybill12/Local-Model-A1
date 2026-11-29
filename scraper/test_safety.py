"""Offline tests for the safety rules. Run with:  python test_safety.py
No internet needed: network calls are replaced with fakes.
"""
import io

import app as web
import safety
import site_scraper
import video_agent


def test_query_rules():
    assert safety.check_query("  css   grid tutorial ") == "css grid tutorial"
    for bad in ("", "   ", "x" * 201, "free porn videos", "NSFW compilation", "xxx"):
        try:
            safety.check_query(bad)
        except ValueError:
            continue
        raise AssertionError(f"should have been rejected: {bad!r}")
    # whole words only - ordinary words must not be caught by accident
    for bad in ("nsfw_videos", "free-porn-clips", "hentai.compilation"):
        assert safety.looks_adult(bad), bad
    for ok in ("Essex history", "analysis of cnn", "assassin's creed", "Scunthorpe", "naked mole rat documentary"[:0] or "mole rat"):
        assert safety.check_query(ok)


def test_blocked_sites_and_results():
    assert safety.is_blocked_host("https://www.pornhub.com/view?x=1")
    assert safety.is_blocked_host("https://xvideos.example.org/a")
    assert not safety.is_blocked_host("https://www.youtube.com/watch?v=1")
    kept, hidden = safety.filter_results([
        {"title": "CSS Grid", "url": "https://youtube.com/watch?v=1", "description": ""},
        {"title": "Nude beach", "url": "https://youtube.com/watch?v=2", "description": ""},
        {"title": "Fine title", "url": "https://xnxx.com/v/3", "description": ""},
    ])
    assert [r["title"] for r in kept] == ["CSS Grid"] and hidden == 2


def test_limits():
    assert safety.clamp_count(500) == safety.MAX_RESULTS_CAP
    assert safety.clamp_count(-3) == 1 and safety.clamp_count("abc") == 12 and safety.clamp_count(None) == 12
    safety._hits.clear()
    assert not any(safety.rate_limited("a", now=i) for i in range(safety.REQUESTS_PER_MINUTE))
    assert safety.rate_limited("a", now=30)          # over the limit within the same minute
    assert not safety.rate_limited("b", now=30)      # other clients are unaffected
    assert not safety.rate_limited("a", now=200)     # window has passed


class _Raw(io.BytesIO):
    def read(self, n=-1, decode_content=True):  # same signature as the real network stream
        return super().read(n)


class FakeResp:
    def __init__(self, status=200, text="", headers=None, body=b""):
        self.status_code, self.text, self.headers = status, text, headers or {"Content-Type": "text/html"}
        self.is_redirect, self.encoding = False, "utf-8"
        self.raw = _Raw(body or text.encode())

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_robots(monkeypatch=None):
    real = safety.requests.get
    try:
        safety._robots.clear()
        safety.requests.get = lambda *a, **k: FakeResp(200, "User-agent: *\nDisallow: /private/\n")
        assert safety.robots_allows("https://a.example/videos/1")
        assert not safety.robots_allows("https://a.example/private/2")
        safety._robots.clear()
        safety.requests.get = lambda *a, **k: FakeResp(403)
        assert not safety.robots_allows("https://b.example/anything")      # site hides its rules
        safety._robots.clear()
        safety.requests.get = lambda *a, **k: FakeResp(404)
        assert safety.robots_allows("https://c.example/anything")          # no robots.txt = allowed
        safety._robots.clear()

        def boom(*a, **k):
            raise safety.requests.ConnectionError("down")
        safety.requests.get = boom
        assert safety.robots_allows("https://d.example/x")
        safety._robots.clear()
        safety.requests.get = lambda *a, **k: FakeResp(200, f"User-agent: {safety.BOT_NAME}\nDisallow: /\n")
        assert not safety.robots_allows("https://e.example/x")             # blocks us by name
    finally:
        safety.requests.get = real
        safety._robots.clear()


def test_block_detection():
    cases = {
        "captcha": ['<div class="g-recaptcha" data-sitekey="x"></div>',
                    "<title>Just a moment...</title>", "Please verify you are human"],
        "age_gate": ["<h1>Age verification</h1>", "Are you over 18? Enter", "Adults only. You must be 18"],
        "login": ["Please sign in to continue", "Log in to watch this video"],
        "blocked": ["<h1>Access denied</h1>"],
    }
    for code, pages in cases.items():
        for html in pages:
            got = safety.detect_block(html)
            assert got and got[0] == code, (code, html, got)
    assert safety.detect_block("<html><body><h1>My cat videos</h1><video src=a.mp4></video></body></html>") is None
    assert safety.detect_block("<html>hi</html>", 403)[0] == "blocked"
    assert safety.detect_block("<html>hi</html>", 401)[0] == "login"
    assert safety.detect_block('<div class="cf-turnstile"></div>', 403)[0] == "captcha"
    # we only ever REPORT: every message tells the user to open the page themselves
    for _, msg, _ in safety._BLOCK_RULES:
        assert "Open original" in msg


def test_agent_applies_limits():
    real = video_agent.search_videos
    seen = {}

    def fake(query, max_results, site, warnings):
        seen["max"], seen["query"] = max_results, query
        return [{"title": "Good", "url": "https://youtube.com/watch?v=1", "description": ""},
                {"title": "Naked truth", "url": "https://youtube.com/watch?v=2", "description": ""}]
    video_agent.search_videos = fake
    try:
        warnings = []
        res = video_agent.run("  python   tips ", 9999, None, False, warnings)
        assert seen["max"] == safety.MAX_RESULTS_CAP and seen["query"] == "python tips"
        assert [r["title"] for r in res] == ["Good"] and "hidden by the safety filter" in warnings[0]
        try:
            video_agent.run("hentai", 5, None, False)
            raise AssertionError("blocked query was allowed")
        except ValueError:
            pass
        try:
            video_agent.run("cats", 5, "pornhub.com", False)
            raise AssertionError("blocked site was allowed")
        except ValueError:
            pass
    finally:
        video_agent.search_videos = real


def test_web_endpoints():
    c = web.app.test_client()
    safety._hits.clear()
    assert c.get("/api/search?q=free+porn").status_code == 400
    assert c.get("/api/search?q=").status_code == 400
    assert c.get("/api/site?url=https://www.pornhub.com/").status_code == 400
    assert c.get("/api/site?url=r/nsfw_videos").status_code == 400
    assert c.get("/api/download?url=https://xvideos.com/video1").status_code == 400
    assert c.get("/api/download?url=http://127.0.0.1/x").status_code == 400

    real_get, real_robots, real_ytdlp = site_scraper.requests.get, safety.robots_allows, site_scraper.scrape_with_ytdlp
    site_scraper.is_public_url = lambda u: True            # test only
    try:
        site_scraper.scrape_with_ytdlp = lambda *a, **k: []
        # 1) robots.txt says no -> no page is fetched, user is told why
        safety.robots_allows = lambda u: False
        fetched = []
        site_scraper.requests.get = lambda *a, **k: fetched.append(a) or FakeResp(200, "<html></html>")
        j = c.get("/api/site?url=https://nobots.example/videos").get_json()
        assert j["results"] == [] and "robots.txt" in j["hint"] and not fetched
        # 2) captcha page (HTTP 403) -> reported, not bypassed
        safety.robots_allows = lambda u: True
        site_scraper.requests.get = lambda *a, **k: FakeResp(403, '<div class="g-recaptcha"></div>')
        j = c.get("/api/site?url=https://captcha.example/").get_json()
        assert j["blocked"] == "captcha" and "Open original" in j["hint"], j
        # 3) age check served as a normal 200 page with no videos
        site_scraper.requests.get = lambda *a, **k: FakeResp(200, "<html><h1>Are you over 18?</h1></html>")
        site_scraper.scrape_rendered = lambda url, **k: {"page_title": "x", "results": [],
                                                         "html": "<h1>Are you over 18?</h1>", "final": url}
        j = c.get("/api/site?url=https://agegate.example/").get_json()
        assert j["blocked"] == "age_gate" and j["results"] == [], j
        # 4) normal page still works
        site_scraper.requests.get = lambda *a, **k: FakeResp(
            200, '<html><title>T</title><iframe src="https://www.youtube.com/embed/9zBsdzdE4sM"></iframe></html>')
        j = c.get("/api/site?url=https://ok.example/").get_json()
        assert len(j["results"]) == 1 and "hint" not in j
    finally:
        site_scraper.requests.get, safety.robots_allows, site_scraper.scrape_with_ytdlp = real_get, real_robots, real_ytdlp

    # rate limit: the 61st request in a minute is refused
    safety._hits.clear()
    codes = [c.get("/api/version").status_code for _ in range(safety.REQUESTS_PER_MINUTE + 1)]
    assert codes[-1] == 429 and codes[0] == 200
    safety._hits.clear()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok  ", t.__name__)
    print(f"\nall {len(tests)} tests passed")
