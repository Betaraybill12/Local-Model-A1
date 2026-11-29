"""Crawler behaviour against the simulated site: happy paths and every obstacle we know about."""
import gzip
import json
import ssl
import time
from urllib.error import HTTPError, URLError

import pytest
from sim import html, json_ld

from molecule import crawl, db, netsafe, robots
from molecule.netsafe import failure_reason

VIDEO = {"@type": "VideoObject", "name": "Sunrise", "description": "A sunrise", "duration": "PT2M",
         "thumbnailUrl": "https://img.example/t.jpg", "contentUrl": "https://cdn.example/s.mp4"}


def page(site, path, *body, **kwargs):
    site.add(path, html(*body, **kwargs))
    return site.url(path)


# ----------------------------------------------------------------- reading metadata
def test_json_ld_video_with_and_without_media(site):
    url = page(site, "/w/1", json_ld({**VIDEO, "embedUrl": site.url("/embed/1")}), title="Sunrise page")
    plain = crawl.catalog_page(url, include_media=False)[0]
    assert (plain.title, plain.duration, plain.preview, plain.embed) == ("Sunrise", "PT2M", None, None)
    assert plain.poster == "https://img.example/t.jpg"
    rich = crawl.catalog_page(url, include_media=True)[0]
    assert rich.preview == "https://cdn.example/s.mp4"
    assert rich.embed == site.url("/embed/1")          # same-origin embeds are allowed


def test_foreign_embed_is_dropped_but_official_players_are_kept(site):
    foreign = page(site, "/w/2", json_ld({**VIDEO, "embedUrl": "https://evil.example/e/1"}))
    assert crawl.catalog_page(foreign, True)[0].embed is None
    youtube = page(site, "/w/3", json_ld({**VIDEO, "embedUrl": "https://www.youtube.com/embed/9zBsdzdE4sM"}))
    assert crawl.catalog_page(youtube, True)[0].embed == "https://www.youtube-nocookie.com/embed/9zBsdzdE4sM?rel=0"


def test_item_list_gives_each_video_its_own_link(site):
    items = [{"@type": "VideoObject", "name": f"Clip {n}", "url": f"/w/clip{n}"} for n in range(3)]
    url = page(site, "/list", json_ld({"@type": "ItemList", "itemListElement": [{"item": i} for i in items]}))
    entries = crawl.catalog_page(url, False)
    assert [e.title for e in entries] == ["Clip 0", "Clip 1", "Clip 2"]
    assert [e.url for e in entries] == [site.url(f"/w/clip{n}") for n in range(3)]


def test_videos_sharing_the_page_url_keep_only_the_first(site):
    url = page(site, "/w/same", json_ld([{"@type": "VideoObject", "name": "A"}, {"@type": "VideoObject", "name": "B"}]))
    assert [e.title for e in crawl.catalog_page(url, False)] == ["A"]


def test_open_graph_fallback_and_iframes(site):
    og = page(site, "/w/og", head='<meta property="og:type" content="video.other"><meta property="og:title" '
              'content="OG Title"><meta property="og:image" content="/thumb.jpg">')
    assert crawl.catalog_page(og, False)[0].title == "OG Title"
    frames = page(site, "/w/frames", '<iframe src="https://www.youtube.com/embed/9zBsdzdE4sM" title="Cats"></iframe>'
                  '<iframe src="https://player.vimeo.com/video/123456"></iframe><iframe src="https://ads.example/x"></iframe>')
    found = crawl.catalog_page(frames, False)
    assert {(e.provider, e.title) for e in found} == {("YouTube", "Cats"), ("Vimeo", "Page (video 2)")}


def test_direct_video_tag_needs_include_media(site):
    url = page(site, "/w/tag", '<video src="/media/a.mp4"></video>', title="Direct")
    assert crawl.catalog_page(url, False) == []
    assert crawl.catalog_page(url, True)[0].preview == site.url("/media/a.mp4")


@pytest.mark.parametrize("markup", [
    '<script type="application/ld+json">{not json</script>',
    '<script type="application/ld+json">' + "[" * 5000 + "]" * 5000 + "</script>",
    '<script type="application/ld+json">{"@type":"VideoObject","name":null}</script>',
    "<div><<<>>><title></title><meta property='og:title'>",
])
def test_malformed_markup_never_crashes(site, markup):
    assert crawl.catalog_page(page(site, "/w/bad", markup), True) == []


def test_unicode_bom_and_odd_charsets(site):
    body = ("﻿" + html(json_ld({"@type": "VideoObject", "name": "日本語 ビデオ 🎬"}))).encode("utf-8")
    site.add("/w/u", body, ctype="text/html; charset=utf-8")
    assert crawl.catalog_page(site.url("/w/u"), False)[0].title == "日本語 ビデオ 🎬"
    site.add("/w/x", "<title>x</title>".encode(), ctype="text/html; charset=no-such-charset")
    assert crawl.catalog_page(site.url("/w/x"), False) == []


# ----------------------------------------------------------------- robots.txt
def test_robots_disallow_blocks_fetch_and_page_is_never_requested(site):
    site.robots("User-agent: *\nDisallow: /private/\n")
    page(site, "/private/secret", json_ld(VIDEO))
    with pytest.raises(ValueError, match="robots.txt"):
        crawl.read_page(site.url("/private/secret"))
    assert "/private/secret" not in site.paths_hit()
    page(site, "/public/ok", json_ld(VIDEO))
    assert crawl.catalog_page(site.url("/public/ok"), False)


def test_robots_rules_for_our_agent_wildcards_and_allow(site):
    site.robots("User-agent: Molecule\nDisallow: /\nAllow: /open/\n\nUser-agent: *\nAllow: /\n")
    page(site, "/open/a", json_ld(VIDEO))
    page(site, "/closed/a", json_ld(VIDEO))
    assert crawl.catalog_page(site.url("/open/a"), False)
    with pytest.raises(ValueError, match="robots.txt"):
        crawl.read_page(site.url("/closed/a"))
    robots.clear_cache()
    site.robots("User-agent: *\nDisallow: /*.json$\nDisallow: /tmp*\n")
    assert not robots.allows(site.url("/x/data.json"))
    assert not robots.allows(site.url("/tmp123"))
    assert robots.allows(site.url("/x/data.jsonx"))


@pytest.mark.parametrize(("status", "allowed"), [(404, True), (410, True), (401, False), (403, False)])
def test_robots_status_handling(site, status, allowed):
    site.add("/robots.txt", "nope", status=status)
    assert robots.allows(site.url("/anything")) is allowed


def test_robots_server_error_is_reported_not_ignored(site):
    site.add("/robots.txt", "boom", status=500)
    page(site, "/w/1", json_ld(VIDEO))
    with pytest.raises(HTTPError) as caught:
        crawl.read_page(site.url("/w/1"))
    assert failure_reason(caught.value) == "HTTP 500"


def test_robots_is_cached_for_an_hour(site):
    site.robots("User-agent: *\nAllow: /\n")
    page(site, "/w/1", json_ld(VIDEO))
    for _ in range(3):
        crawl.read_page(site.url("/w/1"))
    assert site.paths_hit().count("/robots.txt") == 1


def test_crawl_delay_is_honoured_and_capped(site):
    site.robots("User-agent: *\nCrawl-delay: 3\n")
    assert robots.delay(site.url("/")) == 3.0
    robots.clear_cache()
    site.robots("User-agent: *\nCrawl-delay: 999\n")
    assert robots.delay(site.url("/")) == robots.MAX_DELAY
    robots.clear_cache()
    site.robots("User-agent: *\nAllow: /\n")
    assert robots.delay(site.url("/")) == 0.5


def test_robots_sitemaps_only_same_site(site):
    site.robots(f"Sitemap: {site.url('/sm.xml')}\nSitemap: https://elsewhere.example/sm.xml\nSitemap: http://x/insecure.xml\n")
    assert robots.sitemaps(site.url("/")) == [site.url("/sm.xml")]


def test_requests_identify_the_crawler(site):
    page(site, "/w/1", json_ld(VIDEO))
    crawl.read_page(site.url("/w/1"))
    agents = {headers.get("User-Agent") for _, headers in site.hits}
    assert agents == {"Molecule/2.0"}


# ----------------------------------------------------------------- age gates and content problems
def test_age_verification_page_is_reported_not_bypassed(site):
    page(site, "/gate", "<h1>Age verification required</h1><p>Are you over 18?</p>", title="Age verification")
    with pytest.raises(crawl.AgeVerificationRequired):
        crawl.read_page(site.url("/gate"))
    page(site, "/fine", "<h1>Verification of results</h1>")
    assert crawl.read_page(site.url("/fine"))


def test_non_html_oversized_and_empty_bodies(site):
    site.add("/img", b"\x89PNG", ctype="image/png")
    with pytest.raises(ValueError, match="not an HTML page"):
        crawl.read_page(site.url("/img"))
    site.add("/big", b"<p>" + b"x" * (5 * 1024 * 1024))
    with pytest.raises(ValueError, match="4 MiB"):
        crawl.read_page(site.url("/big"))
    site.add("/empty", b"")
    assert crawl.catalog_page(site.url("/empty"), True) == []


# ----------------------------------------------------------------- redirects
def test_same_site_redirect_is_followed_and_reported_under_original_url(site):
    page(site, "/new", json_ld({"@type": "VideoObject", "name": "Moved"}))
    site.add("/old", "", status=301, headers={"Location": "/new"})
    entry = crawl.catalog_page(site.url("/old"), False)[0]
    assert entry.title == "Moved" and entry.url == site.url("/old")


def test_redirect_off_site_http_or_to_loop_is_refused(site):
    site.add("/off", "", status=302, headers={"Location": site.alias("/new")})
    with pytest.raises(HTTPError) as caught:
        crawl.read_page(site.url("/off"))
    assert "redirected" in failure_reason(caught.value)
    site.add("/insecure", "", status=302, headers={"Location": "http://localhost/x"})
    with pytest.raises(HTTPError):
        crawl.read_page(site.url("/insecure"))
    site.add("/loop-a", "", status=302, headers={"Location": "/loop-b"})
    site.add("/loop-b", "", status=302, headers={"Location": "/loop-a"})
    with pytest.raises(HTTPError):
        crawl.read_page(site.url("/loop-a"))


def test_redirect_into_a_robots_blocked_path_is_refused(site):
    site.robots("User-agent: *\nDisallow: /secret\n")
    site.add("/go", "", status=302, headers={"Location": "/secret"})
    page(site, "/secret", json_ld(VIDEO))
    with pytest.raises(ValueError, match="robots.txt"):
        crawl.read_page(site.url("/go"))
    assert "/secret" not in site.paths_hit()


# ----------------------------------------------------------------- flaky network
def test_transient_503_with_retry_after_is_retried(site):
    ok = page(site, "/w/1", json_ld(VIDEO))
    waits = []
    netsafe.sleep = waits.append
    flaky = site.add("/w/1", "busy", status=503, headers={"Retry-After": "2"}, repeat=1)
    flaky.then = crawl_route(site, json_ld(VIDEO))
    assert crawl.catalog_page(ok, False)
    assert waits == [2.0]
    assert site.paths_hit().count("/w/1") == 2


def crawl_route(site, body):
    from sim import Route
    return Route(body=html(body))


def test_permanent_errors_are_not_retried(site):
    site.add("/gone", "x", status=404)
    site.add("/forbidden", "x", status=403)
    for path in ("/gone", "/forbidden"):
        with pytest.raises(HTTPError):
            crawl.read_page(site.url(path))
        assert site.paths_hit().count(path) == 1


def test_retries_give_up_after_the_limit(site):
    site.add("/down", "x", status=500)
    with pytest.raises(HTTPError) as caught:
        crawl.read_page(site.url("/down"))
    assert failure_reason(caught.value) == "HTTP 500"
    assert site.paths_hit().count("/down") == 2          # first try + 1 retry (retries=1 in tests)


def test_slow_server_times_out_with_a_clear_reason(site, cfg):
    cfg.request_timeout, cfg.retries = 0.4, 0
    site.add("/slow", html("x"), delay=1.5)
    with pytest.raises((TimeoutError, URLError)) as caught:
        crawl.read_page(site.url("/slow"))
    assert failure_reason(caught.value) == "request timed out"


def test_connection_cut_mid_body_is_a_network_error(site):
    site.add("/cut", html("x" * 5000), drop_after=100)
    with pytest.raises(OSError) as caught:
        crawl.read_page(site.url("/cut"))
    assert failure_reason(caught.value) == "connection broke before the response finished"


def test_unreachable_host_and_bad_certificate(site, monkeypatch):
    with pytest.raises(OSError) as caught:
        crawl.read_page("https://localhost:1/")
    assert failure_reason(caught.value) == "network connection failed"
    page(site, "/w/1", json_ld(VIDEO))
    monkeypatch.setattr(netsafe, "client_context", ssl.create_default_context())   # system roots only
    with pytest.raises(OSError) as bad:
        crawl.read_page(site.url("/w/1"))
    assert site.paths_hit().count("/w/1") == 0
    assert failure_reason(bad.value) == "network connection failed"


# ----------------------------------------------------------------- private networks
def test_private_hosts_refused_unless_allowed(site, cfg):
    cfg.allow_private_hosts = False
    page(site, "/w/1", json_ld(VIDEO))
    with pytest.raises(ValueError, match="not publicly routable"):
        crawl.read_page(site.url("/w/1"))
    assert site.hits == []
    for bad in ("http://example.com/", "https://user:pw@example.com/", "ftp://example.com/", "https:///x",
                "https://exa mple.com/", "javascript:alert(1)", "https://example.com/\x00", "x" * 3000):
        with pytest.raises(ValueError):
            crawl.read_page(bad)


def test_dns_rebinding_between_check_and_connect_is_caught(site, cfg, monkeypatch):
    """The name looks public when checked, but the socket actually reaches loopback."""
    cfg.allow_private_hosts = False
    monkeypatch.setattr(netsafe, "require_public_host", lambda url: None)
    monkeypatch.setattr("molecule.crawl.require_public_host", lambda url: None)
    monkeypatch.setattr("molecule.robots.require_public_host", lambda url: None)
    page(site, "/w/1", json_ld(VIDEO))
    with pytest.raises(ValueError, match="not publicly routable"):
        crawl.read_page(site.url("/w/1"))


# ----------------------------------------------------------------- sitemaps
def urlset(*urls, stamps=None):
    rows = "".join(f"<url><loc>{u}</loc>" + (f"<lastmod>{stamps[u]}</lastmod>" if stamps and u in stamps else "")
                   + "</url>" for u in urls)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'


def test_sitemap_filters_by_prefix_host_and_fragments(site):
    mine = [site.url(f"/watch/{n}") for n in range(3)]
    site.add("/sm.xml", urlset(*mine, site.url("/about"), site.alias("/watch/x"), "https://other.example/watch/y",
                               site.url("/watch/f#frag"), "http://insecure/watch/z"), ctype="application/xml")
    assert set(crawl.discover_sitemap(site.url("/sm.xml"), "/watch/")) == set(mine)


def test_sitemap_index_gzip_and_ordering(site):
    a, b = site.url("/watch/a"), site.url("/watch/b")
    site.add("/index.xml", '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
             f'<sitemap><loc>{site.url("/s1.xml.gz")}</loc></sitemap><sitemap><loc>{site.url("/s2.xml")}</loc></sitemap>'
             "</sitemapindex>", ctype="application/xml")
    site.add("/s1.xml.gz", gzip.compress(urlset(a, stamps={a: "2024-01-01"}).encode()), ctype="application/gzip")
    site.add("/s2.xml", urlset(b, stamps={b: "2025-06-01"}), ctype="application/xml")
    pages = crawl.discover_sitemap(site.url("/index.xml"), "/watch/")
    assert pages == {a: "2024-01-01", b: "2025-06-01"}
    assert crawl.next_discovery_pages(pages, 5) == [b, a]            # newest first


def test_unchecked_pages_come_before_visited_ones(site):
    pages = {f"https://x.example/watch/{n}": f"2025-01-0{n}" for n in range(1, 4)}
    crawl.record_visits([("https://x.example/watch/3", time.time())])
    assert crawl.next_discovery_pages(pages, 3) == ["https://x.example/watch/2", "https://x.example/watch/1",
                                                    "https://x.example/watch/3"]
    assert crawl.next_discovery_pages(pages, 1) == ["https://x.example/watch/2"]


@pytest.mark.parametrize(("name", "body", "message"), [
    ("doctype", b'<!DOCTYPE foo [<!ENTITY x "y">]><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>',
     "document type"),
    ("huge", b"<urlset>" + b"<!-- -->" * 400000 + b"</urlset>", "size limit"),
    ("wrong-root", b"<html/>", "sitemap index or URL set"),
])
def test_hostile_sitemaps_are_rejected(site, name, body, message):
    site.add(f"/{name}.xml", body, ctype="application/xml")
    with pytest.raises(ValueError, match=message):
        crawl.discover_sitemap(site.url(f"/{name}.xml"), "/watch/")


def test_broken_or_gzip_bomb_sitemaps_fail_cleanly(site):
    site.add("/broken.xml", b"<urlset><url>", ctype="application/xml")
    with pytest.raises(Exception) as caught:
        crawl.discover_sitemap(site.url("/broken.xml"), "/watch/")
    assert failure_reason(caught.value) == "sitemap XML could not be read"
    site.add("/bomb.xml.gz", gzip.compress(b"<urlset>" + b" " * (30 * 1024 * 1024) + b"</urlset>"))
    with pytest.raises(ValueError, match="size limit"):
        crawl.discover_sitemap(site.url("/bomb.xml.gz"), "/watch/")
    site.add("/notgz.xml.gz", b"\x1f\x8bgarbage")
    with pytest.raises(ValueError, match="decompressed"):
        crawl.discover_sitemap(site.url("/notgz.xml.gz"), "/watch/")


def test_sitemap_index_loop_terminates(site):
    site.add("/loop.xml", '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
             f'<sitemap><loc>{site.url("/loop.xml")}</loc></sitemap></sitemapindex>', ctype="application/xml")
    assert crawl.discover_sitemap(site.url("/loop.xml"), "/watch/") == {}
    assert site.paths_hit().count("/loop.xml") == 1


# ----------------------------------------------------------------- feeds
def feed_entry(**overrides):
    return {"title": "T", "provider": "P", "url": "https://p.example/t", **overrides}


def test_feed_from_file_and_https(site, tmp_path):
    good = tmp_path / "feed.json"
    good.write_text(json.dumps([feed_entry(preview="https://p.example/t.mp4", free=True,
                                           thumbnailUrl="https://p.example/t.jpg")]))
    entry = crawl.read_feed(str(good))[0]
    assert (entry.free, entry.preview, entry.poster) == (True, "https://p.example/t.mp4", "https://p.example/t.jpg")
    site.add("/feed.json", json.dumps([feed_entry()]), ctype="application/json")
    assert crawl.read_feed(site.url("/feed.json"))[0].title == "T"


@pytest.mark.parametrize("payload", [
    {"not": "a list"}, [1], [feed_entry(title="")], [feed_entry(url="http://insecure.example/")],
    [feed_entry(free="yes")], [feed_entry(preview="http://x/y.mp4")], [feed_entry(title="x" * 201)],
    [feed_entry()] * 1001,
])
def test_invalid_feeds_are_rejected(tmp_path, payload):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        crawl.read_feed(str(path))


def test_feed_size_limit_and_redirect_refusal(site, tmp_path):
    path = tmp_path / "big.json"
    path.write_text(json.dumps([feed_entry(title="é" * 100)] * 1) + " " * (1024 * 1024))
    with pytest.raises(ValueError, match="1 MiB"):
        crawl.read_feed(str(path))
    site.add("/f.json", "", status=302, headers={"Location": "/real.json"})
    with pytest.raises(HTTPError):
        crawl.read_feed(site.url("/f.json"))


# ----------------------------------------------------------------- listings and portals
def test_listing_follows_next_links_but_never_loops(site):
    site.add("/l1", html('<a href="/watch/1">1</a><link rel="next" href="/l2">'))
    site.add("/l2", html('<a href="/watch/2">2</a><a rel="next" href="/l3">n</a>'))
    site.add("/l3", html('<a href="/watch/3">3</a><link rel="next" href="/l1">'))
    links = crawl.read_listing(site.url("/l1"))
    assert [u.rsplit("/", 1)[-1] for u in links.urls if "/watch/" in u] == ["1", "2", "3"]
    assert site.paths_hit().count("/l1") == 1


def test_portal_maps_navigation_sections_and_reports_failures(site):
    site.add("/", html('<nav><a href="/movies">Movies</a><a href="/broken">Broken</a><a href="/watch/zzz">Skip</a></nav>'
                       '<a href="/watch/home1">h</a>'))
    site.add("/movies", html('<a href="/watch/m1">m1</a><a href="/other">o</a>'))
    site.add("/broken", "oops", status=500)
    warnings = []
    candidates = crawl.map_portal(site.url("/"), "/watch/", warnings)
    assert set(candidates) == {site.url("/watch/home1"), site.url("/watch/m1"), site.url("/watch/zzz")}
    assert "/watch/zzz" not in site.paths_hit()          # watch links in the menu are not crawled as sections
    assert warnings == ["Broken (HTTP 500)"]
    with db.connect() as conn:
        labels = dict(conn.execute("SELECT url,label FROM portal_sections").fetchall())
    assert labels[site.url("/watch/m1")] == "Movies"


# ----------------------------------------------------------------- storing
def entries(**overrides):
    base = {"title": "Title", "provider": "p.example", "url": "https://p.example/watch/1", "free": False}
    return crawl.Entry(**{**base, **overrides})


def test_store_catalog_inserts_updates_and_keeps_verified(cfg):
    assert crawl.store_catalog([entries(), entries()], verified=True) == 1
    crawl.store_catalog([entries(title="Renamed", preview="https://p.example/a.mp4")], verified=False)
    with db.connect() as conn:
        row = conn.execute("SELECT title,preview,verified_video,private_library FROM links").fetchall()
    assert row == [("Renamed", "https://p.example/a.mp4", 1, 1)]
    crawl.store_catalog([entries(preview=None)])
    with db.connect() as conn:
        assert conn.execute("SELECT preview FROM links").fetchone()[0] == "https://p.example/a.mp4"   # COALESCE keeps it


@pytest.mark.parametrize("bad", [
    {"url": "https://www.pornhub.com/view_video.php?viewkey=1", "provider": "www.pornhub.com"},
    {"title": "Free porn clips"}, {"title": "1080p"}, {"url": "https://p.example/category/funny"},
    {"provider": "xvideos.example"},
])
def test_store_catalog_applies_the_clean_results_rules(bad):
    assert crawl.store_catalog([entries(**bad)]) == 0
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM links").fetchone()[0] == 0


def test_run_import_reports_skipped_sources(site, cfg, tmp_path):
    page(site, "/watch/1", json_ld({"@type": "VideoObject", "name": "One"}))
    cfg.catalog_page = [site.url("/watch/1"), site.url("/watch/missing")]
    count, skipped = crawl.run_import(cfg)
    assert (count, skipped) == (1, 1)
