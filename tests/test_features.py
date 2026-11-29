"""Feeds, YouTube and Internet Archive sources, feed autodiscovery, audio files, backup and restore."""
import json
import sqlite3
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest
from conftest import PASSWORD, PIN, Client  # noqa: F401  (Client re-exported for readability)

import server

SERVER = Path(server.__file__)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'database', tmp_path / 'library.sqlite3')
    server.init_database()
    return tmp_path


def stored():
    with server.connect() as conn:
        return conn.execute('SELECT title,provider,url,private_library,free,preview,overview,duration,embed,poster,verified_video '
                            'FROM links ORDER BY title').fetchall()


def documents(monkeypatch, answers):
    """Replace read_document with {url fragment: (content type, bytes)}; returns the list of addresses requested."""
    seen = []

    def fake(source, accept, limit=2 * 1024 * 1024):
        seen.append(source)
        for fragment, (kind, body) in answers.items():
            if fragment in source:
                return source, kind, body if isinstance(body, bytes) else body.encode()
        raise urllib.error.HTTPError(source, 404, 'Not Found', {}, None)

    monkeypatch.setattr(server, 'read_document', fake)
    return seen


PODCAST = """<?xml version="1.0"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>Show</title>
 <item><title>Episode &amp; One</title><link>https://show.example/ep/1</link>
  <description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt; &amp;amp; friends&lt;/p&gt;</description>
  <enclosure url="https://cdn.example/ep1.mp3?token=abc" type="audio/mpeg" length="5"/>
  <itunes:duration>1:02:05</itunes:duration><itunes:image href="https://cdn.example/ep1.jpg"/></item>
 <item><title>Video episode</title><link>https://show.example/ep/2</link>
  <enclosure url="https://cdn.example/ep2.mp4" type="video/mp4"/><itunes:duration>3725</itunes:duration></item>
 <item><title>Link only</title><link>https://show.example/ep/3</link></item>
 <item><title>On YouTube</title><link>https://www.youtube.com/watch?v=dQw4w9WgXcQ</link></item>
 <item><title>Insecure enclosure</title><link>http://show.example/ep/4</link><enclosure url="http://cdn.example/ep4.mp3" type="audio/mpeg"/></item>
 <item><title></title><link>https://show.example/ep/5</link></item>
 <item><title>Duplicate</title><link>https://show.example/ep/1</link></item>
 <item><title>Unknown file type</title><link>https://show.example/ep/6</link><enclosure url="https://cdn.example/ep6.zip" type="application/zip"/></item>
</channel></rss>"""

YOUTUBE_ATOM = """<?xml version="1.0"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <title>Channel</title>
 <entry><yt:videoId>dQw4w9WgXcQ</yt:videoId><title>Never gonna</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=dQw4w9WgXcQ"/>
  <media:group><media:title>Never gonna</media:title><media:thumbnail url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg" width="480"/>
   <media:description>A very long description</media:description></media:group></entry>
 <entry><yt:videoId>aaaaaaaaaaa</yt:videoId><title>Second</title><link href="https://www.youtube.com/watch?v=aaaaaaaaaaa"/></entry>
</feed>"""

RDF = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
 <item><title>Old style</title><link>https://old.example/1</link><description>Plain</description></item></rdf:RDF>"""


# ------------------------------------------------------------------------------ small helpers
@pytest.mark.parametrize('value,expected', [('3725', '1:02:05'), ('1:02:05', '1:02:05'), ('62:05', '1:02:05'), ('0:45', '0:45'),
                                            ('59', '0:59'), ('0', None), ('', None), (None, None), ('abc', None),
                                            ('12.7', '0:12'), ('1:2', None)])
def test_durations(value, expected):
    assert server.seconds_text(value) == expected


def test_plain_text_strips_markup_and_entities():
    assert server.plain_text('<p>Hello <b>world</b> &amp; friends</p>\n  more', 100) == 'Hello world & friends more'
    assert server.plain_text('x' * 50, 10) == 'x' * 10 and server.plain_text('<br/>', 10) is None and server.plain_text(None, 5) is None


@pytest.mark.parametrize('url,kind,ok', [
    ('https://c.example/a.mp3', '', True), ('https://c.example/a.mp3?t=1', 'audio/mpeg', True), ('https://c.example/a.mp4', '', True),
    ('https://c.example/stream', 'audio/mpeg', True), ('https://c.example/stream', 'video/mp4', True),
    ('https://c.example/a.zip', 'application/zip', False), ('https://c.example/page', 'text/html', False),
    ('http://c.example/a.mp3', 'audio/mpeg', False), ('https://u:p@c.example/a.mp3', '', False)])
def test_media_addresses(url, kind, ok):
    assert (server.media_address(url, kind) is not None) is ok


# ---------------------------------------------------------------------------------- feed items
def entries_of(xml, base='https://show.example/feed.xml'):
    return {e[2]: e for e in server.feed_entries(server.parse_xml(xml.encode()), base)}


def test_podcast_feed_items():
    found = entries_of(PODCAST)
    assert 'https://show.example/ep/5' not in found                                     # no title: skipped
    one = found['https://show.example/ep/1']
    assert one[0] == 'Episode & One' and one[1] == 'show.example' and one[3] is False
    assert one[4] == 'https://cdn.example/ep1.mp3?token=abc'                              # audio enclosure with a tracking query
    assert one[5] == 'Hello world & friends' and one[6] == '1:02:05' and one[7] is None
    assert one[8] == 'https://cdn.example/ep1.jpg'
    video = found['https://show.example/ep/2']
    assert video[4] == 'https://cdn.example/ep2.mp4' and video[6] == '1:02:05'
    link_only = found['https://show.example/ep/3']
    assert link_only[4] is None and link_only[7] is None                                   # a provider link, kept
    youtube = found['https://www.youtube.com/watch?v=dQw4w9WgXcQ']
    assert youtube[7] == 'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0' and youtube[1] == 'www.youtube.com'
    assert 'http://show.example/ep/4' not in found                                          # insecure link refused...
    assert found.get('https://show.example/ep/6') is not None and found['https://show.example/ep/6'][4] is None  # unknown type: no player
    assert len(found) == 5
    assert found['https://show.example/ep/1'][0] == 'Episode & One'                        # the first of two duplicates wins


def test_insecure_item_link_falls_back_to_a_secure_enclosure():
    xml = ('<rss><channel><item><title>T</title><link>http://show.example/x</link>'
           '<enclosure url="https://cdn.example/x.mp3" type="audio/mpeg"/></item></channel></rss>')
    assert list(entries_of(xml)) == ['https://cdn.example/x.mp3']


def test_atom_feed_in_youtube_style():
    found = entries_of(YOUTUBE_ATOM, 'https://www.youtube.com/feeds/videos.xml?channel_id=UCx')
    first = found['https://www.youtube.com/watch?v=dQw4w9WgXcQ']
    assert first[0] == 'Never gonna' and first[7] == 'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0'
    assert first[8] == 'https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg' and first[5] == 'A very long description'
    assert len(found) == 2 and found['https://www.youtube.com/watch?v=aaaaaaaaaaa'][0] == 'Second'


def test_rss_1_0():
    assert list(entries_of(RDF)) == ['https://old.example/1']


def test_feed_limits_and_refusals():
    many = '<rss><channel>' + ''.join(f'<item><title>t{i}</title><link>https://e.example/{i}</link></item>' for i in range(300)) + '</channel></rss>'
    assert len(entries_of(many)) == server.MAX_FEED_ITEMS
    with pytest.raises(server.ScanFailed, match='not an RSS or Atom feed'):
        server.feed_entries(server.parse_xml(b'<html/>'), 'https://x.example/')
    with pytest.raises(server.ScanFailed, match='document type'):
        server.parse_xml(b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel/></rss>')
    with pytest.raises(server.ScanFailed, match='not valid XML'):
        server.parse_xml(b'<rss><channel>')


@pytest.mark.parametrize('home,expected', [
    ('https://www.youtube.com/channel/UCuAXFkgsw1L7xaCfnd5JJOw', 'https://www.youtube.com/feeds/videos.xml?channel_id=UCuAXFkgsw1L7xaCfnd5JJOw'),
    ('https://youtube.com/playlist?list=PLabcdefghij123', 'https://www.youtube.com/feeds/videos.xml?playlist_id=PLabcdefghij123'),
    ('https://www.youtube.com/feeds/videos.xml?channel_id=UCx', 'https://www.youtube.com/feeds/videos.xml?channel_id=UCx'),
    ('https://www.youtube.com/@somebody', None), ('https://www.youtube.com/watch?v=dQw4w9WgXcQ', None),
    ('https://www.youtube.com/channel/UCshort', None), ('https://www.youtube.com/playlist?list=a', None),
    ('https://podcast.example/feed.xml', 'https://podcast.example/feed.xml'), ('https://blog.example/rss', 'https://blog.example/rss'),
    ('https://blog.example/index.atom', 'https://blog.example/index.atom'), ('https://blog.example/feed/', 'https://blog.example/feed/'),
    ('https://blog.example/sitemap.xml', None), ('https://blog.example/', None), ('https://blog.example/videos', None),
])
def test_which_addresses_are_feeds(home, expected):
    assert server.feed_source_url(home) == expected


def test_a_feed_scan_stores_verified_items_and_reports_problems(db, monkeypatch):
    seen = documents(monkeypatch, {'/feed.xml': ('application/rss+xml', PODCAST)})
    status = server.sync_source('https://show.example/feed.xml', '/')
    assert status == 'Feed scan found or refreshed 5 items.' and seen == ['https://show.example/feed.xml']
    rows = {r[0]: r for r in stored()}
    assert rows['Episode & One'][10] == 1 and rows['Episode & One'][3] == 1               # verified, private library
    assert rows['Link only'][10] == 1                                                       # visible although it has no player
    assert server.sync_source('https://show.example/feed.xml', '/').endswith('5 items.')   # a re-scan updates, never duplicates
    assert len(stored()) == 5
    documents(monkeypatch, {'/feed.xml': ('application/rss+xml', '<rss><channel/></rss>')})
    with pytest.raises(server.ScanFailed, match='no items'):
        server.sync_source('https://show.example/feed.xml', '/')
    documents(monkeypatch, {})
    with pytest.raises(urllib.error.HTTPError):
        server.sync_source('https://show.example/feed.xml', '/')


def test_a_youtube_channel_address_scans_its_official_feed(db, monkeypatch):
    seen = documents(monkeypatch, {'videos.xml?channel_id=UCuAXFkgsw1L7xaCfnd5JJOw': ('application/atom+xml', YOUTUBE_ATOM)})
    assert server.sync_source('https://www.youtube.com/channel/UCuAXFkgsw1L7xaCfnd5JJOw', '/').endswith('2 items.')
    assert seen == ['https://www.youtube.com/feeds/videos.xml?channel_id=UCuAXFkgsw1L7xaCfnd5JJOw']
    assert {r[0] for r in stored()} == {'Never gonna', 'Second'}


# ------------------------------------------------------------------------- feed autodiscovery
def test_a_page_that_advertises_a_feed_is_scanned_through_it(db, monkeypatch):
    page = ('<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml">'
            '<link rel="alternate" type="application/rss+xml" href="https://tracker.example/feed.xml">'
            '<link rel="stylesheet" href="/s.css"></head><body><p>No videos here.</p></body></html>')
    monkeypatch.setattr(server, 'read_page', lambda url: (url, page))
    seen = documents(monkeypatch, {'/feed.xml': ('application/rss+xml', PODCAST)})
    assert server.sync_source('https://show.example/', '/').endswith('5 items.')
    assert seen == ['https://show.example/feed.xml']                                         # the other-site feed was not used


def test_the_page_scan_wins_when_the_site_has_watch_pages(db, monkeypatch):
    page = ('<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml"></head><body>'
            '<a href="/watch/1">One</a></body></html>')
    monkeypatch.setattr(server, 'read_page', lambda url: (url, page))
    monkeypatch.setattr(server, 'robots_sitemaps', lambda url: [])
    seen = documents(monkeypatch, {})
    server.sync_source('https://show.example/', '/watch/')
    assert seen == []                                                                         # candidates exist: the feed is not consulted


def test_page_links_collects_only_real_advertised_feeds():
    page = server.PageLinks('https://s.example/')
    page.feed('<link rel="alternate" type="application/rss+xml" href="/a.xml"><link rel="alternate" type="text/html" href="/b">'
              '<link rel="alternate" type="application/atom+xml" href="http://insecure.example/c.xml">'
              '<link rel="stylesheet" type="application/rss+xml" href="/d.xml">')
    assert page.feeds == ['https://s.example/a.xml']


# ----------------------------------------------------------------------------- Internet Archive
@pytest.mark.parametrize('home,expected', [
    ('https://archive.org/details/prelinger', ('collection', 'prelinger')),
    ('https://www.archive.org/details/some_item-1.2', ('collection', 'some_item-1.2')),
    ('https://archive.org/search?query=moon+landing', ('search', 'moon landing')),
    ('https://archive.org/search?query=', None), ('https://archive.org/', None), ('https://archive.org/details/', None),
    ('https://archive.org/details/-bad', None), ('https://archive.org.evil.example/details/x', None), ('https://example.com/details/x', None)])
def test_archive_addresses(home, expected):
    assert server.archive_source(home) == expected


ARCHIVE_DOCS = {'response': {'docs': [
    {'identifier': 'film_one', 'title': 'Film One', 'description': ['<p>A <i>fine</i> film</p>'], 'runtime': '01:23:45'},
    {'identifier': 'film_two', 'title': ['Film Two', 'alt'], 'runtime': '2700'},
    {'identifier': '../evil', 'title': 'Bad id'}, {'identifier': 'no_title'}, 'not an object']}}


def test_archive_collection_scan(db, monkeypatch):
    seen = documents(monkeypatch, {'advancedsearch.php': ('application/json', json.dumps(ARCHIVE_DOCS))})
    status = server.sync_source('https://archive.org/details/prelinger', '/')
    assert status == 'Internet Archive scan found or refreshed 2 items.'
    query = seen[0]
    assert 'collection%3A%28prelinger%29' in query and 'mediatype%3A%28movies+OR+audio%29' in query and 'rows=200' in query
    rows = {r[0]: r for r in stored()}
    one = rows['Film One']
    assert one[1:3] == ('Internet Archive', 'https://archive.org/details/film_one') and one[6] == 'A fine film' and one[7] == '1:23:45'
    assert one[8] == 'https://archive.org/embed/film_one' and one[9] == 'https://archive.org/services/img/film_one' and one[10] == 1
    assert rows['Film Two'][7] == '45:00'


def test_archive_item_address_falls_back_to_the_single_item(db, monkeypatch):
    seen = documents(monkeypatch, {'collection%3A': ('application/json', '{"response": {"docs": []}}'),
                                   'identifier%3A': ('application/json', json.dumps({'response': {'docs': [
                                       {'identifier': 'solo', 'title': 'Solo Film'}]}}))})
    assert server.sync_source('https://archive.org/details/solo', '/').endswith('1 items.')
    assert len(seen) == 2 and 'identifier%3A%28solo%29' in seen[1]


def test_archive_search_scan_and_failures(db, monkeypatch):
    seen = documents(monkeypatch, {'advancedsearch.php': ('application/json', json.dumps(ARCHIVE_DOCS))})
    server.sync_source('https://archive.org/search?query=moon', '/')
    assert 'q=%28moon%29+AND+mediatype' in seen[0] and 'collection' not in seen[0]
    for body, message in (('not json', 'unexpected answer'), ('{"response": 5}', 'unexpected answer'), ('{"response": {"docs": []}}', 'no playable items'),
                          ('{"response": {"docs": [{"identifier": "../x", "title": "T"}]}}', 'no playable items')):
        documents(monkeypatch, {'advancedsearch.php': ('application/json', body)})
        with pytest.raises(server.ScanFailed, match=message):
            server.sync_source('https://archive.org/search?query=moon', '/')


# --------------------------------------------------------------- the guarded fetch for documents
class Body:
    def __init__(self, data, kind='application/xml'):
        self.data, self.headers = data, type('H', (), {'get_content_type': lambda self: kind})()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        return self.data[:n]

    def geturl(self):
        return 'https://f.example/feed.xml'


def test_read_document_applies_every_guard(monkeypatch, allow_private):
    paced, opened = [], []
    monkeypatch.setattr(server, 'robots_allows', lambda url: 'blocked' not in url)
    monkeypatch.setattr(server, 'polite_pause', paced.append)
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: type('O', (), {'open': lambda self, r, timeout=None: opened.append(r.full_url) or Body(b'<rss/>')})())
    assert server.read_document('https://f.example/feed.xml', server.XML_ACCEPT)[2] == b'<rss/>'
    assert paced == ['https://f.example/feed.xml']
    for bad in ('http://f.example/feed.xml', 'https://u:p@f.example/feed.xml', 'ftp://f.example/x'):
        with pytest.raises(ValueError, match='HTTPS'):
            server.read_document(bad, server.XML_ACCEPT)
    with pytest.raises(ValueError, match='robots'):
        server.read_document('https://blocked.example/feed.xml', server.XML_ACCEPT)
    assert opened == ['https://f.example/feed.xml']                                          # nothing else was requested
    monkeypatch.setattr(server, 'crawl_opener', lambda *h: type('O', (), {'open': lambda self, r, timeout=None: Body(b'x' * 100)})())
    with pytest.raises(ValueError, match='size limit'):
        server.read_document('https://f.example/feed.xml', server.XML_ACCEPT, limit=10)


def test_read_document_refuses_private_hosts(monkeypatch):
    monkeypatch.setattr(server.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('10.0.0.1', 0))])
    with pytest.raises(ValueError, match='publicly routable'):
        server.read_document('https://internal.example/feed.xml', server.XML_ACCEPT)


# ------------------------------------------------------------------------------- audio files
def test_audio_files_are_listed_and_streamed(app, media_dirs):
    public, _ = media_dirs
    (public / 'Podcast_Episode.mp3').write_bytes(b'ID3' + b'0' * 20)
    (public / 'Song.flac').write_bytes(b'fLaC' + b'0' * 20)
    (public / 'cover.jpg').write_bytes(b'x')
    files = app.json('GET', '/api/library')[1]['files']
    assert [f['title'] for f in files] == ['Podcast Episode', 'Song']
    status, headers, body = app.request('GET', f'/play/{server.media_id(False, "Podcast_Episode.mp3")}', headers={'Range': 'bytes=0-2'})
    assert status == 206 and body == b'ID3' and headers['content-type'] == 'audio/mpeg'


# -------------------------------------------------------------------------- backup and restore
def seed_public(app):
    app.json('POST', '/api/links', {'title': 'Open', 'provider': 'Tubi', 'url': 'https://tubitv.com/o', 'free': True})
    app.json('POST', '/api/settings/providers', {'provider': 'tubi', 'saved': True}, headers={'X-Molecule-Request': 'settings'})


def test_a_backup_restores_into_an_empty_library_exactly(app, tmp_path, monkeypatch):
    seed_public(app)
    app.json('POST', '/api/links', {'title': 'Hidden', 'provider': 'X', 'url': 'https://x.example/h', 'private_library': True}, pin=PIN)
    server.store_catalog([('Scanned', 'x.example', 'https://x.example/v', False, 'https://c.example/v.mp4', 'About it', '1:00',
                           'https://archive.org/embed/abc', 'https://c.example/v.jpg')], verified=True)
    app.json('POST', '/api/auto-sources', {'url': 'https://catalog.example/', 'prefix': '/watch/', 'private_library': True}, pin=PIN,
             headers={'X-Molecule-Request': 'settings'})
    files = {}
    for name, path in (('public', '/api/export'), ('private', '/api/export?private_library=1')):
        status, _, body = app.request('GET', path, pin=PIN if name == 'private' else None)
        files[name] = tmp_path / f'{name}.json'
        files[name].write_bytes(body)
    before = {name: json.loads(path.read_text()) for name, path in files.items()}

    monkeypatch.setattr(server, 'database', tmp_path / 'fresh.sqlite3')
    server.init_database()
    for name in ('public', 'private'):
        private, links, sources, shortcuts = server.read_backup(files[name])
        assert private is (name == 'private')
        counts = server.restore_backup(private, links, sources, shortcuts)
        assert counts[0] == len(before[name]['links']) and counts[1] == 0
    for name, path in (('public', False), ('private', True)):
        again = server.backup_document(path)
        fields = ('title', 'url', 'free', 'preview', 'embed', 'poster', 'overview', 'duration', 'verified_video')
        assert [tuple(row[f] for f in fields) for row in again['links']] == [tuple(row[f] for f in fields) for row in before[name]['links']]
        assert again['sources'] == before[name]['sources'] and again['shortcuts'] == before[name]['shortcuts']
    private_row = next(row for row in server.backup_document(True)['links'] if row['title'] == 'Scanned')
    assert private_row['verified_video'] is True and private_row['added'] > 0
    # running the restore again changes nothing and duplicates nothing
    server.restore_backup(*server.read_backup(files['private']))
    assert len(server.backup_document(True)['links']) == len(before['private']['links'])


def write_backup(tmp_path, **changes):
    document = {'format': 'molecule-backup', 'version': 1, 'library': 'public', 'links': [], 'sources': [], 'shortcuts': []} | changes
    path = tmp_path / 'b.json'
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    return path


@pytest.mark.parametrize('changes,message', [
    ({'format': 'other'}, 'not a Molecule backup'), ({'version': 2}, 'not a Molecule backup'), ({'library': 'both'}, 'not a Molecule backup'),
    ({'links': 'x'}, 'malformed'), ({'links': ['x']}, 'must be an object'), ({'links': [{'title': '', 'provider': 'p', 'url': 'https://a.example/'}]}, 'invalid title'),
    ({'links': [{'title': 't', 'provider': 'p', 'url': 'javascript:alert(1)'}]}, 'invalid title'),
    ({'links': [{'title': 't', 'provider': 'p', 'url': 'https://u:p@a.example/'}]}, 'invalid title'),
    ({'links': [{'title': 't' * 201, 'provider': 'p', 'url': 'https://a.example/'}]}, 'invalid title'),
    ({'sources': [{'url': 'http://a.example/', 'prefix': '/'}]}, 'invalid address'), ({'sources': [{'url': 'https://a.example/', 'prefix': 'x'}]}, 'invalid address'),
    ({'sources': ['x']}, 'invalid address'), ({'shortcuts': ['nope']}, 'Unknown streaming service')])
def test_a_bad_backup_is_refused_before_anything_is_stored(tmp_path, changes, message):
    with pytest.raises(ValueError, match=message):
        server.read_backup(write_backup(tmp_path, **changes))


def test_backup_files_that_are_not_json_or_too_large_are_refused(tmp_path):
    for content in ('{nope', '[]', 'null', ''):
        with pytest.raises(ValueError):
            server.read_backup(_raw(tmp_path, content))
    huge = tmp_path / 'huge.json'
    huge.write_bytes(b' ' * (server.MAX_BACKUP_BYTES + 1))
    with pytest.raises(ValueError, match='8 MiB'):
        server.read_backup(huge)


def _raw(tmp_path, content):
    path = tmp_path / 'raw.json'
    path.write_text(content)
    return path


def test_restore_validates_media_fields_and_keeps_good_data(db, tmp_path):
    link = {'title': 'T', 'provider': 'P', 'url': 'http://a.example/page', 'free': 'yes', 'preview': 'http://insecure.example/a.mp4',
            'embed': 'https://ok.example/embed', 'poster': 'javascript:x', 'overview': '  text  ', 'duration': '', 'verified_video': 1,
            'added': True}
    private, links, sources, shortcuts = server.read_backup(write_backup(tmp_path, links=[link]))
    server.restore_backup(private, links, sources, shortcuts)
    row = stored()[0]
    assert row[2] == 'http://a.example/page'                                                 # http links are allowed, as when added by hand
    assert (row[4], row[5], row[6], row[7], row[8], row[9], row[10]) == (0, None, 'text', None, 'https://ok.example/embed', None, 0)


def test_restore_updates_existing_links_without_losing_media(db, tmp_path):
    server.store_catalog([('Old title', 'a.example', 'https://a.example/v', False, 'https://c.example/v.mp4', None, None, None, None)])
    link = {'title': 'New title', 'provider': 'a.example', 'url': 'https://a.example/v', 'free': True}
    server.restore_backup(*server.read_backup(write_backup(tmp_path, library='private', links=[link])))
    assert [(r[0], r[4], r[5]) for r in stored()] == [('New title', 1, 'https://c.example/v.mp4')]


def run_cli(tmp_path, *args):
    base = ['--media', str(tmp_path / 'm'), '--private-media', str(tmp_path / 'p'), '--database', str(tmp_path / 'lib.sqlite3')]
    return subprocess.run([sys.executable, str(SERVER), *base, *args], capture_output=True, text=True, timeout=60,
                          env={'PATH': '/usr/bin:/bin'})


def test_restore_from_the_command_line(tmp_path, app):
    seed_public(app)
    status, _, body = app.request('GET', '/api/export')
    backup = tmp_path / 'backup.json'
    backup.write_bytes(body)
    result = run_cli(tmp_path, '--restore', str(backup))
    assert result.returncode == 0 and '1 links added, 0 updated' in result.stdout and 'public library' in result.stdout, result.stderr
    again = run_cli(tmp_path, '--restore', str(backup))
    assert '0 links added, 1 updated' in again.stdout
    with sqlite3.connect(tmp_path / 'lib.sqlite3') as conn:
        assert conn.execute('SELECT title,private_library FROM links').fetchall() == [('Open', 0)]
        assert conn.execute('SELECT provider FROM provider_shortcuts').fetchall() == [('tubi',)]


def test_a_bad_restore_fails_cleanly(tmp_path):
    bad = tmp_path / 'bad.json'
    bad.write_text('{"format": "something else"}')
    result = run_cli(tmp_path, '--restore', str(bad))
    assert result.returncode == 1 and 'restore failed' in result.stderr and 'not a Molecule backup' in result.stderr
    assert run_cli(tmp_path, '--restore', str(tmp_path / 'missing.json')).returncode == 1
