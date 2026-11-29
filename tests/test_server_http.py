"""End-to-end checks of the Molecule HTTP server: sign-in, the private PIN, playback links,
range requests, subtitles and the saved-link API."""
import base64
import re
import socket
import time

from conftest import PASSWORD, PIN

import server

SETTINGS = {'X-Molecule-Request': 'settings'}


def media_id(private, name):
    return server.media_id(private, name)


# ------------------------------------------------------------------ sign-in and lockout
def test_requires_sign_in(app):
    status, headers, _ = app.request('GET', '/', password=None)
    assert status == 401
    assert headers['www-authenticate'].startswith('Basic')
    assert app.request('GET', '/', password='wrong')[0] == 401


def test_repeated_wrong_passwords_pause_sign_in(app):
    for _ in range(10):
        assert app.request('GET', '/', password='wrong')[0] == 401
    status, headers, _ = app.request('GET', '/')   # even the right password waits out the pause
    assert status == 429 and headers['retry-after'] == '60'


def test_page_has_strict_csp_and_etag(app):
    status, headers, body = app.request('GET', '/')
    assert status == 200 and b'<html' in body.lower()
    csp = headers['content-security-policy']
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert re.search(r"script-src 'sha256-[A-Za-z0-9+/=]+'", csp)       # inline scripts allowed only by hash
    assert 'unsafe-eval' not in csp and "script-src 'unsafe-inline'" not in csp
    assert headers['x-frame-options'] == 'DENY' and headers['x-content-type-options'] == 'nosniff'
    again = app.request('GET', '/', headers={'If-None-Match': headers['etag']})
    assert again[0] == 304


# ------------------------------------------------------------------------ private library
def test_private_library_needs_the_pin(app):
    assert app.json('GET', '/api/library?private_library=1')[0] == 403
    assert app.json('GET', '/api/library?private_library=1', pin='0000')[0] == 403
    status, data = app.json('GET', '/api/library?private_library=1', pin=PIN)
    assert status == 200 and data['private_library'] is True


def test_wrong_pins_are_throttled(app):
    for _ in range(10):
        assert app.json('GET', '/api/library?private_library=1', pin='0000')[0] == 403
    assert app.json('GET', '/api/library?private_library=1', pin=PIN)[0] == 403   # locked for a minute
    server.pin_failures.clear()
    assert app.json('GET', '/api/library?private_library=1', pin=PIN)[0] == 200


def test_pin_section_is_off_without_a_pin(app, monkeypatch):
    monkeypatch.setattr(server, 'pin', '')
    assert app.json('GET', '/api/library?private_library=1', pin='')[0] == 403
    assert app.json('GET', '/api/library')[1]['private_library'] is False


def test_libraries_are_kept_apart(app, media_dirs):
    public, private = media_dirs
    (public / 'Open_Movie.mp4').write_bytes(b'x' * 10)
    (private / 'Secret.mp4').write_bytes(b'y' * 10)
    (public / 'notes.txt').write_text('not media')
    titles = [f['title'] for f in app.json('GET', '/api/library')[1]['files']]
    assert titles == ['Open Movie']
    titles = [f['title'] for f in app.json('GET', '/api/library?private_library=1', pin=PIN)[1]['files']]
    assert titles == ['Secret']


# ----------------------------------------------------------------------- playback links
def test_public_playback_needs_no_ticket(app, media_dirs):
    public, _ = media_dirs
    (public / 'a.mp4').write_bytes(b'0123456789')
    key = media_id(False, 'a.mp4')
    status, data = app.json('POST', '/api/play', {'id': key})
    assert status == 200 and data['url'] == f'/play/{key}'
    assert app.request('GET', data['url'])[2] == b'0123456789'


def test_private_playback_needs_a_valid_ticket(app, media_dirs):
    _, private = media_dirs
    (private / 'p.mp4').write_bytes(b'secret-bytes')
    key = media_id(True, 'p.mp4')
    assert app.json('POST', '/api/play', {'id': key, 'private_library': True})[0] == 403   # no PIN
    status, data = app.json('POST', '/api/play', {'id': key, 'private_library': True}, pin=PIN)
    assert status == 200 and '?ticket=' in data['url']
    assert app.request('GET', data['url'])[2] == b'secret-bytes'
    assert app.request('GET', f'/play/{key}')[0] == 404                             # no ticket
    ticket = data['url'].split('ticket=')[1]
    expiry, signature = ticket.split('.')
    assert app.request('GET', f'/play/{key}?ticket={expiry}.{"0" * 64}')[0] == 404  # forged
    other = media_id(True, 'other.mp4')
    assert app.request('GET', f'/play/{other}?ticket={ticket}')[0] == 404           # ticket is per-file
    past = str(int(time.time()) - 5)
    expired = f'{past}.{server.Handler.ticket(None, key, past)}'
    assert app.request('GET', f'/play/{key}?ticket={expired}')[0] == 404            # properly signed but expired


def test_play_rejects_malformed_ids(app):
    for bad in ('../../etc/passwd', 'A' * 64, 'z' * 64, 'ab', ''):
        assert app.request('GET', f'/play/{bad}')[0] == 404
    assert app.json('POST', '/api/play', {'id': '../x'})[0] == 400


# ------------------------------------------------------------------------ range requests
def test_range_requests(app, media_dirs):
    public, _ = media_dirs
    (public / 'r.mp4').write_bytes(b'0123456789')
    url = f'/play/{media_id(False, "r.mp4")}'
    status, headers, body = app.request('GET', url)
    assert (status, body, headers['accept-ranges']) == (200, b'0123456789', 'bytes')
    status, headers, body = app.request('GET', url, headers={'Range': 'bytes=2-5'})
    assert (status, body, headers['content-range']) == (206, b'2345', 'bytes 2-5/10')
    status, headers, body = app.request('GET', url, headers={'Range': 'bytes=7-'})
    assert (status, body) == (206, b'789')
    status, headers, body = app.request('GET', url, headers={'Range': 'bytes=-3'})
    assert (status, body, headers['content-range']) == (206, b'789', 'bytes 7-9/10')
    status, headers, body = app.request('GET', url, headers={'Range': 'bytes=0-999'})   # end is clamped
    assert (status, body) == (206, b'0123456789')
    for bad in ('bytes=50-', 'bytes=5-2', 'bytes=-', 'items=1-2', 'bytes=1-2,4-5'):
        status, headers, _ = app.request('GET', url, headers={'Range': bad})
        assert status == 416, bad
        assert headers['content-range'] == 'bytes */10'


# --------------------------------------------------------------------------- subtitles
def test_subtitles_are_converted_and_listed(app, media_dirs):
    public, _ = media_dirs
    (public / 'Movie.mp4').write_bytes(b'v')
    (public / 'Movie.srt').write_text('1\n00:00:01,500 --> 00:00:03,000\nHello\n', encoding='utf-8')
    (public / 'Movie.en.vtt').write_text('WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n', encoding='utf-8')
    (public / 'Movie.fr.srt').write_bytes('1\n00:00:01,000 --> 00:00:02,000\nCaf\xe9\n'.encode('cp1252'))
    (public / 'Other.srt').write_text('unrelated', encoding='utf-8')
    status, data = app.json('POST', '/api/play', {'id': media_id(False, 'Movie.mp4')})
    labels = sorted(s['label'] for s in data['subtitles'])
    assert status == 200 and labels == ['EN', 'FR', 'Subtitles']
    bodies = {s['label']: app.request('GET', s['url'])[2].decode() for s in data['subtitles']}
    assert bodies['Subtitles'].startswith('WEBVTT') and '00:00:01.500 --> 00:00:03.000' in bodies['Subtitles']
    assert 'Café' in bodies['FR']
    assert app.request('GET', f'/subs/{media_id(False, "Movie.mp4")}/9')[0] == 404


def test_symlinked_media_and_subtitles_are_ignored(app, media_dirs, tmp_path):
    public, _ = media_dirs
    outside = tmp_path / 'outside.mp4'
    outside.write_bytes(b'not yours')
    (public / 'link.mp4').symlink_to(outside)
    assert app.json('GET', '/api/library')[1]['files'] == []
    assert app.request('GET', f'/play/{media_id(False, "link.mp4")}')[0] == 404


# ------------------------------------------------------------------------- saved links
def test_saved_links_roundtrip_and_validation(app):
    good = {'title': 'Cat video', 'provider': 'YouTube', 'url': 'https://www.youtube.com/watch?v=abcdefghijk'}
    assert app.json('POST', '/api/links', good)[0] == 201
    links = app.json('GET', '/api/library')[1]['links']
    assert [(link['title'], link['private_library']) for link in links] == [('Cat video', 0)]
    for bad_url in ('javascript:alert(1)', 'ftp://example.com/x', 'https://user:pw@example.com/', 'https://exa mple.com',
                    'not a url', 'https:///nohost'):
        assert app.json('POST', '/api/links', {**good, 'url': bad_url})[0] == 400, bad_url
    assert app.json('POST', '/api/links', {**good, 'title': '   '})[0] == 400
    assert app.json('POST', '/api/links', {**good, 'title': 5})[0] == 400
    assert app.json('POST', '/api/delete', {'id': links[0]['id']})[0] == 200
    assert app.json('GET', '/api/library')[1]['links'] == []


def test_private_links_are_invisible_and_undeletable_from_the_public_side(app):
    link = {'title': 'Hidden', 'provider': 'Example', 'url': 'https://example.com/v', 'private_library': True}
    assert app.json('POST', '/api/links', link)[0] == 403
    assert app.json('POST', '/api/links', link, pin=PIN)[0] == 201
    assert app.json('GET', '/api/library')[1]['links'] == []
    private = app.json('GET', '/api/library?private_library=1', pin=PIN)[1]['links']
    assert [item['title'] for item in private] == ['Hidden']
    assert app.json('POST', '/api/delete', {'id': private[0]['id']})[0] == 200      # public delete: wrong library
    assert len(app.json('GET', '/api/library?private_library=1', pin=PIN)[1]['links']) == 1
    assert app.json('POST', '/api/delete', {'id': private[0]['id'], 'private_library': True}, pin=PIN)[0] == 200


def test_poster_urls_are_limited_to_known_image_hosts(app):
    base = {'title': 'T', 'provider': 'Vimeo', 'url': 'https://vimeo.com/123456'}
    app.json('POST', '/api/links', {**base, 'poster': 'https://i.vimeocdn.com/video/1.jpg'})
    app.json('POST', '/api/links', {**base, 'title': 'U', 'poster': 'https://evil.example/track.gif'})
    posters = {link['title']: link['poster'] for link in app.json('GET', '/api/library')[1]['links']}
    assert posters == {'T': 'https://i.vimeocdn.com/video/1.jpg', 'U': None}


# ----------------------------------------------------------------------- request hygiene
def test_post_requires_json_and_a_sane_body(app):
    assert app.request('POST', '/api/links', raw=b'title=x', headers={'Content-Type': 'text/plain'})[0] == 415
    assert app.request('POST', '/api/links', raw=b'{bad', headers={'Content-Type': 'application/json'})[0] == 400
    assert app.request('POST', '/api/links', raw=b'[1]', headers={'Content-Type': 'application/json'})[0] == 400
    big = b'{"title":"' + b'x' * 20000 + b'"}'
    assert app.request('POST', '/api/links', raw=big, headers={'Content-Type': 'application/json'})[0] == 400


def test_settings_changes_need_the_settings_header(app):
    body = {'provider': 'netflix', 'saved': True}
    assert app.json('POST', '/api/settings/providers', body)[0] == 403
    assert app.json('POST', '/api/settings/providers', body, headers=SETTINGS)[0] == 200
    assert [p['id'] for p in app.json('GET', '/api/settings')[1]['providers'] if p['saved']] == ['netflix']
    assert app.json('POST', '/api/settings/providers', {'provider': 'nope', 'saved': True}, headers=SETTINGS)[0] == 400
    assert app.json('POST', '/api/settings/providers', {'provider': 'netflix', 'saved': 'yes'}, headers=SETTINGS)[0] == 400
    assert app.json('POST', '/api/settings/providers', {'provider': 'netflix', 'saved': False}, headers=SETTINGS)[0] == 200


def test_source_management_is_private_and_validated(app):
    body = {'url': 'https://catalog.example/', 'prefix': '/watch/', 'private_library': True}
    assert app.json('POST', '/api/auto-sources', body, headers=SETTINGS)[0] == 403          # no PIN
    assert app.json('POST', '/api/auto-sources', body, pin=PIN)[0] == 403                    # no settings header
    status, data = app.json('POST', '/api/auto-sources', body, pin=PIN, headers=SETTINGS)
    assert status == 200 and data['source'] == 'https://catalog.example/'
    for bad in ('http://catalog.example/', 'https://u:p@catalog.example/', 'ftp://x/', 12):
        assert app.json('POST', '/api/auto-sources', {**body, 'url': bad}, pin=PIN, headers=SETTINGS)[0] == 400
    sources = app.json('GET', '/api/library?private_library=1', pin=PIN)[1]['sources']
    assert [s['url'] for s in sources] == ['https://catalog.example/']
    remove = {'remove': True, 'id': sources[0]['id'], 'private_library': True}
    assert app.json('POST', '/api/auto-sources', remove, pin=PIN, headers=SETTINGS)[0] == 200
    assert app.json('GET', '/api/library?private_library=1', pin=PIN)[1]['sources'] == []


def test_oembed_and_lookup_reject_unsupported_input_without_network(app):
    assert app.json('GET', '/api/oembed?url=https://example.com/video')[0] == 400
    assert app.json('GET', '/api/lookup?q=matrix')[0] == 503                       # no TMDB token configured


def test_unknown_paths_are_404(app):
    assert app.request('GET', '/etc/passwd')[0] == 404
    assert app.request('POST', '/nope', {})[0] == 404


# ------------------------------------------------------------------------------- HEAD
def test_head_requests_return_headers_without_a_body(app, media_dirs):
    public, _ = media_dirs
    (public / 'h.mp4').write_bytes(b'0123456789')
    url = f'/play/{media_id(False, "h.mp4")}'
    status, headers, body = app.request('HEAD', url)
    assert (status, body) == (200, b'') and headers['content-length'] == '10' and headers['accept-ranges'] == 'bytes'
    status, headers, body = app.request('HEAD', url, headers={'Range': 'bytes=2-5'})
    assert (status, body, headers['content-range'], headers['content-length']) == (206, b'', 'bytes 2-5/10', '4')
    assert app.request('HEAD', url, headers={'Range': 'bytes=99-'})[0] == 416
    status, headers, body = app.request('HEAD', '/')
    assert status == 200 and body == b'' and 'etag' in headers
    assert app.request('HEAD', url, password=None)[0] == 401                  # HEAD needs the sign-in too
    assert app.request('HEAD', f'/play/{media_id(True, "x.mp4")}')[0] == 404
    assert app.request('GET', url)[2] == b'0123456789'                        # and GET still sends the body


def raw_exchange(port, request):
    """Send raw bytes and return everything the server writes until it closes the connection."""
    with socket.create_connection(('127.0.0.1', port), timeout=10) as connection:
        connection.sendall(request.encode())
        received = b''
        while chunk := connection.recv(65536):
            received += chunk
    head, _, body = received.partition(b'\r\n\r\n')
    return head.decode(), body


def test_head_responses_really_carry_no_body_on_the_wire(app, media_dirs):
    """http.client throws away a HEAD body, so only a raw socket shows whether the server sent one."""
    public, _ = media_dirs
    (public / 'w.mp4').write_bytes(b'0123456789')
    key = media_id(False, 'w.mp4')
    login = base64.b64encode(f'owner:{PASSWORD}'.encode()).decode()
    for path, extra in ((f'/play/{key}', ''), (f'/play/{key}', 'Range: bytes=2-5\r\n'), ('/', ''),
                        ('/api/settings', '')):
        request = f'HEAD {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Basic {login}\r\n{extra}\r\n'
        head, body = raw_exchange(app.port, request)
        assert head.split()[1] in ('200', '206'), (path, head)
        assert 'Content-Length' in head and body == b'', (path, body[:40])
    head, body = raw_exchange(app.port, f'GET /play/{key} HTTP/1.1\r\nHost: x\r\nAuthorization: Basic {login}\r\n\r\n')
    assert body == b'0123456789'
