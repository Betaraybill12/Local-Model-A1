"""Offline checks of the shared finder package: safety rules, search, Reddit and page scraping."""
import io
import json
import sys
import time
import types

import pytest
import requests

from finder import decorate, reddit_source, safety, site_scraper, video_agent
from finder.formatting import format_duration
from video_pages import is_listing


# ------------------------------------------------------------------------ test doubles
class _Raw(io.BytesIO):
    def read(self, n=-1, decode_content=True):          # same signature as urllib3's stream
        return super().read(n)


class FakeResponse:
    def __init__(self, status=200, text='', headers=None, location=None, payload=None):
        self.status_code, self.text = status, text
        self.headers = {'Content-Type': 'text/html', **(headers or {})}
        if location:
            self.headers['Location'] = location
        self.is_redirect = location is not None and status in (301, 302, 303, 307, 308)
        self.encoding = 'utf-8'
        self.raw = _Raw(text.encode())
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'HTTP {self.status_code}', response=self)

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def fresh_safety_state():
    safety._robots.clear()
    safety._hits.clear()
    yield
    safety._robots.clear()
    safety._hits.clear()


@pytest.fixture
def public_hosts(monkeypatch):
    """Treat every http(s) host as public so no DNS lookup is needed."""
    monkeypatch.setattr(safety, 'is_public_url', lambda url: url.startswith(('http://', 'https://')))
    monkeypatch.setattr(site_scraper, 'is_public_url', safety.is_public_url)


def serve(monkeypatch, routes):
    """Replace requests.get with a table of {url: FakeResponse | callable}; returns the log of requests."""
    log = []

    def get(url, **kwargs):
        log.append((url, kwargs))
        outcome = routes[url] if url in routes else FakeResponse(404)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome() if callable(outcome) else outcome

    monkeypatch.setattr(requests, 'get', get)
    return log


# ------------------------------------------------------------------------ query rules
def test_query_rules():
    assert safety.check_query('  css   grid tutorial ') == 'css grid tutorial'
    for bad in ('', '   ', 'x' * 201, 'free porn videos', 'NSFW compilation', 'xxx', 'hentai.compilation', 'free-porn'):
        with pytest.raises(ValueError):
            safety.check_query(bad)
    for fine in ('Essex history', 'analysis of cnn', "assassin's creed", 'Scunthorpe', 'mole rat'):
        assert safety.check_query(fine)


def test_separators_do_not_hide_blocked_words():
    for text in ('nsfw_videos', 'free-porn-clips', 'hentai.compilation'):
        assert safety.looks_adult(text)


def test_blocked_sites_and_results():
    assert safety.is_blocked_host('https://www.pornhub.com/view?x=1')
    assert safety.is_blocked_host('https://xvideos.example.org/a')
    assert not safety.is_blocked_host('https://www.youtube.com/watch?v=1')
    kept, hidden = safety.filter_results([
        {'title': 'CSS Grid', 'url': 'https://youtube.com/watch?v=1', 'description': ''},
        {'title': 'Nude beach', 'url': 'https://youtube.com/watch?v=2', 'description': ''},
        {'title': 'Fine title', 'url': 'https://xnxx.com/v/3', 'description': ''}])
    assert [r['title'] for r in kept] == ['CSS Grid'] and hidden == 2


def test_limits_and_rate_limiter():
    assert safety.clamp_count(500) == safety.MAX_RESULTS_CAP
    assert safety.clamp_count(-3) == 1 and safety.clamp_count('abc') == 12 and safety.clamp_count(None) == 12
    assert not any(safety.rate_limited('a', now=i) for i in range(safety.REQUESTS_PER_MINUTE))
    assert safety.rate_limited('a', now=30)
    assert not safety.rate_limited('b', now=30)
    assert not safety.rate_limited('a', now=200)


# ---------------------------------------------------------------- block-page detection
@pytest.mark.parametrize('code,html', [
    ('captcha', '<div class="g-recaptcha" data-sitekey="x"></div>'),
    ('captcha', '<title>Just a moment...</title>'),
    ('captcha', 'Please verify you are human'),
    ('age_gate', '<h1>Age verification</h1>'),
    ('age_gate', 'Are you over 18? Enter'),
    ('age_gate', 'Adults only. You must be 18'),
    ('login', 'Please sign in to continue'),
    ('login', 'Log in to watch this video'),
    ('blocked', '<h1>Access denied</h1>'),
])
def test_block_pages_are_recognised(code, html):
    assert safety.detect_block(html)[0] == code


def test_block_detection_by_status_and_no_false_alarm():
    assert safety.detect_block('<html><body><h1>My cat videos</h1><video src=a.mp4></video></body></html>') is None
    assert safety.detect_block('<html>hi</html>', 403)[0] == 'blocked'
    assert safety.detect_block('<html>hi</html>', 401)[0] == 'login'
    assert safety.detect_block('<div class="cf-turnstile"></div>', 403)[0] == 'captcha'
    assert all('Open original' in message for _, message, _ in safety._BLOCK_RULES)   # we only ever REPORT


# ------------------------------------------------------------------------- robots.txt
ROBOTS = 'https://a.example/robots.txt'


def test_robots_rules(monkeypatch, public_hosts):
    serve(monkeypatch, {ROBOTS: FakeResponse(200, 'User-agent: *\nDisallow: /private/\n')})
    assert safety.robots_allows('https://a.example/videos/1')
    assert not safety.robots_allows('https://a.example/private/2')


def test_robots_names_us_specifically(monkeypatch, public_hosts):
    serve(monkeypatch, {ROBOTS: FakeResponse(200, f'User-agent: {safety.BOT_NAME}\nDisallow: /\n')})
    assert not safety.robots_allows('https://a.example/x')


@pytest.mark.parametrize('response,allowed', [
    (FakeResponse(404), True),                       # no robots.txt = no restrictions
    (FakeResponse(403), False),                      # the site hides its rules
    (FakeResponse(401), False),
    (FakeResponse(500), False),                      # RFC 9309: an unreachable robots.txt means stay away
    (FakeResponse(503), False),
    (requests.ConnectionError('down'), True),
])
def test_robots_availability(monkeypatch, public_hosts, response, allowed):
    serve(monkeypatch, {ROBOTS: response})
    assert safety.robots_allows('https://a.example/anything') is allowed


def test_robots_redirects_are_followed_but_never_to_private_addresses(monkeypatch):
    monkeypatch.setattr(safety, 'is_public_url', lambda url: 'internal' not in url)
    log = serve(monkeypatch, {
        ROBOTS: FakeResponse(301, location='https://cdn.example/robots.txt'),
        'https://cdn.example/robots.txt': FakeResponse(200, 'User-agent: *\nDisallow: /x\n'),
        'https://b.example/robots.txt': FakeResponse(302, location='http://internal.example/robots.txt'),
    })
    assert not safety.robots_allows('https://a.example/x') and safety.robots_allows('https://a.example/y')
    assert not safety.robots_allows('https://b.example/y')                            # redirect to a private host
    assert all('internal' not in url for url, _ in log)                               # ...which was never contacted
    assert all(kwargs['allow_redirects'] is False for _, kwargs in log)


def test_robots_never_contacts_a_private_host_in_the_first_place(monkeypatch):
    monkeypatch.setattr(safety, 'is_public_url', lambda url: False)
    log = serve(monkeypatch, {})
    assert not safety.robots_allows('http://127.0.0.1:8091/anything')
    assert log == []


def test_robots_are_cached_and_expire(monkeypatch, public_hosts):
    log = serve(monkeypatch, {ROBOTS: FakeResponse(200, 'User-agent: *\nDisallow:\n')})
    assert safety.robots_allows('https://a.example/1') and safety.robots_allows('https://a.example/2')
    assert len(log) == 1
    expires, parser = safety._robots['https://a.example']
    safety._robots['https://a.example'] = (time.monotonic() - 1, parser)
    safety.robots_allows('https://a.example/3')
    assert len(log) == 2


def test_robots_rejects_urls_without_a_host():
    assert not safety.robots_allows('not-a-url')
    assert not safety.robots_allows('/relative/path')


# ------------------------------------------------------------------ public-address check
def test_is_public_url_handles_scope_ids_and_mapped_addresses(monkeypatch):
    def resolves_to(address):
        monkeypatch.setattr(safety.socket, 'getaddrinfo', lambda *a, **k: [(10, 1, 6, '', (address, 0, 0, 0))])
        return safety.is_public_url('https://host.example/')

    assert resolves_to('2606:4700:4700::1111')
    assert not resolves_to('fe80::1%eth0')                   # used to raise ValueError instead of answering
    assert not resolves_to('::ffff:127.0.0.1')               # an IPv4 loopback in disguise
    assert not resolves_to('::1')
    assert not safety.is_public_url('ftp://host.example/') and not safety.is_public_url('https:///x')

    def fail(*a, **k):
        raise OSError

    monkeypatch.setattr(safety.socket, 'getaddrinfo', fail)
    assert not safety.is_public_url('https://nowhere.example/')


# --------------------------------------------------------------------- small helpers
@pytest.mark.parametrize('seconds,text', [(None, ''), (0, ''), (-5, ''), ('x', ''), (5, '0:05'), (65, '1:05'),
                                          (3599, '59:59'), (3600, '1:00:00'), (3700, '1:01:40'), (59.9, '0:59')])
def test_format_duration(seconds, text):
    assert format_duration(seconds) == text


def test_dedupe_recognises_the_same_video_in_different_clothes():
    same = ['https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            'https://youtube.com/watch?v=dQw4w9WgXcQ&list=PL1&t=30s',
            'https://m.youtube.com/watch?v=dQw4w9WgXcQ#comments',
            'https://youtu.be/dQw4w9WgXcQ?si=track',
            'http://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_source=x']
    assert len({video_agent.dedupe_key(u) for u in same}) == 1
    different = ['https://www.youtube.com/watch?v=aaaaaaaaaaa', 'https://www.youtube.com/watch?v=bbbbbbbbbbb',
                 'https://vimeo.com/111', 'https://vimeo.com/222', 'https://site.example/v?id=1', 'https://site.example/v?id=2']
    assert len({video_agent.dedupe_key(u) for u in different}) == len(different)
    rows = [{'url': u, 'title': str(i)} for i, u in enumerate(same + [''])]
    assert [r['title'] for r in video_agent.dedupe(rows)] == ['0']


# --------------------------------------------------------------------------- search
def test_agent_applies_limits_and_filters(monkeypatch):
    seen = {}

    def fake(query, max_results, site, warnings):
        seen.update(max=max_results, query=query)
        return [{'title': 'Good', 'url': 'https://youtube.com/watch?v=1', 'description': ''},
                {'title': 'Naked truth', 'url': 'https://youtube.com/watch?v=2', 'description': ''}]

    monkeypatch.setattr(video_agent, 'search_videos', fake)
    warnings = []
    results = video_agent.run('  python   tips ', 9999, None, False, warnings)
    assert seen == {'max': safety.MAX_RESULTS_CAP, 'query': 'python tips'}
    assert [r['title'] for r in results] == ['Good'] and 'hidden by the safety filter' in warnings[0]
    with pytest.raises(ValueError):
        video_agent.run('hentai', 5, None, False)
    with pytest.raises(ValueError):
        video_agent.run('cats', 5, 'pornhub.com', False)


class FakeClaude:
    def __init__(self, reply):
        self.messages = types.SimpleNamespace(create=lambda **kwargs: types.SimpleNamespace(
            content=[types.SimpleNamespace(type='text', text=reply)]))


@pytest.fixture
def claude(monkeypatch):
    def install(reply):
        module = types.ModuleType('anthropic')
        module.Anthropic = lambda: FakeClaude(reply)
        monkeypatch.setitem(sys.modules, 'anthropic', module)
    return install


CANDIDATES = [{'title': t, 'source': 's', 'description': 'd', 'url': f'https://s.example/{t}'} for t in 'abc']


def test_ranking_keeps_the_valid_entries_of_a_messy_reply(claude):
    claude('Here you go:\n[{"i": 2, "why": "best"}, {"i": 2, "why": "dup"}, {"i": "1"}, {"i": 9}, 7, '
           '{"why": "no index"}, {"i": 0, "why": 5}]\nHope that helps')
    ranked = video_agent.rank_with_claude('q', CANDIDATES)
    assert [(r['title'], r['why']) for r in ranked] == [('c', 'best'), ('a', '')]


def test_a_reply_without_json_falls_back_to_the_unranked_results(claude, monkeypatch):
    claude('Sorry, I cannot do that.')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'test')
    monkeypatch.setattr(video_agent, 'search_videos', lambda *a: list(CANDIDATES))
    warnings = []
    results = video_agent.run('abc', 5, None, True, warnings)
    assert [r['title'] for r in results] == ['a', 'b', 'c'] and 'ranking skipped' in warnings[-1]


# --------------------------------------------------------------------------- Reddit
@pytest.mark.parametrize('text,expected', [
    ('r/funny', ('funny', 'hot', 'day')),
    ('/r/videos/top/?t=week', ('videos', 'top', 'week')),
    ('https://www.reddit.com/r/videos/top/?t=week', ('videos', 'top', 'week')),
    ('old.reddit.com/r/videos/new', ('videos', 'new', 'day')),
    ('r/videos/top', ('videos', 'top', 'all')),
    ('r/videos/top/?t=bogus', ('videos', 'top', 'all')),
    ('https://www.reddit.com/r/videos/comments/abc/title', None),
    ('https://notreddit.com/r/videos', None),
    ('https://example.com', None),
])
def test_reddit_listing_addresses(text, expected):
    assert reddit_source.parse_listing(text) == expected


def post(**fields):
    return {'kind': 't3', 'data': {'title': 'T', 'permalink': '/r/s/comments/1/t/', 'subreddit': 's', 'score': 1234, **fields}}


def test_reddit_posts_become_videos_and_adult_posts_are_left_out(monkeypatch):
    page = {'data': {'after': None, 'children': [
        post(media={'reddit_video': {'fallback_url': 'https://v.redd.it/x/DASH_720.mp4', 'duration': 3725}}),
        post(title='yt', url='https://www.youtube.com/watch?v=dQw4w9WgXcQ'),
        post(title='gifv', url_overridden_by_dest='https://i.imgur.com/a.gifv'),
        post(title='image', url='https://i.redd.it/a.jpg'),
        post(title='adult', over_18=True, url='https://i.imgur.com/b.mp4'),
        {'data': {}}]}}
    log = serve(monkeypatch, {'https://www.reddit.com/r/s/top.json': FakeResponse(payload=page)})
    result = reddit_source.fetch_listing('s', 'top', 'week')
    assert [r['title'] for r in result['results']] == ['T', 'yt', 'gifv']
    assert result['skipped_nsfw'] == 1
    first = result['results'][0]
    assert first['play'] == 'https://v.redd.it/x/DASH_720.mp4' and first['duration'] == '1:02:05'
    assert result['results'][2]['play'] == 'https://i.imgur.com/a.mp4'
    assert log[0][1]['headers']['User-Agent'].startswith('VideoFinder/1.0 (Molecule Discovery')


def test_reddit_rate_limit_says_how_long_to_wait(monkeypatch):
    serve(monkeypatch, {'https://www.reddit.com/r/s/hot.json': FakeResponse(429, headers={'Retry-After': '45'})})
    with pytest.raises(RuntimeError, match='about 45 seconds'):
        reddit_source.fetch_listing('s', 'hot', 'day')
    serve(monkeypatch, {'https://www.reddit.com/r/s/hot.json': FakeResponse(429, headers={'Retry-After': '999999'})})
    with pytest.raises(RuntimeError, match='about 3600 seconds'):              # an absurd value is capped
        reddit_source.fetch_listing('s', 'hot', 'day')


@pytest.mark.parametrize('status,words', [(429, 'refused'), (403, 'refused'), (404, 'Couldn')])
def test_reddit_errors_are_readable(monkeypatch, status, words):
    serve(monkeypatch, {'https://www.reddit.com/r/s/hot.json': FakeResponse(status)})
    with pytest.raises(RuntimeError, match=words):
        reddit_source.fetch_listing('s', 'hot', 'day')


# ---------------------------------------------------------------------- fetching pages
def test_fetch_obeys_robots_and_announces_itself(monkeypatch, public_hosts):
    log = serve(monkeypatch, {
        'https://s.example/robots.txt': FakeResponse(200, 'User-agent: *\nDisallow: /nope\n'),
        'https://s.example/ok': FakeResponse(200, '<html>fine</html>')})
    assert site_scraper.fetch_html('https://s.example/ok') == ('<html>fine</html>', 'https://s.example/ok')
    with pytest.raises(ValueError, match='robots.txt'):
        site_scraper.fetch_html('https://s.example/nope')
    assert [url for url, _ in log if url.endswith('/nope')] == []                  # the page itself was never requested
    agents = {kwargs['headers']['User-Agent'] for _, kwargs in log}
    assert agents == {f'{safety.BOT_NAME}/1.0', f'Mozilla/5.0 (compatible; {safety.BOT_NAME}/1.0)'}


@pytest.mark.parametrize('status,body,code', [(403, '<div class="g-recaptcha"></div>', 'captcha'),
                                              (403, 'nope', 'blocked'), (401, '', 'login'), (429, 'slow down', 'blocked')])
def test_blocked_pages_are_reported_not_bypassed(monkeypatch, public_hosts, status, body, code):
    serve(monkeypatch, {'https://s.example/robots.txt': FakeResponse(404), 'https://s.example/p': FakeResponse(status, body)})
    with pytest.raises(safety.PageBlocked) as caught:
        site_scraper.fetch_html('https://s.example/p')
    assert caught.value.code == code and 'Open original' in caught.value.message
    assert isinstance(caught.value, ValueError)                                     # callers that catch ValueError still work


def test_redirects_are_checked_hop_by_hop(monkeypatch):
    monkeypatch.setattr(safety, 'is_public_url', lambda url: 'internal' not in url)
    monkeypatch.setattr(site_scraper, 'is_public_url', safety.is_public_url)
    log = serve(monkeypatch, {
        'https://s.example/robots.txt': FakeResponse(404),
        'https://s.example/a': FakeResponse(302, location='/b'),
        'https://s.example/b': FakeResponse(302, location='http://internal.example/secret')})
    with pytest.raises(ValueError, match='public'):
        site_scraper.fetch_html('https://s.example/a')
    assert all('internal' not in url for url, _ in log)


def test_redirect_loops_and_non_html_are_refused(monkeypatch, public_hosts):
    serve(monkeypatch, {'https://s.example/robots.txt': FakeResponse(404),
                        'https://s.example/loop': FakeResponse(302, location='/loop'),
                        'https://s.example/file': FakeResponse(200, 'x', headers={'Content-Type': 'application/pdf'})})
    with pytest.raises(ValueError, match='redirects'):
        site_scraper.fetch_html('https://s.example/loop')
    with pytest.raises(ValueError, match='web page'):
        site_scraper.fetch_html('https://s.example/file')


def test_chromium_keeps_its_sandbox_unless_it_cannot_run(monkeypatch):
    monkeypatch.setattr(site_scraper.os, 'geteuid', lambda: 1000, raising=False)
    monkeypatch.delenv('MOLECULE_NO_SANDBOX', raising=False)
    assert site_scraper.chromium_args() == []
    monkeypatch.setenv('MOLECULE_NO_SANDBOX', '1')
    assert site_scraper.chromium_args() == ['--no-sandbox']
    monkeypatch.delenv('MOLECULE_NO_SANDBOX')
    monkeypatch.setattr(site_scraper.os, 'geteuid', lambda: 0, raising=False)
    assert site_scraper.chromium_args() == ['--no-sandbox']


# ------------------------------------------------------------- extraction and listings
def test_extract_videos_from_common_markup():
    html = ('<title>Page</title><iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ" title="Embedded"></iframe>'
            '<video src="/clip.mp4" title="Local clip"></video>'
            '<a href="https://vimeo.com/123456789">Vimeo one</a><a href="/about">About</a>'
            '<meta property="og:video" content="https://cdn.example/og.webm">'
            + '<script type="application/ld+json">' + json.dumps({'@type': 'VideoObject', 'name': 'LD',
                                                                  'contentUrl': 'https://cdn.example/ld.mp4'}) + '</script>')
    found = {v['url']: v['title'] for v in site_scraper.extract_videos(html, 'https://s.example/page')}
    assert found == {'https://www.youtube.com/watch?v=dQw4w9WgXcQ': 'Embedded',
                     'https://s.example/clip.mp4': 'Local clip',
                     'https://vimeo.com/123456789': 'Vimeo one',
                     'https://cdn.example/og.webm': 'Page',
                     'https://cdn.example/ld.mp4': 'LD'}


def test_scrape_finds_the_next_page_on_the_same_site_only():
    html = '<title>L</title><a rel="next" href="https://evil.example/2">n</a><a class="next-page" href="/list?p=2">n</a>'
    page = site_scraper.scrape_site('https://s.example/list', fetch=lambda url: (html, url))
    assert page['next'] == 'https://s.example/list?p=2'


def test_listing_pages_are_not_videos():
    for title, url in [('Categories', 'https://s.example/watch/1'), ('1080p', 'https://s.example/x'),
                       ('Anything', 'https://s.example/category/funny'), ('Anything', 'https://s.example/tags/a/'),
                       ('x', 'https://s.example/search')]:
        assert is_listing(title, url), (title, url)
    assert not is_listing('A film', 'https://s.example/watch/1')


@pytest.mark.parametrize('origin,watch,embed', [
    ('https://www.xvideos.com', '/video.abc123/title', '/embedframe/abc123'),
    ('https://www.xvideos.com', '/video12345/title', '/embedframe/12345'),
    ('https://www.pornhub.com', '/view_video.php?viewkey=abc123', '/embed/abc123'),
    ('https://xhamster.com', '/videos/some-title-xh12345', '/embed/xh12345'),
    ('https://xhamster.com', '/videos/98765', '/embed/98765')])
def test_provider_watch_links_map_to_official_players(origin, watch, embed):
    assert site_scraper.watch_reference(origin + watch)[2] == origin + embed
    assert decorate({'url': origin + watch})['embed'] == origin + embed


@pytest.mark.parametrize('url', ['https://www.pornhub.com/categories', 'https://www.pornhub.com/view_video.php?viewkey=a-b',
                                 'https://www.pornhub.com/view_video.php', 'https://xhamster.com/categories',
                                 'https://www.xvideos.com/tags/x', 'https://evil.example/video.abc123/x',
                                 'ftp://www.xvideos.com/video.abc123/x'])
def test_non_video_provider_urls_are_ignored(url):
    assert site_scraper.watch_reference(url) is None


def test_provider_listing_handles_duplicates_filter_labels_and_embedded_state():
    state = {'layoutPage': {'videoListProps': {'videoThumbProps': [
        {'pageURL': '/videos/from-state-xh777', 'title': 'From state', 'thumbURL': 'https://t.example/s.jpg'},
        {'pageURL': '/videos/bad', 'title': 5}]}}}
    html = ('<a href="/videos/first-xh111" title="1080p"><img data-src="https://t.example/1.jpg"></a>'
            '<a href="/videos/first-xh111">First film</a><a href="/videos/first-xh111?utm=1">dup</a>'
            '<a href="/categories">Categories</a>'
            '<script id="initials-script">window.initials=' + json.dumps(state) + ';</script>')
    cards = site_scraper.scrape_site('https://xhamster.com/', fetch=lambda url: (html, url))['results']
    assert {c['url'] for c in cards} == {'https://xhamster.com/videos/first-xh111', 'https://xhamster.com/videos/from-state-xh777'}
    first = next(c for c in cards if c['url'].endswith('xh111'))
    assert first['title'] == 'First film' and first['thumb'] == 'https://t.example/1.jpg'
    assert next(c for c in cards if c['url'].endswith('xh777'))['title'] == 'From state'
