import ssl
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from molecule import config, crawl, db, media, netsafe, robots, sources  # noqa: E402

import sim  # noqa: E402


@pytest.fixture(scope="session")
def certs(tmp_path_factory):
    return sim.make_ca(tmp_path_factory.mktemp("certs"))


@pytest.fixture(autouse=True)
def cfg(tmp_path, certs, monkeypatch):
    """A fresh library, media folders and settings for every test; outbound TLS trusts the test CA."""
    settings = config.Config(base_dir=tmp_path, allow_private_hosts=True, retries=1, request_timeout=3.0)
    for root in settings.roots:
        root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "settings", settings)
    context = ssl.create_default_context(cafile=str(certs["ca"]))
    monkeypatch.setattr(netsafe, "client_context", context)
    monkeypatch.setattr(netsafe, "sleep", lambda seconds: None)
    monkeypatch.setattr(crawl, "pause", lambda url: None)
    robots.clear_cache()
    media.invalidate()
    sources.active_sites.clear()
    sources.sync_wakeup.clear()
    db.init_schema()
    return settings


@pytest.fixture
def site(certs):
    server = sim.SimSite(certs)
    yield server
    server.close()


@pytest.fixture
def plain_site(certs):
    server = sim.SimSite(certs, tls=False)
    yield server
    server.close()


def run_in_thread(fn):
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    return thread
