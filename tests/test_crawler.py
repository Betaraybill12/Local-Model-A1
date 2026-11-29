"""Offline checks of the page, feed and sitemap parsers in server.py, plus its network guards."""
import gzip
import http.client
import io
import json
import time
import urllib.error

import pytest

import server


def meta(html):
    markup = server.VideoMetadata()
    markup.feed(html)
    return markup


def ld(*objects):
    return f'<script type="application/ld+json">{json.dumps(list(objects))}</script>'


# ----------------------------------------------------------------- service link parsing
@pytest.mark.parametrize('url,expected', [
    ('https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'dQw4w9WgXcQ'),
    ('https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=5', 'dQw4w9WgXcQ'),
    ('https://youtu.be/dQw4w9WgXcQ?si=abc', 'dQw4w9WgXcQ'),
    ('https://www.youtube.com/shorts/dQw4w9WgXcQ', 'dQw4w9WgXcQ'),
    ('https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ', 'dQw4w9WgXcQ'),
    ('https://www.youtube.com/watch?v=short', None),
    ('https://evil.example/watch?v=dQw4w9WgXcQ', None),
    ('https://notyoutube.com/watch?v=dQw4w9WgXcQ', None),
    ('javascript:alert(1)', None),
    ('http://[bad', None),
])
def test_youtube_ids(url, expected):
    assert server.youtube_video_id(url) == expected


def test_other_services():
    assert server.vimeo_video('https://vimeo.com/123456789') == ('123456789', None)
    assert server.vimeo_video('https://vimeo.com/123456789/abcdef0123') == ('123456789', 'abcdef0123')
    assert server.vimeo_video('https://player.vimeo.com/video/123456789?h=abcdef0123') == ('123456789', 'abcdef0123')
    assert server.vimeo_video('https://vimeo.com/channels/staffpicks') is None
    assert server.dailymotion_video_id('https://dai.ly/x8abcde') == 'x8abcde'
    assert server.dailymotion_video_id('https://www.dailymotion.com/video/x8abcde') == 'x8abcde'
    assert server.dailymotion_video_id('https://dailymotion.com.evil.example/video/x8abcde') is None
    assert server.archive_item_id('https://archive.org/details/some_item-1') == 'some_item-1'
    assert server.archive_item_id('https://archive.org.evil.example/details/x') is None


def test_canonical_links_and_official_embeds():
    assert server.canonical_video('https://youtu.be/dQw4w9WgXcQ') == ('YouTube', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
    assert server.official_embed('https://youtu.be/dQw4w9WgXcQ') == 'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0'
    assert server.official_embed('https://vimeo.com/123456/abcdef0123') == 'https://player.vimeo.com/video/123456?h=abcdef0123'
    assert server.official_embed('https://example.com/video') is None
    assert server.canonical_video('https://example.com/video') is None


@pytest.mark.parametrize('value,ok', [
    ('https://example.com/a?b=1', True),
    ('http://example.com/', False),
    ('https://user:pw@example.com/', False),
    ('https://example.com/a b', False),
    ('https://example.com/\\evil', False),
    ('https://example.com/' + 'a' * 2000, False),
    ('https:///x', False),
    (None, False),
    (['https://example.com/'], False),
])
def test_public_https_url(value, ok):
    assert server.public_https_url(value) is ok


# --------------------------------------------------------------------- network guards
@pytest.mark.parametrize('address,public', [
    ('93.184.216.34', True), ('2606:4700:4700::1111', True),
    ('127.0.0.1', False), ('10.1.2.3', False), ('192.168.0.9', False), ('169.254.169.254', False),
    ('::1', False), ('fe80::1%eth0', False), ('::ffff:127.0.0.1', False), ('::ffff:93.184.216.34', True),
])
def test_address_is_public(address, public):
    assert server.address_is_public(address) is public


def test_require_public_host_rejects_private_and_unresolvable(monkeypatch):
    monkeypatch.setattr(server.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('10.0.0.5', 0))])
    with pytest.raises(ValueError, match='not publicly routable'):
        server.require_public_host('https://internal.example/')
    monkeypatch.setattr(server.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('93.184.216.34', 0))])
    server.require_public_host('https://fine.example/')
    # a host with one public and one private address is refused: the private one could be used
    monkeypatch.setattr(server.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('93.184.216.34', 0)),
                                                                      (2, 1, 6, '', ('127.0.0.1', 0))])
    with pytest.raises(ValueError):
        server.require_public_host('https://mixed.example/')

    def unresolvable(*a, **k):
        raise OSError

    monkeypatch.setattr(server.socket, 'getaddrinfo', unresolvable)
    with pytest.raises(ValueError, match='could not be resolved'):
        server.require_public_host('https://nowhere.example/')


@pytest.mark.parametrize('peer,blocked', [('127.0.0.1', True), ('10.0.0.8', True), ('::1', True),
                                          ('93.184.216.34', False)])
def test_connect_time_guard_catches_dns_rebinding(monkeypatch, peer, blocked):
    """A name can resolve to a public address when checked and a private one when connected."""
    class Socket:
        closed = False

        def getpeername(self):
            return (peer, 443)

        def close(self):
            self.closed = True

    def fake_connect(self):
        self.sock = Socket()

    monkeypatch.setattr(http.client.HTTPSConnection, 'connect', fake_connect)
    connection = server.GuardedHTTPSConnection('rebind.example')
    if blocked:
        with pytest.raises(ValueError, match='not publicly routable'):
            connection.connect()
        assert connection.sock.closed
    else:
        connection.connect()


def test_private_hosts_flag_disables_the_guard(monkeypatch, allow_private):
    monkeypatch.setattr(http.client.HTTPSConnection, 'connect', lambda self: setattr(self, 'sock', type(
        'S', (), {'getpeername': lambda s: ('127.0.0.1', 443)})()))
    server.GuardedHTTPSConnection('lan.example').connect()


# ------------------------------------------------------------------------- robots.txt
class FakeOpener:
    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def open(self, request, timeout=None):
        self.calls.append(request.full_url)
        outcome = self.handler(request)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return 'https://example.com/'


@pytest.fixture
def robots_env(monkeypatch, allow_private):
    server.robots_cache.clear()
    server.robots_failures.clear()
    yield
    server.robots_cache.clear()
    server.robots_failures.clear()


def test_robots_rules_are_applied_and_cached(monkeypatch, robots_env):
    opener = FakeOpener(lambda r: Body(b'User-agent: *\nDisallow: /private/\nSitemap: https://site.example/sm.xml\n'))
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: opener)
    assert server.robots_allows('https://site.example/watch/1')
    assert not server.robots_allows('https://site.example/private/1')
    assert server.robots_sitemaps('https://site.example/x') == ['https://site.example/sm.xml']
    assert len(opener.calls) == 1                         # one download served all three questions


def test_missing_robots_means_allowed(monkeypatch, robots_env):
    gone = urllib.error.HTTPError('https://s.example/robots.txt', 404, 'Not Found', {}, None)
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: FakeOpener(lambda r: gone))
    assert server.robots_allows('https://s.example/anything')


@pytest.mark.parametrize('failure', [
    urllib.error.HTTPError('https://s.example/robots.txt', 500, 'Server Error', {}, None),
    urllib.error.HTTPError('https://s.example/robots.txt', 403, 'Forbidden', {}, None),
    urllib.error.URLError('connection refused'),
    TimeoutError('slow'),
])
def test_unreadable_robots_is_not_treated_as_permission_and_is_not_retried_at_once(monkeypatch, robots_env, failure):
    opener = FakeOpener(lambda r: failure)
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: opener)
    for _ in range(3):
        with pytest.raises(type(failure)):
            server.robots_allows('https://s.example/page')
    assert len(opener.calls) == 1                         # the failure was remembered, not re-requested
    server.robots_failures['https://s.example'] = (time.monotonic() - 1, failure)   # pause over
    with pytest.raises(type(failure)):
        server.robots_allows('https://s.example/page')
    assert len(opener.calls) == 2


# ----------------------------------------------------------------------- page metadata
def test_page_entries_reads_nested_json_ld(allow_private):
    html = ('<script type="application/ld+json">' + json.dumps({
        '@context': 'https://schema.org',
        '@graph': [
            {'@type': 'VideoObject', 'name': 'One', 'url': 'https://www.site.example/watch/1',
             'contentUrl': '/media/1.mp4', 'thumbnailUrl': 'https://cdn.example/1.jpg',
             'duration': 'PT1M', 'isAccessibleForFree': True, 'description': ' First '},
            {'@type': ['Thing', 'VideoObject'], 'name': 'Two', 'url': 'https://other.example/watch/2'},
            {'@type': 'ItemList', 'itemListElement': [{'item': {'@type': 'VideoObject', 'name': 'Three',
                                                                 'url': '/watch/3'}}]},
            {'@type': 'VideoObject', 'name': '   '},
        ]}) + '</script>')
    entries = server.page_entries(meta(html), 'https://site.example/page', include_media=True)
    by_title = {e[0]: e for e in entries}
    assert set(by_title) == {'One', 'Two', 'Three'}
    one = by_title['One']
    assert one[1:4] == ('www.site.example', 'https://www.site.example/watch/1', True)
    assert one[4] == 'https://site.example/media/1.mp4' and one[5] == 'First' and one[6] == 'PT1M'
    assert by_title['Two'][2] == 'https://site.example/page'              # other site's URL is not trusted
    assert by_title['Three'][2] == 'https://site.example/watch/3'


def test_media_is_only_used_when_the_source_permits_it():
    html = ld({'@type': 'VideoObject', 'name': 'V', 'contentUrl': 'https://cdn.example/v.mp4',
               'embedUrl': 'https://www.youtube.com/embed/dQw4w9WgXcQ'})
    entry = server.page_entries(meta(html), 'https://site.example/v', include_media=False)[0]
    assert entry[4] is None and entry[7] is None
    entry = server.page_entries(meta(html), 'https://site.example/v', include_media=True)[0]
    assert entry[4] == 'https://cdn.example/v.mp4'
    assert entry[7] == 'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0'


def test_foreign_embeds_and_unsafe_media_are_dropped():
    html = ld({'@type': 'VideoObject', 'name': 'V', 'contentUrl': 'http://cdn.example/v.mp4',
               'embedUrl': 'https://tracker.example/player'},
              {'@type': 'VideoObject', 'name': 'W', 'url': 'https://site.example/w',
               'contentUrl': 'https://cdn.example/w.mp4?token=1', 'embedUrl': 'https://site.example/embed/w'})
    first, second = server.page_entries(meta(html), 'https://site.example/v', include_media=True)
    assert first[4] is None and first[7] is None                           # http:// file, third-party embed
    assert second[4] is None                                                # query strings are not stored
    assert second[7] == 'https://site.example/embed/w'                      # same-origin embed is fine


def test_open_graph_fallback():
    html = ('<head><title>Page</title><meta property="og:type" content="video.movie">'
            '<meta property="og:title" content=" Film "><meta property="og:image" content="https://cdn.example/p.jpg">'
            '<meta property="og:video:secure_url" content="https://cdn.example/f.mp4"></head>')
    entry = server.page_entry(html, 'https://site.example/film', include_media=True)
    assert entry[0] == 'Film' and entry[4] == 'https://cdn.example/f.mp4' and entry[8] == 'https://cdn.example/p.jpg'
    assert server.page_entry('<title>Plain page</title>', 'https://site.example/x', include_media=True) is None


def test_catalog_page_finds_embedded_players(monkeypatch):
    html = ('<title>Lecture notes</title><iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ" title="Part 1"></iframe>'
            '<iframe src="https://player.vimeo.com/video/123456"></iframe><iframe src="https://ads.example/x"></iframe>')
    monkeypatch.setattr(server, 'read_page', lambda source: (source, html))
    entries = server.catalog_page('https://site.example/lecture', include_media=False)
    assert [(e[0], e[1], e[2]) for e in entries] == [
        ('Part 1', 'YouTube', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'),
        ('Lecture notes (video 2)', 'Vimeo', 'https://vimeo.com/123456')]


def test_age_check_pages_are_detected_not_bypassed():
    assert server.has_verification_prompt('<title>Age Verification Required</title>')
    assert server.has_verification_prompt('<h1>Verify your age</h1>')
    assert not server.has_verification_prompt('<title>Age of Sail documentary</title>')
    assert not server.has_verification_prompt('<p>Please verify your age</p>')


def test_listing_pages_follow_next_links_on_the_same_site(monkeypatch):
    pages = {
        'https://s.example/list': '<nav><a href="/a">Alpha</a></nav><a href="/watch/1">v</a><a rel="next" href="/list?p=2">n</a>',
        'https://s.example/list?p=2': '<a href="/watch/2">v</a><a rel="next" href="https://evil.example/p3">n</a>',
    }
    monkeypatch.setattr(server, 'read_page', lambda url: (url, pages[url]))
    monkeypatch.setattr(server.time, 'sleep', lambda s: None)
    page = server.read_listing('https://s.example/list')
    assert sorted(u for u in page.urls if '/watch/' in u) == ['https://s.example/watch/1', 'https://s.example/watch/2']
    assert page.menu == {'https://s.example/a': 'Alpha'}
    assert page.next is None                                               # the off-site "next" is ignored


# ------------------------------------------------------------------------- sitemaps
def fake_sitemaps(documents):
    def handler(request):
        if request.full_url not in documents and request.full_url.endswith('/robots.txt'):
            return urllib.error.HTTPError(request.full_url, 404, 'Not Found', {}, None)   # no robots.txt: no rules
        document = documents[request.full_url]
        return Body(document if isinstance(document, bytes) else document.encode())
    return FakeOpener(handler)


def urlset(*entries):
    rows = ''.join(f'<url><loc>{u}</loc>' + (f'<lastmod>{m}</lastmod>' if m else '') + '</url>' for u, m in entries)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'


def test_sitemap_index_is_followed_and_filtered(monkeypatch, allow_private):
    monkeypatch.setattr(server.time, 'sleep', lambda s: None)
    index = ('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
             '<sitemap><loc>https://s.example/sm1.xml</loc></sitemap>'
             '<sitemap><loc>https://elsewhere.example/sm2.xml</loc></sitemap></sitemapindex>')
    opener = fake_sitemaps({
        'https://s.example/index.xml': index,
        'https://s.example/sm1.xml': gzip.compress(urlset(
            ('https://s.example/watch/1', '2024-01-02'), ('https://www.s.example/watch/2', ''),
            ('https://s.example/about', ''), ('https://other.example/watch/3', ''),
            ('http://s.example/watch/4', '')).encode()),
    })
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: opener)
    pages = server.discover_sitemap('https://s.example/index.xml', '/watch/')
    assert pages == {'https://s.example/watch/1': '2024-01-02', 'https://www.s.example/watch/2': ''}
    assert 'https://elsewhere.example/sm2.xml' not in opener.calls


def test_sitemap_with_a_doctype_is_refused(monkeypatch, allow_private):
    bomb = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaa">]><urlset><url><loc>&a;</loc></url></urlset>'
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: fake_sitemaps({'https://s.example/sm.xml': bomb}))
    with pytest.raises(ValueError, match='document type'):
        server.discover_sitemap('https://s.example/sm.xml', '/')


def test_sitemap_of_the_wrong_kind_or_not_https_is_refused(monkeypatch, allow_private):
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: fake_sitemaps({'https://s.example/sm.xml': '<html/>'}))
    with pytest.raises(ValueError, match='sitemap index or URL set'):
        server.discover_sitemap('https://s.example/sm.xml', '/')
    with pytest.raises(ValueError, match='HTTPS'):
        server.discover_sitemap('http://s.example/sm.xml', '/')


# ------------------------------------------------------------------------ catalog store
@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'database', tmp_path / 'library.sqlite3')
    server.init_database()


def entry(title, url, provider='s.example', **extra):
    fields = dict(free=False, preview=None, overview=None, duration=None, embed=None, poster=None) | extra
    return (title, provider, url, fields['free'], fields['preview'], fields['overview'], fields['duration'],
            fields['embed'], fields['poster'])


def rows():
    with server.connect() as conn:
        return conn.execute('SELECT title,url,private_library,verified_video,preview,poster FROM links ORDER BY id').fetchall()


def test_store_catalog_deduplicates_updates_and_keeps_existing_media(db):
    assert server.store_catalog([entry('A', 'https://s.example/watch/1', preview='https://c.example/a.mp4'),
                                 entry('A again', 'https://s.example/watch/1'),
                                 entry('B', 'https://s.example/watch/2')]) == 2
    assert [(r[0], r[4]) for r in rows()] == [('A again', 'https://c.example/a.mp4'), ('B', None)]   # media survives
    server.store_catalog([entry('A (renamed)', 'https://s.example/watch/1', poster='https://c.example/a.jpg')], verified=True)
    stored = {r[1]: r for r in rows()}
    assert len(stored) == 2
    one = stored['https://s.example/watch/1']
    assert one[0] == 'A (renamed)' and one[3] == 1                         # verified
    assert one[4] == 'https://c.example/a.mp4' and one[5] == 'https://c.example/a.jpg'   # preview kept, poster added
    assert all(r[2] == 1 for r in rows())                                  # everything lands in the private library


def test_store_catalog_skips_category_pages(db):
    server.store_catalog([entry('Real video', 'https://s.example/watch/1'),
                          entry('Categories', 'https://s.example/watch/2'),
                          entry('Anything', 'https://s.example/categories/funny')])
    assert [r[0] for r in rows()] == ['Real video']


def test_discovery_prefers_new_then_unvisited_pages(db):
    with server.connect() as conn:
        conn.execute('INSERT INTO sitemap_visits VALUES (?,?)', ('https://s.example/watch/old', 100.0))
    pages = {'https://s.example/watch/old': '2025-01-01', 'https://s.example/watch/a': '2024-01-01',
             'https://s.example/watch/b': '2025-06-01'}
    assert server.next_discovery_pages(pages, 2) == ['https://s.example/watch/b', 'https://s.example/watch/a']


def test_database_upgrade_keeps_general_links_and_archives_the_old_private_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'database', tmp_path / 'old.sqlite3')
    with server.connect() as conn:
        conn.execute('CREATE TABLE links (id INTEGER PRIMARY KEY, title TEXT, provider TEXT, url TEXT, adult INTEGER, free INTEGER, preview TEXT)')
        conn.execute("INSERT INTO links (title,provider,url,adult,free) VALUES ('Keep','YouTube','https://youtu.be/dQw4w9WgXcQ',0,0)")
        conn.execute("INSERT INTO links (title,provider,url,adult,free) VALUES ('Archive','Old','https://old.example/x',1,0)")
    server.init_database()
    server.init_database()                                                  # running it again is harmless
    assert [(r[0], r[2]) for r in rows()] == [('Keep', 0)]
    with server.connect() as conn:
        assert conn.execute('SELECT count(*) FROM legacy_links').fetchone()[0] == 2


# -------------------------------------------------------------------- feeds and subtitles
def write_feed(tmp_path, data):
    path = tmp_path / 'feed.json'
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')
    return str(path)


def test_feed_import_validates_every_entry(tmp_path):
    good = {'title': ' Title ', 'provider': 'Example', 'url': 'https://c.example/1', 'free': True,
            'preview': 'https://m.example/1.mp4', 'thumbnailUrl': 'https://m.example/1.jpg'}
    entries = server.read_feed(write_feed(tmp_path, [good]))
    assert entries == [('Title', 'Example', 'https://c.example/1', True, 'https://m.example/1.mp4',
                        None, None, None, 'https://m.example/1.jpg')]
    for bad in ({**good, 'url': 'http://c.example/1'}, {**good, 'title': ''}, {**good, 'free': 'yes'},
                {**good, 'preview': 'ftp://x/y'}, {**good, 'title': 'x' * 201}, 'not an object'):
        with pytest.raises(ValueError):
            server.read_feed(write_feed(tmp_path, [bad]))
    with pytest.raises(ValueError):
        server.read_feed(write_feed(tmp_path, {'title': 'not a list'}))
    with pytest.raises(ValueError, match='1 MiB'):
        server.read_feed(write_feed(tmp_path, ' ' * (1024 * 1024 + 1)))


def test_subtitle_conversion(tmp_path):
    srt = tmp_path / 'a.srt'
    srt.write_bytes(b'\xef\xbb\xbf1\r\n00:00:01,250 --> 00:00:02,000\r\nHi\r\n')
    assert server.subtitles_as_vtt(srt).decode() == 'WEBVTT\n\n1\n00:00:01.250 --> 00:00:02.000\nHi\n'
    vtt = tmp_path / 'b.vtt'
    vtt.write_text('WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n')
    assert server.subtitles_as_vtt(vtt).decode().startswith('WEBVTT\n\n00:00:01.000')
    huge = tmp_path / 'c.srt'
    huge.write_bytes(b'x' * (2 * 1024 * 1024 + 1))
    with pytest.raises(ValueError):
        server.subtitles_as_vtt(huge)


# ------------------------------------------------------------- polite crawling (Crawl-delay)
def robots_file(monkeypatch, text):
    server.robots_cache.clear()
    server.robots_failures.clear()
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: FakeOpener(lambda r: Body(text.encode())))


@pytest.mark.parametrize('rules,expected', [
    ('User-agent: *\nCrawl-delay: 3\n', 3.0),
    ('User-agent: Molecule\nCrawl-delay: 2.5\n\nUser-agent: *\nCrawl-delay: 9\n', 2.5),
    ('User-agent: *\nCrawl-delay: 120\n', server.MAX_CRAWL_DELAY),      # a huge delay is capped
    ('User-agent: *\nCrawl-delay: 0.1\n', server.MIN_CRAWL_DELAY),      # we never go faster than our floor
    ('User-agent: *\nDisallow: /x\n', server.MIN_CRAWL_DELAY),
])
def test_crawl_delay_follows_robots_txt_within_limits(monkeypatch, robots_env, rules, expected):
    robots_file(monkeypatch, rules)
    assert server.crawl_delay('https://s.example/page') == expected


def test_crawl_delay_falls_back_to_the_floor_when_robots_cannot_be_read(monkeypatch, robots_env):
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: FakeOpener(lambda r: urllib.error.URLError('down')))
    assert server.crawl_delay('https://s.example/page') == server.MIN_CRAWL_DELAY


def test_polite_pause_spaces_requests_per_site(monkeypatch, robots_env):
    robots_file(monkeypatch, 'User-agent: *\nCrawl-delay: 4\n')
    clock, slept = [1000.0], []
    monkeypatch.setattr(server.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(server.time, 'sleep', lambda seconds: (slept.append(seconds), clock.__setitem__(0, clock[0] + seconds)))
    server.host_clock.clear()
    server.polite_pause('https://a.example/1')                  # first request to a site: no wait
    assert slept == []
    server.polite_pause('https://a.example/2')                  # the next one waits out the Crawl-delay
    assert slept == [4.0]
    clock[0] += 10                                              # time passes on its own: no extra wait
    server.polite_pause('https://a.example/3')
    assert slept == [4.0]
    server.polite_pause('https://www.a.example/4')              # www. is the same site
    assert slept == [4.0, 4.0]
    server.polite_pause('https://b.example/1')                  # other sites are independent
    assert slept == [4.0, 4.0]


def test_page_reads_are_paced_and_accept_xhtml(monkeypatch, allow_private):
    paced = []

    class XhtmlBody(Body):
        headers = type('H', (), {'get_content_type': lambda self: 'application/xhtml+xml',
                                 'get_content_charset': lambda self: 'utf-8'})()

    monkeypatch.setattr(server, 'robots_allows', lambda url: True)
    monkeypatch.setattr(server, 'polite_pause', paced.append)
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: FakeOpener(lambda r: XhtmlBody(b'<html><title>x</title></html>')))
    final, document = server.read_page('https://s.example/page')
    assert paced == ['https://s.example/page'] and '<title>x</title>' in document


# ------------------------------------------------------------------ sitemap freshness
@pytest.mark.parametrize('stamp,expected', [
    ('2024-01-02', 1704153600.0), ('2024-01-02T00:00:00Z', 1704153600.0), ('2024-01-02T01:00:00+01:00', 1704153600.0),
    ('2024-01-02T00:00:00', 1704153600.0), ('', None), (None, None), ('yesterday', None), ('2024-13-45', None)])
def test_sitemap_times(stamp, expected):
    assert server.sitemap_time(stamp) == expected


def test_unchanged_pages_are_left_alone_until_the_recheck_interval(db):
    day = 86400
    now = 1_700_000_000.0
    with server.connect() as conn:
        conn.executemany('INSERT INTO sitemap_visits VALUES (?,?)', [
            ('https://s.example/watch/same', now - 5 * day),        # visited after its lastmod -> unchanged
            ('https://s.example/watch/edited', now - 5 * day),      # lastmod is newer than the visit
            ('https://s.example/watch/nostamp', now - 5 * day),     # no lastmod: cannot tell, so it is rechecked
            ('https://s.example/watch/stale', now - 40 * day)])     # unchanged but not looked at for 40 days
    iso = lambda t: __import__('datetime').datetime.fromtimestamp(t, __import__('datetime').timezone.utc).isoformat()  # noqa: E731
    pages = {'https://s.example/watch/same': iso(now - 9 * day), 'https://s.example/watch/edited': iso(now - day),
             'https://s.example/watch/nostamp': '', 'https://s.example/watch/stale': iso(now - 90 * day),
             'https://s.example/watch/new': iso(now - 100 * day)}
    picked = server.next_discovery_pages(pages, 10, now=now)
    assert picked[0] == 'https://s.example/watch/new'                      # never visited comes first
    assert 'https://s.example/watch/same' not in picked
    assert set(picked) == {'https://s.example/watch/new', 'https://s.example/watch/stale',
                           'https://s.example/watch/edited', 'https://s.example/watch/nostamp'}
    assert picked.index('https://s.example/watch/stale') < picked.index('https://s.example/watch/edited')  # longest-unvisited first
    assert server.next_discovery_pages(pages, 2, now=now)[0] == 'https://s.example/watch/new' and len(server.next_discovery_pages(pages, 2, now=now)) == 2


# ----------------------------------------------------------------- scan failure backoff
@pytest.mark.parametrize('failures,seconds', [(0, 3600), (1, 3600), (2, 7200), (3, 14400), (4, 28800), (5, 57600),
                                              (6, 86400), (20, 86400)])
def test_retry_delay_doubles_then_settles_at_a_day(failures, seconds):
    assert server.retry_delay(failures) == seconds


def test_describe_delay():
    assert [server.describe_delay(s) for s in (3600, 7200, 86400)] == ['1 hour', '2 hours', '24 hours']


def source_row(home='https://s.example/'):
    server.save_source(home, '/watch/')
    with server.connect() as conn:
        return conn.execute('SELECT id,url,prefix,listing_cursor,listing_offset FROM auto_sources WHERE url=?', (home,)).fetchone()


def schedule(source_id):
    with server.connect() as conn:
        return conn.execute('SELECT status,next_run,failures FROM auto_sources WHERE id=?', (source_id,)).fetchone()


def test_failing_sources_back_off_and_recover(db):
    source = source_row()
    seen = []
    for expected_hours in (1, 2, 4):
        before = time.time()
        server.record_scan_result(source, 'Site check failed: HTTP 503.', 'failed')
        status, next_run, failures = schedule(source[0])
        seen.append(failures)
        assert status.endswith(f'Retrying in {expected_hours} hour' + ('' if expected_hours == 1 else 's') + '.')
        assert next_run == pytest.approx(before + expected_hours * 3600, abs=5)
    assert seen == [1, 2, 3]
    server.record_scan_result(source, 'Video Finder found or refreshed 4 videos.', 'ok')
    status, next_run, failures = schedule(source[0])
    assert failures == 0 and 'Retrying' not in status and next_run == pytest.approx(time.time() + 3600, abs=5)


def test_paused_and_removed_sources(db):
    source = source_row()
    server.record_scan_result(source, 'Age verification required.', 'failed')
    server.record_scan_result(source, 'Age verification required.', 'paused')
    status, next_run, failures = schedule(source[0])
    assert next_run == -1 and failures == 1                         # waits for the user; the count is untouched
    with server.connect() as conn:
        conn.execute('DELETE FROM auto_sources WHERE id=?', (source[0],))
    server.record_scan_result(source, 'finished after removal', 'ok')   # must not raise or resurrect anything


def test_reddit_failures_count_as_failures(db, monkeypatch):
    from finder import reddit_source
    monkeypatch.setattr(server, 'robots_allows', lambda url: True)

    def refuse(*a, **k):
        raise RuntimeError('Reddit is rate-limiting requests. Try again in about 30 seconds.')

    monkeypatch.setattr(reddit_source, 'fetch_listing', refuse)
    with pytest.raises(server.ScanFailed, match='rate-limiting'):
        server.sync_source('https://www.reddit.com/r/videos/top/?t=week', '/')


def test_upgrade_adds_the_failure_counter_to_an_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'database', tmp_path / 'old.sqlite3')
    with server.connect() as conn:
        conn.execute("CREATE TABLE auto_sources (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE NOT NULL, prefix TEXT NOT NULL, "
                     "next_run REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'Queued')")
        conn.execute("INSERT INTO auto_sources (url,prefix) VALUES ('https://keep.example/','/')")
    server.init_database()
    with server.connect() as conn:
        assert conn.execute('SELECT url,failures FROM auto_sources').fetchall() == [('https://keep.example/', 0)]
