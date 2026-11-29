"""The command line, run as a real process: validation, the HTTPS requirement and the feed importer."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parent.parent / 'server.py'


def run(tmp_path, *args, env=None, stdin=''):
    base = ['--media', str(tmp_path / 'm'), '--private-media', str(tmp_path / 'p'),
            '--database', str(tmp_path / 'lib.sqlite3')]
    return subprocess.run([sys.executable, str(SERVER), *base, *args], input=stdin, capture_output=True,
                          text=True, timeout=60, env={'PATH': '/usr/bin:/bin', **(env or {})})


@pytest.mark.parametrize('args,message', [
    (['--discover-sitemap', 'https://x.example/sm.xml'], '--watch-path'),
    (['--scan-limit', '0'], '--scan-limit'),
    (['--discovery-limit', '201'], '--discovery-limit'),
    (['--include-page-media'], '--include-page-media'),
    (['--tls-cert', 'cert.pem'], '--tls-cert and --tls-key'),
    (['--catalog-page', 'https://x.example/1'] * 26, 'at most 25'),
])
def test_bad_arguments_are_refused(tmp_path, args, message):
    result = run(tmp_path, *args)
    assert result.returncode == 2 and message in result.stderr


def test_media_folders_must_be_separate(tmp_path):
    result = subprocess.run([sys.executable, str(SERVER), '--media', str(tmp_path / 'a'),
                             '--private-media', str(tmp_path / 'a' / 'b')], capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and 'separate media folders' in result.stderr


def test_network_access_requires_https(tmp_path):
    result = run(tmp_path, '--host', '0.0.0.0', env={'MOLECULE_PASSWORD': 'pw', 'MOLECULE_PIN': '1234'})
    assert result.returncode == 2 and '--tls-cert' in result.stderr


@pytest.mark.parametrize('password,pin,message', [('has:colon', '1234', 'colons'), ('pw', '12', '4 to 12 digits'),
                                                  ('pw', 'abcd', '4 to 12 digits')])
def test_credentials_are_validated(tmp_path, password, pin, message):
    result = run(tmp_path, env={'MOLECULE_PASSWORD': password, 'MOLECULE_PIN': pin})
    assert result.returncode == 2 and message in result.stderr


def test_feed_import_runs_to_completion_and_is_repeatable(tmp_path):
    feed = tmp_path / 'feed.json'
    feed.write_text(json.dumps([{'title': 'One', 'provider': 'Example', 'url': 'https://c.example/1', 'free': True},
                                {'title': 'Two', 'provider': 'Example', 'url': 'https://c.example/2'}]))
    for _ in range(2):                                      # a second run updates rather than duplicates
        result = run(tmp_path, '--import-feed', str(feed))
        assert result.returncode == 0 and 'Imported or updated 2 titles' in result.stdout, result.stderr
    with sqlite3.connect(tmp_path / 'lib.sqlite3') as db:
        rows = db.execute('SELECT title,private_library,free FROM links ORDER BY title').fetchall()
    assert rows == [('One', 1, 1), ('Two', 1, 0)]
    assert (tmp_path / 'm').is_dir() and (tmp_path / 'p').is_dir()          # folders are created at startup


def test_a_bad_feed_fails_cleanly_and_imports_nothing(tmp_path):
    feed = tmp_path / 'feed.json'
    feed.write_text(json.dumps([{'title': 'No URL', 'provider': 'Example', 'url': 'http://insecure.example/'}]))
    result = run(tmp_path, '--import-feed', str(feed))
    assert result.returncode == 1 and 'private import failed' in result.stderr
    with sqlite3.connect(tmp_path / 'lib.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM links').fetchone()[0] == 0
