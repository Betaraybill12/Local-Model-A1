"""Read video metadata out of HTML: schema.org JSON-LD, Open Graph tags, <video>, <iframe> and links."""
from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

from .netsafe import public_https_url, site_key
from .providers import canonical_video, official_embed

DIRECT_SUFFIXES = {".mp4", ".webm", ".m4v"}


class Entry(NamedTuple):
    """One catalog row. Field order matches the ``links`` table columns used by ``store_catalog``."""
    title: str
    provider: str
    url: str
    free: bool
    preview: str | None = None
    overview: str | None = None
    duration: str | None = None
    embed: str | None = None
    poster: str | None = None


def direct_media_url(url: str) -> bool:
    """A plain HTTPS video file address with no query string or fragment."""
    if not public_https_url(url):
        return False
    parsed = urlsplit(url)
    return not parsed.query and not parsed.fragment and Path(parsed.path).suffix.lower() in DIRECT_SUFFIXES


def thumbnail_url(value, source):
    for candidate in value if isinstance(value, list) else [value]:
        if isinstance(candidate, dict):
            candidate = candidate.get("contentUrl") or candidate.get("url")
        if isinstance(candidate, str) and candidate.strip():
            try:
                resolved = urljoin(source, candidate.strip())
            except ValueError:
                continue
            if public_https_url(resolved):
                return resolved
    return None


class VideoMetadata(HTMLParser):
    """Collects everything a page says about its videos in a single pass."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts: list[str] = []
        self.poster = None
        self.block = None
        self.social: dict[str, str] = {}
        self.frames: list[tuple[str, str]] = []
        self.files: list[str] = []
        self.page_title = None
        self.title_text = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag in ("video", "source") and len(self.files) < 50:
            if isinstance(values.get("src"), str) and values["src"].strip():
                self.files.append(values["src"].strip())
            if tag == "video" and not self.poster and isinstance(values.get("poster"), str):
                self.poster = values["poster"]
        if tag in ("iframe", "embed") and len(self.frames) < 100:
            source = values.get("src") or values.get("data-src")
            if isinstance(source, str) and source.strip():
                self.frames.append((source.strip(), values.get("title") or ""))
        if tag == "title" and self.page_title is None:
            self.title_text = []
        if tag == "meta":
            key = values.get("property") or values.get("name")
            if key and key.startswith(("og:", "twitter:player")) and isinstance(values.get("content"), str):
                self.social.setdefault(key, values["content"])
            if key in ("og:image", "twitter:image") and not self.poster:
                self.poster = values.get("content")
        if tag == "script" and values.get("type") == "application/ld+json":
            self.block = []

    def handle_data(self, data):
        if self.block is not None:
            self.block.append(data)
        if self.title_text is not None:
            self.title_text.append(data)

    def handle_endtag(self, tag):
        if tag == "title" and self.title_text is not None:
            self.page_title = " ".join("".join(self.title_text).split())[:200] or None
            self.title_text = None
        if tag == "script" and self.block is not None:
            self.scripts.append("".join(self.block))
            self.block = None


def parse(document: str) -> VideoMetadata:
    markup = VideoMetadata()
    markup.feed(document)
    markup.close()
    return markup


def video_objects(markup: VideoMetadata, limit: int = 5000):
    """Every schema.org VideoObject in a page's JSON-LD (lists and nested graphs included), in order."""
    seen = 0
    for block in markup.scripts:
        try:
            data = json.loads(block)
        except (ValueError, RecursionError):
            continue
        pending = [data]
        while pending and seen < limit:
            item = pending.pop()
            seen += 1
            if isinstance(item, list):
                pending.extend(reversed(item))
                continue
            if not isinstance(item, dict):
                continue
            kind = item.get("@type")
            if kind == "VideoObject" or isinstance(kind, list) and "VideoObject" in kind:
                yield item
            for key in reversed(("@graph", "mainEntity", "itemListElement", "item", "hasPart", "video")):
                if key in item:
                    pending.append(item[key])


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def video_entry(item, page_url, link_url, include_media, poster_fallback=None) -> Entry | None:
    title = item.get("name")
    if not isinstance(title, str) or not title.strip():
        return None
    preview = None
    media = item.get("contentUrl")
    if include_media and isinstance(media, str):
        resolved = urljoin(page_url, media)
        if direct_media_url(resolved):
            preview = resolved
    embed = item.get("embedUrl")
    embed = urljoin(page_url, embed) if include_media and isinstance(embed, str) else None
    if embed and public_https_url(embed):
        # A supported service's player is always usable; any other embed must be on the page's own origin.
        embed = official_embed(embed) or (
            embed if urlsplit(embed).netloc.lower() == urlsplit(page_url).netloc.lower() else None)
    else:
        embed = None
    return Entry(title.strip()[:200], urlsplit(link_url).hostname[:100], link_url,
                 item.get("isAccessibleForFree") is True, preview,
                 _text(item.get("description"), 2000), _text(item.get("duration"), 32), embed,
                 thumbnail_url(item.get("thumbnailUrl"), page_url) or poster_fallback)


def page_entries(markup, source, include_media, limit=50) -> list[Entry]:
    """All videos a page describes. A video with its own same-site URL gets that link; one without
    shares the page URL, and only the first such video is kept because they could not be told apart."""
    items = list(video_objects(markup))
    poster = thumbnail_url(markup.poster, source) if len(items) == 1 else None
    entries, used = [], set()
    for item in items:
        if len(entries) >= limit:
            break
        target = source
        own = item.get("url")
        if isinstance(own, str):
            try:
                resolved = urljoin(source, own).partition("#")[0]
            except ValueError:
                resolved = ""
            if public_https_url(resolved) and site_key(resolved) == site_key(source):
                target = resolved
        if target in used:
            continue
        entry = video_entry(item, source, target, include_media, poster)
        if entry:
            entries.append(entry)
            used.add(target)
    return entries


def social_entry(markup, source, include_media) -> Entry | None:
    """Fallback for pages that publish Open Graph or Twitter player tags instead of JSON-LD."""
    tags = markup.social
    title = tags.get("og:title")
    kind = tags.get("og:type", "")
    candidates = [tags[key] for key in ("og:video:secure_url", "og:video:url", "og:video", "twitter:player")
                  if tags.get(key)]
    if not (isinstance(title, str) and title.strip() and (kind.startswith("video") or candidates)):
        return None
    preview = embed = None
    if include_media:
        for candidate in candidates:
            resolved = urljoin(source, candidate)
            if not public_https_url(resolved):
                continue
            if preview is None and direct_media_url(resolved):
                preview = resolved
            embed = embed or official_embed(resolved)
    return Entry(title.strip()[:200], urlsplit(source).hostname[:100], source, False, preview,
                 _text(tags.get("og:description"), 2000), None, embed,
                 thumbnail_url(tags.get("og:image"), source))


def embedded_entries(markup, source, limit=20) -> list[Entry]:
    """Videos a page embeds from supported services, as entries that play through each official embed."""
    found: dict[str, tuple[str, str]] = {}
    for raw, label in markup.frames:
        try:
            known = canonical_video(urljoin(source, raw))
        except ValueError:
            continue
        if known and known[1] not in found:
            found[known[1]] = (known[0], " ".join(label.split()))
        if len(found) >= limit:
            break
    base = markup.page_title or f"Video from {urlsplit(source).hostname}"
    entries = []
    for number, (url, (service, label)) in enumerate(found.items(), 1):
        title = label or (base if len(found) == 1 else f"{base} (video {number})")
        entries.append(Entry(title[:200], service, url, False))
    return entries


def direct_files(markup, source) -> list[str]:
    """Direct HTTPS video files named by the page's <video> and <source> tags."""
    found = []
    for raw in markup.files:
        try:
            resolved = urljoin(source, raw)
        except ValueError:
            continue
        if direct_media_url(resolved):
            found.append(resolved)
    return list(dict.fromkeys(found))[:10]


class PageLinks(HTMLParser):
    """Same-site links on a listing page, its <nav> menu labels and its rel="next" link."""

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.menu: dict[str, str] = {}
        self.urls: dict[str, None] = {}
        self.in_nav = 0
        self.href = None
        self.label: list[str] = []
        self.next = None

    def _same_site(self, target):
        url = urljoin(self.source, target).partition("#")[0]
        return url if public_https_url(url) and site_key(url) == site_key(self.source) else None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "nav":
            self.in_nav += 1
        if tag in ("a", "link") and self.next is None and "next" in (values.get("rel") or "").lower().split():
            url = self._same_site(values["href"]) if values.get("href") else None
            if url:
                self.next = url
        if tag == "a":
            self.href = None
            self.label = []
            url = self._same_site(values["href"]) if values.get("href") else None
            if url:
                self.href = url
                self.urls[url] = None
                if values.get("aria-label"):
                    self.label.append(values["aria-label"])

    def handle_data(self, data):
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = max(0, self.in_nav - 1)
        if tag == "a":
            label = " ".join(" ".join(self.label).split())
            if self.in_nav and self.href and label:
                self.menu[self.href] = label[:100]
            self.href = None
