"""The features added by the GPT version: private downloads, the download folder, poster sidecars, deleting a
local video, the Swipe stream endpoint, removing an Explore source, the CSP fix for CRLF pages and the
site-specific listing parsers. Network access is replaced by fakes; nothing here touches a real site."""
import hashlib
import io
import json
import re
import urllib.error
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from conftest import PIN

import server
from finder import site_scraper

SETTINGS = {'X-Molecule-Request': 'settings'}
MP4 = b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom' + b'v' * 200
JPEG = b'\xff\xd8\xff\xe0' + b'j' * 100
PNG = b'\x89PNG\r\n\x1a\n' + b'p' * 100
WEBP = b'RIFF\x00\x00\x00\x00WEBP' + b'w' * 100
VIDEO_URL = 'https://media.example/clip.mp4'


class Reply(io.BytesIO):
    def __init__(self, body, status=200, headers=None):
        super().__init__(body)
        self.status, self.headers = status, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def network(monkeypatch, handler):
    """Answer every crawler request with handler(request) -> Reply or an exception to raise; returns the log."""
    log = []

    class Opener:
        def open(self, request, timeout=None):
            log.append(request.full_url)
            outcome = handler(request)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(server, 'crawl_opener', lambda *handlers: Opener())
    return log


@pytest.fixture
def online(allow_private, monkeypatch):
    return lambda handler: network(monkeypatch, handler)


def private_link(app, url=VIDEO_URL, title='Clip', provider='media.example', **extra):
    app.json('POST', '/api/links', {'title': title, 'provider': provider, 'url': url, 'private_library': True, **extra}, pin=PIN)
    return next(link for link in links(app) if link['url'] == url)


def links(app):
    return app.json('GET', '/api/library?private_library=1', pin=PIN)[1]['links']


def library(app):
    return app.json('GET', '/api/library?private_library=1', pin=PIN)[1]


def download(app, link_id, **kwargs):
    kwargs.setdefault('headers', SETTINGS)
    kwargs.setdefault('pin', PIN)
    return app.json('POST', '/api/private/download', {'id': link_id, 'private_library': True}, **kwargs)


def named(url):
    return 'Molecule-' + hashlib.sha256(url.encode()).hexdigest() + '.mp4'


# ======================================================================================= downloads
def test_a_direct_mp4_is_saved_listed_and_playable(app, media_dirs, online):
    log = online(lambda request: Reply(MP4, headers={'Content-Length': str(len(MP4))}))
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 200 and data['id'] == server.media_id(True, named(VIDEO_URL)), data
    saved = media_dirs[1] / named(VIDEO_URL)
    assert saved.read_bytes() == MP4 and not list(media_dirs[1].glob('*.part'))      # no temporary file is left behind
    assert log == [VIDEO_URL]
    after = library(app)
    entry = next(item for item in after['links'] if item['id'] == link['id'])
    assert entry['local_id'] == data['id'] and entry['swipe_url'].startswith('/play/')
    assert [f['title'] for f in after['files']] == ['Clip']                          # the saved copy carries the link's title
    assert app.request('GET', entry['swipe_url'])[2] == MP4                          # and plays through the signed link
    assert download(app, link['id'])[0] == 200 and log == [VIDEO_URL]                 # a second request downloads nothing


def test_download_needs_the_pin_the_settings_header_and_a_real_private_https_link(app, online):
    online(lambda request: Reply(MP4))
    link = private_link(app)
    assert download(app, link['id'], pin=None)[0] == 403
    assert download(app, link['id'], headers={})[0] == 403
    assert download(app, 'x')[0] == 400 and download(app, True)[0] == 400 and download(app, 0)[0] == 400
    assert download(app, 99999)[0] == 404
    app.json('POST', '/api/links', {'title': 'Open', 'provider': 'p', 'url': VIDEO_URL.replace('media', 'pub')})
    public = next(item for item in app.json('GET', '/api/library')[1]['links'])
    assert download(app, public['id'])[0] == 404                                     # public links cannot be downloaded
    plain = private_link(app, url='http://media.example/plain.mp4', title='Plain')
    status, data = download(app, plain['id'])
    assert status == 400 and 'HTTPS' in data['error']


@pytest.mark.parametrize('reply,message', [
    (lambda: Reply(b'<html>not a video</html>' + b' ' * 40), 'did not return an MP4'),
    (lambda: Reply(MP4, headers={'Content-Length': '999'}), 'Incomplete'),
    (lambda: Reply(MP4, headers={'Content-Length': '0'}), 'complete MP4'),
    (lambda: Reply(MP4, headers={'Content-Length': str(server.DOWNLOAD_LIMIT + 1)}), 'complete MP4'),
    (lambda: Reply(MP4, status=206), 'complete MP4'),
    (lambda: Reply(b'short'), 'did not return an MP4'),
])
def test_bad_downloads_are_refused_and_leave_nothing_behind(app, media_dirs, online, reply, message):
    online(lambda request: reply())
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 400 and message in data['error'], data
    assert list(media_dirs[1].iterdir()) == []


def test_a_download_over_the_size_limit_is_cut_off_even_without_a_content_length(app, media_dirs, online, monkeypatch):
    monkeypatch.setattr(server, 'DOWNLOAD_LIMIT', 100)
    online(lambda request: Reply(MP4))
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 400 and '2 GiB' in data['error'] and list(media_dirs[1].iterdir()) == []


def test_network_failures_are_reported_without_a_traceback_or_leftovers(app, media_dirs, online):
    online(lambda request: urllib.error.URLError('connection reset'))
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 502 and 'Could not finish' in data['error'] and list(media_dirs[1].iterdir()) == []


def test_a_malformed_content_length_does_not_leak_a_python_error(app, online):
    online(lambda request: Reply(MP4, headers={'Content-Length': 'many'}))
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 400 and 'invalid literal' not in data['error']


def test_a_symlink_in_place_of_the_file_is_never_followed(app, media_dirs, online, tmp_path):
    log = online(lambda request: Reply(MP4))
    target = tmp_path / 'elsewhere.mp4'
    target.write_bytes(b'precious')
    (media_dirs[1] / named(VIDEO_URL)).symlink_to(target)
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 400 and 'Invalid download destination' in data['error']
    assert target.read_bytes() == b'precious' and log == []


def test_only_one_download_or_delete_runs_at_a_time(app, online):
    online(lambda request: Reply(MP4))
    link = private_link(app)
    assert server.download_lock.acquire(blocking=False)
    try:
        assert download(app, link['id'])[0] == 409
    finally:
        server.download_lock.release()
    assert download(app, link['id'])[0] == 200


# ============================================================================== the download folder
@pytest.fixture
def quarantine(tmp_path, monkeypatch):
    folder = tmp_path / 'Quarantine'
    folder.mkdir()
    config = tmp_path / 'download-folder.txt'
    config.write_text(str(folder) + '\n', encoding='utf-8')
    monkeypatch.setattr(server, 'DOWNLOAD_CONFIG', config)
    return folder


def test_downloads_can_go_to_a_folder_outside_the_library(app, media_dirs, online, quarantine):
    online(lambda request: Reply(MP4))
    link = private_link(app)
    status, data = download(app, link['id'])
    assert status == 200 and (quarantine / named(VIDEO_URL)).read_bytes() == MP4 and list(media_dirs[1].iterdir()) == []
    assert [f['id'] for f in library(app)['files']] == [data['id']]                  # still shown in the private library
    assert app.request('GET', next(i for i in library(app)['links'])['swipe_url'])[2] == MP4


def test_only_files_this_app_wrote_are_picked_up_from_the_download_folder(app, quarantine):
    good = [quarantine / ('Molecule-' + 'a' * 64 + '.mp4'), quarantine / 'SheeshFans-1234.mp4']
    stray = [quarantine / 'holiday.mp4', quarantine / ('Molecule-' + 'A' * 64 + '.mp4'), quarantine / 'SheeshFans-x.mp4',
             quarantine / 'Molecule-short.mp4', quarantine / 'song.mp3']
    for path in [*good, *stray]:
        path.write_bytes(MP4)
    (quarantine / 'link.mp4').symlink_to(good[0])
    (quarantine / ('Molecule-' + 'b' * 64 + '.mp4')).symlink_to(good[0])
    listed = sorted(f['detail'] for f in library(app)['files'])
    assert listed == sorted(p.name for p in good)
    assert app.json('GET', '/api/library')[1]['files'] == []                         # never in the public library


def test_the_download_folder_setting_is_validated(app, online, tmp_path, monkeypatch):
    online(lambda request: Reply(MP4))
    link = private_link(app)
    config = tmp_path / 'download-folder.txt'
    monkeypatch.setattr(server, 'DOWNLOAD_CONFIG', config)
    config.write_text('relative/folder', encoding='utf-8')
    status, data = download(app, link['id'])
    assert status == 400 and 'absolute path' in data['error']
    config.write_text(str(tmp_path / 'missing'), encoding='utf-8')
    status, data = download(app, link['id'])
    assert status == 400 and 'unavailable' in data['error']
    assert library(app)['files'] == []                                               # a bad setting does not break listing


# ==================================================================================== poster sidecars
def sidecar(media_dirs):
    return (media_dirs[1] / named(VIDEO_URL)).with_suffix('.thumb')


@pytest.mark.parametrize('image,kind', [(JPEG, 'image/jpeg'), (PNG, 'image/png'), (WEBP, 'image/webp')])
def test_a_poster_is_saved_next_to_the_download_and_served_with_a_ticket(app, media_dirs, online, image, kind):
    online(lambda request: Reply(image) if 'poster' in request.full_url else Reply(MP4))
    link = private_link(app, poster='https://media.example/poster.jpg') if False else private_link(app)
    with server.connect() as db:
        db.execute('UPDATE links SET poster=? WHERE id=?', ('https://media.example/poster', link['id']))
    assert download(app, link['id'])[0] == 200
    assert sidecar(media_dirs).read_bytes() == image
    entry = next(i for i in links(app) if i['id'] == link['id'])
    assert entry['poster'].startswith('/posters/') and '?ticket=' in entry['poster']
    status, headers, body = app.request('GET', entry['poster'])
    assert (status, body, headers['content-type']) == (200, image, kind)
    assert app.request('GET', entry['poster'].split('?')[0])[0] == 404               # no ticket
    key = entry['poster'].split('/posters/')[1].split('?')[0]
    video_ticket = entry['swipe_url'].split('ticket=')[1]
    assert app.request('GET', f'/posters/{key}?ticket={video_ticket}')[0] == 404     # a video ticket cannot fetch a poster
    assert app.request('GET', f'/posters/{"0" * 64}?ticket={video_ticket}')[0] == 404


@pytest.mark.parametrize('body', [b'GIF89a' + b'g' * 50, b'<svg xmlns="http://www.w3.org/2000/svg"/>', b'', b'x' * (server.POSTER_LIMIT + 10)])
def test_a_poster_that_is_not_a_small_jpeg_png_or_webp_is_ignored(app, media_dirs, online, body):
    online(lambda request: Reply(body) if 'poster' in request.full_url else Reply(MP4))
    link = private_link(app)
    with server.connect() as db:
        db.execute('UPDATE links SET poster=? WHERE id=?', ('https://media.example/poster', link['id']))
    assert download(app, link['id'])[0] == 200                                         # the video still saves
    assert not sidecar(media_dirs).exists() and not list(media_dirs[1].glob('*.part'))


def test_posters_in_the_public_library_and_symlinked_sidecars_are_not_served(app, media_dirs, tmp_path):
    (media_dirs[0] / 'Open.mp4').write_bytes(MP4)
    (media_dirs[0] / 'Open.thumb').write_bytes(JPEG)
    assert 'poster' not in app.json('GET', '/api/library')[1]['files'][0]            # sidecars are a private-library feature
    (media_dirs[1] / 'Secret.mp4').write_bytes(MP4)
    outside = tmp_path / 'outside.jpg'
    outside.write_bytes(JPEG)
    (media_dirs[1] / 'Secret.thumb').symlink_to(outside)
    assert 'poster' not in library(app)['files'][0]


# ===================================================================================== delete a video
def remove(app, key, **kwargs):
    kwargs.setdefault('headers', SETTINGS)
    return app.json('POST', '/api/local-video/remove', {'id': key, 'permanent': True, **kwargs.pop('body', {})}, **kwargs)


def test_deleting_a_local_video_removes_the_file_and_its_poster(app, media_dirs):
    video = media_dirs[0] / 'Old.mp4'
    video.write_bytes(MP4)
    video.with_suffix('.thumb').write_bytes(JPEG)
    (media_dirs[0] / 'Keep.mp4').write_bytes(MP4)
    key = server.media_id(False, 'Old.mp4')
    assert remove(app, key)[0] == 200
    assert not video.exists() and not video.with_suffix('.thumb').exists()
    assert [f['title'] for f in app.json('GET', '/api/library')[1]['files']] == ['Keep']
    assert remove(app, key)[0] == 404                                                # already gone


def test_deleting_is_guarded(app, media_dirs, tmp_path):
    video = media_dirs[0] / 'Old.mp4'
    video.write_bytes(MP4)
    key = server.media_id(False, 'Old.mp4')
    assert app.json('POST', '/api/local-video/remove', {'id': key}, headers=SETTINGS)[0] == 409           # no "permanent" flag
    assert app.json('POST', '/api/local-video/remove', {'id': key, 'permanent': 'yes'}, headers=SETTINGS)[0] == 409
    assert app.json('POST', '/api/local-video/remove', {'id': key, 'permanent': True})[0] == 403          # no settings header
    for bad in ('../x', 'A' * 64, 5, None):
        assert remove(app, bad)[0] == 400
    (media_dirs[0] / 'Song.mp3').write_bytes(b'ID3')
    assert remove(app, server.media_id(False, 'Song.mp3'))[0] == 404                 # audio is not deletable here
    outside = tmp_path / 'outside.mp4'
    outside.write_bytes(MP4)
    (media_dirs[0] / 'Link.mp4').symlink_to(outside)
    assert remove(app, server.media_id(False, 'Link.mp4'))[0] == 404
    assert video.exists() and outside.exists()
    private = media_dirs[1] / 'Hidden.mp4'
    private.write_bytes(MP4)
    private_key = server.media_id(True, 'Hidden.mp4')
    assert remove(app, private_key, body={'private_library': True})[0] == 403        # the private library needs its PIN
    assert remove(app, private_key, body={'private_library': True}, pin=PIN)[0] == 200 and not private.exists()
    assert remove(app, private_key)[0] == 404                                        # and a public request cannot reach it


# =================================================================================== swipe streaming
def swipe_url(app, link):
    return next(i for i in links(app) if i['id'] == link['id'])['swipe_url']


def test_swipe_redirects_to_the_resolved_media_for_a_signed_link(app, monkeypatch):
    seen = []
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: (seen.append(watch) or 'https://cdn.example/v.mp4', {}))
    monkeypatch.setattr(server, 'require_public_host', lambda url: None)
    link = private_link(app, url='https://video.example/watch/1', title='Watch')
    url = swipe_url(app, link)
    assert re.fullmatch(rf'/swipe-media/{link["id"]}\?ticket=\d+\.[0-9a-f]{{64}}', url)
    status, headers, body = app.request('GET', url)
    assert status == 307 and headers['location'] == 'https://cdn.example/v.mp4' and body == b'' and seen == ['https://video.example/watch/1']
    assert app.request('GET', url, password=None)[0] == 401                          # still behind the sign-in


def test_swipe_links_cannot_be_forged_or_reused_for_another_title(app, monkeypatch):
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: ('https://cdn.example/v.mp4', {}))
    monkeypatch.setattr(server, 'require_public_host', lambda url: None)
    first = private_link(app, url='https://video.example/watch/1', title='One')
    second = private_link(app, url='https://video.example/watch/2', title='Two')
    ticket = swipe_url(app, first).split('?')[1]
    assert app.request('GET', f'/swipe-media/{second["id"]}?{ticket}')[0] == 403
    assert app.request('GET', f'/swipe-media/{first["id"]}')[0] == 403
    assert app.request('GET', f'/swipe-media/{first["id"]}?ticket=1.{"0" * 64}')[0] == 403
    swipe_name = f'swipe:{first["id"]}'
    expired = 'ticket=1.' + server.Handler.ticket(None, swipe_name, '1')
    assert app.request('GET', f'/swipe-media/{first["id"]}?{expired}')[0] == 403      # signed, but long expired
    play_ticket = server.Handler.ticket(None, str(first['id']), '9999999999')
    assert app.request('GET', f'/swipe-media/{first["id"]}?ticket=9999999999.{play_ticket}')[0] == 403   # wrong purpose
    for bad in ('0', '01', 'abc', '1' * 25):
        assert app.request('GET', f'/swipe-media/{bad}?{ticket}')[0] in (403, 404)


def test_swipe_failures_are_answered_not_raised(app, monkeypatch):
    link = private_link(app, url='https://video.example/watch/1')
    url = swipe_url(app, link)
    for failure in (ValueError('no mp4'), OSError('down'), ImportError('yt_dlp')):
        monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch, failure=failure: (_ for _ in ()).throw(failure))
        status, body = app.json('GET', url)
        assert status == 422 and 'No direct MP4' in body['error']
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: ('http://insecure.example/v.mp4', {}))
    assert app.json('GET', url)[0] == 422                                            # an insecure result is refused, not redirected
    for _ in range(2):
        assert server.swipe_resolvers.acquire(blocking=False)
    try:
        assert app.json('GET', url)[0] == 429                                        # at most two resolutions at once
    finally:
        for _ in range(2):
            server.swipe_resolvers.release()


def test_swipe_only_serves_private_https_links(app, monkeypatch):
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: ('https://cdn.example/v.mp4', {}))
    monkeypatch.setattr(server, 'require_public_host', lambda url: None)
    plain = private_link(app, url='http://video.example/watch/1')
    app.json('POST', '/api/links', {'title': 'Open', 'provider': 'p', 'url': 'https://pub.example/v'})
    public = app.json('GET', '/api/library')[1]['links'][0]
    for key in (plain['id'], public['id']):
        ticket = server.Handler.ticket(None, f'swipe:{key}', '9999999999')
        assert app.request('GET', f'/swipe-media/{key}?ticket=9999999999.{ticket}')[0] == 404
    assert 'swipe_url' not in public


def test_files_get_a_playable_swipe_url_in_both_libraries(app, media_dirs):
    (media_dirs[0] / 'Open.mp4').write_bytes(MP4)
    (media_dirs[1] / 'Secret.mp4').write_bytes(MP4)
    public = app.json('GET', '/api/library')[1]['files'][0]
    assert public['swipe_url'] == '/play/' + public['id'] and app.request('GET', public['swipe_url'])[2] == MP4
    private = library(app)['files'][0]
    assert '?ticket=' in private['swipe_url'] and app.request('GET', private['swipe_url'])[2] == MP4
    assert app.request('GET', private['swipe_url'].split('?')[0])[0] == 404
    assert library(app)['files'][0]['swipe_url'] == private['swipe_url']             # stable between refreshes, so the UI does not repaint


# ================================================================================ remove an Explore source
def remove_source(app, name, **kwargs):
    kwargs.setdefault('headers', SETTINGS)
    kwargs.setdefault('pin', PIN)
    return app.json('POST', '/api/explore-source/remove', {'source': name, 'private_library': True}, **kwargs)


def scanned(*hosts):
    server.store_catalog([(f'Video from {h}', h, f'https://{h}/watch/1', False, None, None, None, f'https://www.youtube-nocookie.com/embed/{"a" * 11}', None)
                          for h in hosts], verified=True)


def test_removing_an_explore_source_stops_its_scans_and_hides_its_catalog(app):
    scanned('keep.example', 'gone.example')
    for url in ('https://gone.example/', 'https://www.gone.example/x', 'https://keep.example/'):
        app.json('POST', '/api/auto-sources', {'url': url, 'prefix': '/', 'private_library': True}, pin=PIN, headers=SETTINGS)
    assert remove_source(app, 'www.Gone.example')[0] == 200
    assert {row['provider'] for row in links(app)} == {'keep.example'}
    assert [s['url'] for s in library(app)['sources']] == ['https://keep.example/']
    app.json('POST', '/api/auto-sources', {'url': 'https://gone.example/', 'prefix': '/', 'private_library': True}, pin=PIN, headers=SETTINGS)
    assert {row['provider'] for row in links(app)} == {'keep.example', 'gone.example'}   # adding the site again brings it back


def test_removing_a_source_never_hides_links_you_saved_yourself(app):
    """Saved links and imported feeds share provider names with scanned sites. Hiding by provider name used to make
    them vanish from the Library too, with no way to see, open or remove them."""
    scanned('example.com')
    mine = private_link(app, url='https://example.com/my-own-link', title='Mine', provider='example.com')
    assert remove_source(app, 'example.com')[0] == 200
    visible = {row['title'] for row in links(app)}
    assert visible == {'Mine'}, visible
    assert mine['id'] in {row['id'] for row in links(app)}


def test_removing_a_source_is_guarded(app):
    assert remove_source(app, 'x.example', pin=None)[0] == 403
    assert remove_source(app, 'x.example', headers={})[0] == 403
    for bad in ('', '   ', 5, None, 'x' * 256):
        assert remove_source(app, bad)[0] == 400
    assert app.json('POST', '/api/explore-source/remove', {'source': 'x.example'}, headers=SETTINGS)[0] == 403   # public library


# ===================================================================================== CSP and CRLF
def test_a_page_saved_with_windows_line_endings_gets_the_same_content_security_policy(tmp_path, monkeypatch):
    source = (Path(server.__file__).parent / 'index.html').read_bytes().replace(b'\r\n', b'\n')
    policies = {}
    for name, data in (('lf', source), ('crlf', source.replace(b'\n', b'\r\n')), ('cr', source.replace(b'\n', b'\r'))):
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'index.html').write_bytes(data)
        monkeypatch.setattr(server, 'APP', folder)
        server.page_cache.clear()
        document = server.page_document()
        assert b'\r' not in document['body']
        policies[name] = document['csp']
    assert policies['lf'] == policies['crlf'] == policies['cr'] and 'sha256-' in policies['lf']
    server.page_cache.clear()


# ===================================================================================== site parsers
def soup(html):
    return BeautifulSoup(html, 'html.parser')


WATCH = ('<html><head><meta property="og:title" content="Clip {n}"><meta property="og:type" content="video.other">'
         '<meta property="og:image" content="/thumbs/{n}.jpg"><meta property="video:duration" content="{d}">'
         '<meta property="og:description" content="About {n}"></head><body><h1>Heading {n}</h1></body></html>')


def test_sheeshfans_listing_cards_come_from_verified_watch_pages():
    pages = {f'https://sheeshfans.com/video/{n}/slug-{n}': WATCH.format(n=n, d=d) for n, d in ((111, '125'), (222, '3725'), (333, 'abc'))}
    listing = ('<a href="/video/111/slug-111">a</a><a href="/video/111/slug-111?utm=1">dup</a><a href="/video/222/slug-222">b</a>'
               '<a href="/video/333/slug-333">c</a><a href="/video/444/slug-444">gone</a><a href="https://evil.example/video/555">off-site</a>'
               '<a href="/categories">no</a>')
    fetched = []

    def fetch(url):
        fetched.append(url)
        if url not in pages:
            raise ValueError('404')
        return pages[url], url

    cards = site_scraper.sheeshfans_cards(soup(listing), 'https://sheeshfans.com/videos', fetch)
    assert [(c['title'], c['duration']) for c in cards] == [('Clip 111', '2:05'), ('Clip 222', '1:02:05'), ('Clip 333', '')]
    assert cards[0]['thumb'] == 'https://sheeshfans.com/thumbs/111.jpg' and cards[0]['verified_page'] is True
    assert not any('evil.example' in url or '?utm' in url for url in fetched)


def test_a_sheeshfans_watch_page_is_one_card_and_a_non_video_page_is_none():
    url = 'https://sheeshfans.com/video/99/x'
    one = site_scraper.sheeshfans_cards(soup(WATCH.format(n=99, d='60')), url, lambda u: (_ for _ in ()).throw(AssertionError('no fetch')))
    assert [c['url'] for c in one] == [url]
    assert site_scraper.sheeshfans_cards(soup('<html><body><h1>Nothing</h1></body></html>'), url, None) == []
    assert site_scraper.is_sheeshfans('https://www.sheeshfans.com/x') and not site_scraper.is_sheeshfans('https://sheeshfans.com.evil.example/')


@pytest.mark.parametrize('base,html,expected', [
    ('https://www.xnxx.com/best', '<a href="/video-abc12/some_title"><img src="/t.jpg" alt="A title"></a><a href="/tags/x">t</a>',
     ['https://www.xnxx.com/video-abc12/some_title']),
    ('https://www.fapello.com/videos/', '<a href="/model/123/" title="Model clip"><img data-src="/s.jpg"></a><a href="/model/">no</a>',
     ['https://www.fapello.com/model/123/']),
    ('https://www.fapello.com/', '<a href="/model/123/"><img src="/s.jpg" alt="x"></a>', []),
    ('https://other.example/best', '<a href="/video-abc12/x">v</a>', []),
])
def test_listing_cards_are_limited_to_the_two_supported_hosts(base, html, expected):
    assert [c['url'] for c in site_scraper.listing_cards(soup(html), base)] == expected


def test_listing_cards_ignore_other_hosts_embedded_images_and_untitled_entries():
    html = ('<a href="https://evil.example/video-abc12/x"><img src="/e.jpg" alt="evil"></a>'
            '<a href="/video-aaa/x"><img src="data:image/gif;base64,xx" alt="Has title"></a><a href="/video-bbb/y"></a>')
    cards = site_scraper.listing_cards(soup(html), 'https://www.xnxx.com/best')
    assert [(c['title'], c.get('thumb')) for c in cards] == [('Has title', None)]


def test_page_poster_prefers_social_images_and_refuses_insecure_ones():
    assert site_scraper.page_poster(soup('<meta property="og:image" content="/p.jpg">'), 'https://s.example/v') == 'https://s.example/p.jpg'
    assert site_scraper.page_poster(soup('<video poster="https://c.example/p.png"></video>'), 'https://s.example/v') == 'https://c.example/p.png'
    assert site_scraper.page_poster(soup('<meta property="og:image" content="http://s.example/p.jpg">'), 'https://s.example/v') is None
    assert site_scraper.page_poster(soup('<p>none</p>'), 'https://s.example/v') is None


def test_download_links_a_page_advertises_are_found_but_only_if_https_mp4(monkeypatch):
    page = ('<a href="/files/other.zip" download>zip</a><a href="http://c.example/insecure.mp4" download>x</a>'
            '<a href="/files/clip.mp4" download>Get it</a>')
    monkeypatch.setattr(server, 'read_page', lambda url: ('https://s.example/video/1', page))
    assert server.supported_download_url('https://s.example/video/1') == 'https://s.example/files/clip.mp4'
    monkeypatch.setattr(server, 'read_page', lambda url: (url, '<a href="/watch">Download mp4 from here</a><a href="/a.mp4">no label</a>'))
    assert server.supported_download_url('https://s.example/video/1') is None


def test_the_sheeshfans_mp4_must_come_from_the_site_itself(monkeypatch):
    html = ('<div class="btn-holder"><div class="hidden-box"><a href="https://evil.example/get_file/x.mp4">MP4 720p</a>'
            '<a href="/get_file/1/abc/123/123.mp4/">MP4 480p</a></div></div>')
    monkeypatch.setattr(server, 'read_page', lambda url: ('https://sheeshfans.com/video/123/x', html))
    assert server.supported_sheeshfans_mp4('https://sheeshfans.com/video/123/x') == 'https://sheeshfans.com/get_file/1/abc/123/123.mp4/'
    monkeypatch.setattr(server, 'read_page', lambda url: ('https://sheeshfans.com/video/999/other', html))
    assert server.supported_sheeshfans_mp4('https://sheeshfans.com/video/123/x') is None      # redirected to a different video


def test_download_names_are_stable_and_safe():
    assert server.download_name('https://sheeshfans.com/video/42/slug') == 'SheeshFans-42.mp4'
    assert re.fullmatch(r'Molecule-[a-f0-9]{64}\.mp4', server.download_name('https://a.example/v?x=1&y=../../etc'))
    assert server.download_name('http://a.example/v') is None and server.download_name('javascript:alert(1)') is None
    assert server.download_name('https://a.example/v') == server.download_name('https://a.example/v') != server.download_name('https://a.example/w')


def test_adding_results_on_purpose_undoes_an_earlier_removal(app, monkeypatch):
    scanned('example.com')
    assert remove_source(app, 'example.com')[0] == 200 and links(app) == []
    monkeypatch.setattr(server, 'finder_entries', lambda mode, value: [
        ('Found', 'example.com', 'https://example.com/watch/9', False, None, None, None, f'https://archive.org/embed/{"a" * 6}', None)])
    status, data = app.json('POST', '/api/private/finder', {'mode': 'search', 'value': 'anything', 'private_library': True}, pin=PIN, headers=SETTINGS)
    assert (status, data['count']) == (200, 1)
    assert {row['title'] for row in links(app)} == {'Found'} | {'Video from example.com'}          # the search results can be seen


def test_a_restore_undoes_an_earlier_removal_for_its_providers(app, tmp_path):
    scanned('example.com')
    backup = server.backup_document(True)
    assert remove_source(app, 'example.com')[0] == 200 and links(app) == []
    path = tmp_path / 'b.json'
    path.write_text(json.dumps(backup), encoding='utf-8')
    server.restore_backup(*server.read_backup(path))
    assert len(links(app)) == 1


def test_a_missing_yt_dlp_is_explained_not_blamed_on_the_provider(app, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, 'yt_dlp', None)                                    # makes "import yt_dlp" fail
    with pytest.raises(ValueError, match='needs yt-dlp'):
        server.resolve_provider_mp4('https://video.example/watch/1')


def test_the_page_only_names_endpoints_the_server_has():
    page = (Path(server.__file__).parent / 'index.html').read_text(encoding='utf-8')
    source = Path(server.__file__).read_text(encoding='utf-8')
    for name in set(re.findall(r"'(/api/[a-z/-]+)'", page.split("['/api/settings/providers'")[1].split(']')[0])):
        assert name in source, f'index.html names {name}, which the server does not define'


def test_a_link_that_is_not_a_web_page_falls_back_to_the_extractor_and_ends_in_plain_words(app, media_dirs, online, monkeypatch):
    online(lambda request: Reply(MP4))
    monkeypatch.setattr(server, 'read_page', lambda url: (_ for _ in ()).throw(ValueError('Response is not an HTML page.')))
    asked = []
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: (asked.append(watch) or 'https://cdn.example/v.mp4', {}))
    link = private_link(app, url='https://video.example/file-without-extension', title='Odd')
    status, data = download(app, link['id'])
    assert status == 200 and asked == ['https://video.example/file-without-extension']       # the extractor was tried
    assert (media_dirs[1] / named('https://video.example/file-without-extension')).read_bytes() == MP4
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: (_ for _ in ()).throw(ValueError('yt-dlp could not resolve a downloadable HTTPS MP4 for this video.')))
    other = private_link(app, url='https://video.example/image', title='Image')
    status, data = download(app, other['id'])
    assert status == 400 and 'HTML' not in data['error'] and 'downloadable HTTPS MP4' in data['error']


def test_robots_txt_still_stops_a_download_that_needs_a_page_read(app, online, monkeypatch):
    online(lambda request: Reply(MP4))
    monkeypatch.setattr(server, 'read_page', lambda url: (_ for _ in ()).throw(ValueError('Blocked by robots.txt.')))
    asked = []
    monkeypatch.setattr(server, 'resolve_provider_mp4', lambda watch: (asked.append(watch) or 'https://cdn.example/v.mp4', {}))
    link = private_link(app, url='https://video.example/watch/1')
    status, data = download(app, link['id'])
    assert status == 400 and 'robots.txt' in data['error'] and asked == []                   # the extractor is not used to get around it


@pytest.mark.parametrize('value,key', [('example.com', 'example.com'), ('WWW.Example.COM', 'example.com'), ('example.com:8443', 'example.com'),
                                       ('www.example.com:443', 'example.com'), ('  Example.com  ', 'example.com'), ('On this PC', 'on this pc'),
                                       ('Foo: Bar', 'foo: bar'), ('::1', '::1'), ('', ''), (None, '')])
def test_provider_names_compare_without_www_or_port(value, key):
    assert server.provider_key(value) == key


def test_a_source_with_a_port_and_the_same_site_without_one_are_one_source(app):
    scanned('example.com')
    app.json('POST', '/api/auto-sources', {'url': 'https://example.com:8443/', 'prefix': '/', 'private_library': True}, pin=PIN, headers=SETTINGS)
    assert [s['url'] for s in library(app)['sources']] == ['https://example.com:8443/']
    assert remove_source(app, 'example.com')[0] == 200                                    # the name without the port finds it
    assert library(app)['sources'] == [] and links(app) == []
    app.json('POST', '/api/auto-sources', {'url': 'https://example.com:8443/', 'prefix': '/', 'private_library': True}, pin=PIN, headers=SETTINGS)
    assert len(links(app)) == 1                                                            # saving it again undoes the removal
    assert remove_source(app, 'EXAMPLE.com:8443')[0] == 200 and links(app) == [] and library(app)['sources'] == []


def test_removals_stored_by_the_gpt_version_still_apply(app):
    scanned('example.com')
    with server.connect() as db:
        db.execute("INSERT INTO removed_explore_sources VALUES ('example.com:8443')")    # an older row that included the port
    assert links(app) == []


@pytest.mark.parametrize('raw', ['{path}', '\ufeff{path}', '"{path}"', "'{path}'", '\ufeff"{path}"\r\n', '# where videos go\n\n{path}\n', '  {path}  \n'])
def test_the_download_folder_file_tolerates_notepad_quirks(tmp_path, monkeypatch, raw):
    folder = tmp_path / 'Molecule Quarantine'
    folder.mkdir()
    config = tmp_path / 'download-folder.txt'
    config.write_bytes(raw.format(path=folder).encode('utf-8'))
    monkeypatch.setattr(server, 'DOWNLOAD_CONFIG', config)
    assert server.download_folder() == folder


@pytest.mark.parametrize('raw,message', [('', 'empty'), ('\n  \n# only a comment\n', 'empty'), ('relative\\folder', 'absolute path'), ('"relative"', 'absolute path')])
def test_a_bad_download_folder_file_says_what_to_do(tmp_path, monkeypatch, raw, message):
    config = tmp_path / 'download-folder.txt'
    config.write_text(raw, encoding='utf-8')
    monkeypatch.setattr(server, 'DOWNLOAD_CONFIG', config)
    with pytest.raises(ValueError, match=message):
        server.download_folder()


def test_stale_temporary_files_from_an_interrupted_download_are_cleaned_up(app, media_dirs, online):
    import os
    import time
    online(lambda request: Reply(MP4))
    folder = media_dirs[1]
    old, fresh, unrelated = folder / 'tmpold123.part', folder / 'tmpnew456.part', folder / 'notes.part'
    for path in (old, fresh, unrelated):
        path.write_bytes(b'partial')
    long_ago = time.time() - 3 * 24 * 3600
    os.utime(old, (long_ago, long_ago))
    os.utime(unrelated, (long_ago, long_ago))
    link = private_link(app)
    assert download(app, link['id'])[0] == 200
    assert not old.exists()                                           # stale: removed
    assert fresh.exists() and unrelated.exists()                      # recent (maybe in use) and not ours: left alone
