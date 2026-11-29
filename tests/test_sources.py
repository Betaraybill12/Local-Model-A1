"""Automatic sources: validation, scanning through obstacles, and the scheduling worker."""
import time

import pytest
from sim import html, json_ld

from molecule import crawl, db, sources

pytest.importorskip("bs4")


def video_page(site, n, extra=""):
    site.add(f"/watch/{n}", html(json_ld({"@type": "VideoObject", "name": f"Video {n}"}), extra, title=f"Video {n}"))


def card(n):
    return f'<a href="/watch/{n}"><img src="/t/{n}.jpg" alt="Video {n}"></a>'


def stored_titles():
    with db.connect() as conn:
        return sorted(row[0] for row in conn.execute("SELECT title FROM links WHERE private_library=1"))


# ----------------------------------------------------------------- validation
@pytest.mark.parametrize(("typed", "saved"), [
    ("example.com", "https://example.com/"),
    ("  HTTPS://Example.COM/Videos#frag ", "https://example.com/Videos"),
    ("r/videos/top/?t=week", "https://www.reddit.com/r/videos/top/?t=week"),
    ("/r/funny", "https://www.reddit.com/r/funny"),
])
def test_normalize_source(typed, saved):
    assert sources.normalize_source(typed)[0] == saved


@pytest.mark.parametrize("typed", [
    "", None, 5, "http://example.com", "https://user:pw@example.com", "https://exa mple.com", "javascript:alert(1)",
    "https://www.pornhub.com/", "https://xvideos.com/new", "https://example.com/free-porn", "ftp://example.com",
])
def test_bad_sources_are_refused(typed):
    with pytest.raises(ValueError):
        sources.normalize_source(typed)


def test_prefix_must_be_a_path():
    with pytest.raises(ValueError):
        sources.normalize_source("https://example.com", "watch")
    assert sources.normalize_source("https://example.com", "/watch/")[1] == "/watch/"


def test_saving_twice_updates_and_resets_progress():
    sources.save_source("https://example.com/", "/a/")
    with db.connect() as conn:
        conn.execute("UPDATE auto_sources SET listing_cursor='https://example.com/p2', listing_offset=4, next_run=999")
    sources.save_source("https://example.com/", "/b/")
    with db.connect() as conn:
        row = conn.execute("SELECT prefix,listing_cursor,listing_offset,next_run,status FROM auto_sources").fetchall()
    assert row == [("/b/", None, 0, 0.0, "Queued")]
    assert sources.sync_wakeup.is_set()


# ----------------------------------------------------------------- scanning
def test_listing_scan_stores_verified_videos(site):
    site.add("/", html(*[card(n) for n in range(3)]))
    for n in range(3):
        video_page(site, n)
    paused, status = sources.scan_status(site.url("/"), "/")
    assert not paused and "found or refreshed 3 videos" in status
    assert stored_titles() == ["Video 0", "Video 1", "Video 2"]


def test_prefix_limits_what_is_kept(site):
    site.add("/", html(card(1), '<a href="/news/x"><img src="/t.jpg" alt="News"></a>'))
    video_page(site, 1)
    site.add("/news/x", html(json_ld({"@type": "VideoObject", "name": "News"})))
    sources.scan_status(site.url("/"), "/watch/")
    assert "News" not in stored_titles()


def test_robots_disallowing_the_site_is_reported(site):
    site.robots("User-agent: *\nDisallow: /\n")
    site.add("/", html(card(1)))
    paused, status = sources.scan_status(site.url("/"), "/")
    assert not paused and "robots.txt" in status
    assert site.paths_hit() == ["/robots.txt"]


def test_age_gate_pauses_the_source_instead_of_retrying(site):
    site.add("/", html("<h1>Age verification required</h1>", title="Age verification"))
    paused, status = sources.scan_status(site.url("/"), "/")
    assert paused and "Age verification required" in status


@pytest.mark.parametrize(("status_code", "expected"), [(500, "HTTP 500"), (404, "HTTP 404"), (403, "HTTP 403")])
def test_http_failures_become_readable_status(site, status_code, expected):
    site.add("/", "nope", status=status_code)
    paused, status = sources.scan_status(site.url("/"), "/")
    assert not paused and expected in status and "one hour" in status


def test_slow_unreachable_and_cut_sources(site, cfg):
    cfg.request_timeout, cfg.retries = 0.4, 0
    site.add("/", html("x"), delay=1.5)
    assert "timed out" in sources.scan_status(site.url("/"), "/")[1]
    assert "network connection failed" in sources.scan_status("https://localhost:1/", "/")[1]
    site.add("/cut", html("y" * 5000), drop_after=50)
    assert "connection broke" in sources.scan_status(site.url("/cut"), "/")[1]


def test_unexpected_exceptions_never_escape(monkeypatch):
    monkeypatch.setattr(sources, "sync_source", lambda *a: 1 / 0)
    assert sources.scan_status("https://x.example/", "/") == (False, "Could not finish checking this site (ZeroDivisionError). Will retry.")


def test_blocked_titles_are_not_stored_even_from_a_clean_looking_site(site):
    site.add("/", html(card(1), card(2)))
    video_page(site, 1)
    site.add("/", html(card(1), '<a href="/watch/2"><img src="/t/2.jpg" alt="Free porn compilation"></a>'))
    site.add("/watch/2", html(json_ld({"@type": "VideoObject", "name": "Free porn compilation"})))
    sources.scan_status(site.url("/"), "/")
    assert stored_titles() == ["Video 1"]


def test_scan_budget_is_respected_and_progress_resumes(site, cfg):
    cfg.scan_limit = 3
    site.add("/", html(*[card(n) for n in range(8)], '<link rel="next" href="/page2">'))
    for n in range(8):
        video_page(site, n)
    sources.save_source(site.url("/"))
    _, first = sources.scan_status(site.url("/"), "/")
    assert "found or refreshed" in first
    assert len(stored_titles()) <= 3
    with db.connect() as conn:
        cursor, offset = conn.execute("SELECT listing_cursor,listing_offset FROM auto_sources").fetchone()
    assert cursor == site.url("/") and offset > 0               # resumes where it stopped
    sources.scan_status(site.url("/"), "/")
    assert len(stored_titles()) > 3


def test_portal_fallback_uses_sitemap_and_marks_visits(site):
    site.robots(f"Sitemap: {site.url('/sitemap.xml')}\n")
    site.add("/", html("<p>No cards here</p>"))
    site.add("/sitemap.xml", '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(
        f"<url><loc>{site.url(f'/watch/{n}')}</loc></url>" for n in (1, 2)) + "</urlset>", ctype="application/xml")
    video_page(site, 1)
    site.add("/watch/2", "<html>no metadata</html>")
    paused, status = sources.scan_status(site.url("/"), "/watch/")
    assert not paused and "Checked 2 pages. Found or refreshed 1 videos" in status
    assert "without recognized video metadata: 1" in status
    assert stored_titles() == ["Video 1"]
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM sitemap_visits").fetchone()[0] == 2


def test_reddit_source_explains_robots_and_oauth(monkeypatch):
    pytest.importorskip("requests")
    from finder import reddit_source
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.setattr("finder.safety.robots_allows", lambda url: False)
    status = sources.sync_source("https://www.reddit.com/r/videos/top/?t=week", "/")
    assert "REDDIT_CLIENT_ID" in status and "robots.txt" in status
    assert reddit_source.credentials() is None


# ----------------------------------------------------------------- scheduling
def queue(url, prefix="/", next_run=0):
    with db.connect() as conn:
        conn.execute("INSERT INTO auto_sources(url,prefix,next_run) VALUES (?,?,?)", (url, prefix, next_run))


def test_claim_respects_due_time_and_one_scan_per_site():
    queue("https://a.example/", next_run=time.time() + 600)
    assert sources.claim_source() is None
    queue("https://b.example/")
    queue("https://b.example/other")
    queue("https://www.b.example/")                   # same site as b.example
    first = sources.claim_source()
    assert first and first[1] == "https://b.example/"
    assert sources.claim_source() is None             # the other b.example sources wait
    sources.active_sites.clear()


def test_run_one_records_status_and_schedules_next_pass(site):
    site.add("/", "nope", status=500)
    queue(site.url("/"))
    assert sources.run_one()
    with db.connect() as conn:
        status, next_run = conn.execute("SELECT status,next_run FROM auto_sources").fetchone()
    assert "HTTP 500" in status and next_run > time.time() + 3000
    assert not sources.active_sites
    assert not sources.run_one()                       # nothing else is due


def test_run_one_pauses_age_gated_sources(site):
    site.add("/", html("<h1>Age verification</h1>", title="Age verification"))
    queue(site.url("/"))
    sources.run_one()
    with db.connect() as conn:
        assert conn.execute("SELECT next_run FROM auto_sources").fetchone()[0] == -1
    assert sources.claim_source() is None


def test_worker_thread_processes_and_stops(site):
    import threading
    video_page(site, 1)
    site.add("/", html(card(1)))
    queue(site.url("/"))
    stop = threading.Event()
    worker = threading.Thread(target=sources.sync_worker, args=(stop,), daemon=True)
    worker.start()
    deadline = time.time() + 10
    while time.time() < deadline and not stored_titles():
        time.sleep(0.05)
    stop.set()
    sources.sync_wakeup.set()
    worker.join(5)
    assert stored_titles() == ["Video 1"] and not worker.is_alive()


def test_catalog_rows_conversion():
    rows = [{"title": "A", "url": "https://x.example/a.mp4"},
            {"title": "B", "url": "https://x.example/b", "embed": "https://www.youtube-nocookie.com/embed/9zBsdzdE4sM"},
            {"title": "C", "url": "https://x.example/c"},                                  # nothing playable
            {"title": "D", "url": "https://x.example/d", "verified_page": True},
            {"title": "E", "url": "http://x.example/e.mp4"},                               # not https
            {"title": "F", "url": "https://x.example/category/f", "embed": "https://www.youtube-nocookie.com/embed/9zBsdzdE4sM"}]
    assert [e.title for e in sources.catalog_rows(rows)] == ["A", "B", "D"]
    assert crawl.Entry("A", "x.example", "https://x.example/a.mp4", False).preview is None
