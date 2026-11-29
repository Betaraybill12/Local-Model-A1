"""Title lookups: the services' own oEmbed endpoints and TMDB."""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener

from .netsafe import NoRedirect, public_https_url
from .providers import (POSTER_HOSTS, archive_item_id, dailymotion_video_id, vimeo_video,
                        youtube_video_id)


class LookupError_(Exception):
    """Carries an HTTP status and user-facing message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _get_json(target: str, headers: dict, limit: int = 65536, timeout: float = 8):
    request = Request(target, headers=headers)
    with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
        return json.loads(response.read(limit))


def oembed(value: str) -> dict:
    """{'title','author','thumbnail'} for a YouTube, Vimeo, Dailymotion or Internet Archive link."""
    video, vimeo, daily, item = (youtube_video_id(value), vimeo_video(value),
                                 dailymotion_video_id(value), archive_item_id(value))
    if daily:
        service = "Dailymotion"
        target = "https://www.dailymotion.com/services/oembed?" + urlencode(
            {"url": f"https://www.dailymotion.com/video/{daily}", "format": "json"})
    elif video:
        service = "YouTube"
        target = "https://www.youtube.com/oembed?" + urlencode(
            {"url": f"https://www.youtube.com/watch?v={video}", "format": "json"})
    elif vimeo:
        service = "Vimeo"
        page = f"https://vimeo.com/{vimeo[0]}" + (f"/{vimeo[1]}" if vimeo[1] else "")
        target = "https://vimeo.com/api/oembed.json?" + urlencode({"url": page})
    elif item:
        service = "Internet Archive"
        target = "https://archive.org/advancedsearch.php?" + urlencode(
            [("q", f"identifier:{item}"), ("fl[]", "title"), ("fl[]", "creator"), ("rows", "1"), ("output", "json")])
    else:
        raise LookupError_(400, "Enter a YouTube, Vimeo, Dailymotion or Internet Archive link.")
    try:
        data = _get_json(target, {"Accept": "application/json"})
    except (OSError, ValueError):
        raise LookupError_(502, f"{service} returned no details. The video may be private or removed.") from None
    if service == "Internet Archive" and isinstance(data, dict):
        response = data.get("response")
        docs = response.get("docs") if isinstance(response, dict) else None
        doc = docs[0] if isinstance(docs, list) and docs and isinstance(docs[0], dict) else {}
        creator = doc.get("creator")
        data = {"title": doc.get("title"),
                "author_name": ", ".join(creator) if isinstance(creator, list) else creator}
    if not isinstance(data, dict):
        raise LookupError_(502, f"{service} returned an unexpected response.")

    def text(key, limit):
        return data[key].strip()[:limit] if isinstance(data.get(key), str) else ""

    thumbnail = data.get("thumbnail_url")
    host = (urlsplit(thumbnail).hostname or "") if public_https_url(thumbnail) else ""
    return {"title": text("title", 200), "author": text("author_name", 100),
            "thumbnail": thumbnail if host.endswith(POSTER_HOSTS) else None}


def tmdb_search(term: str, token: str | None) -> list[dict]:
    if not token:
        raise LookupError_(503, "Set TMDB_TOKEN to enable online title lookup.")
    if not 1 <= len(term) <= 200:
        raise LookupError_(400, "Enter a title of up to 200 characters.")
    params = urlencode({"query": term, "include_adult": "false"})
    try:
        results = _get_json(f"https://api.themoviedb.org/3/search/multi?{params}",
                            {"Authorization": f"Bearer {token}", "Accept": "application/json"},
                            limit=2 * 1024 * 1024)["results"]
    except (OSError, ValueError, KeyError, TypeError):
        raise LookupError_(502, "TMDB lookup failed. Check your token or try again.") from None
    if not isinstance(results, list):
        raise LookupError_(502, "Unexpected TMDB response.")
    items = []
    for row in results:
        if not isinstance(row, dict) or type(row.get("id")) is not int:
            continue
        kind = row.get("media_type")
        if kind not in ("movie", "tv") or row.get("adult"):
            continue
        path = row.get("poster_path")
        poster = (f"https://image.tmdb.org/t/p/w342{path}"
                  if isinstance(path, str) and re.fullmatch(r"/[a-zA-Z0-9._-]+", path) else None)
        items.append({"poster": poster, "overview": row.get("overview"),
                      "type": "Movie" if kind == "movie" else "TV show",
                      "title": row.get("title") or row.get("name"),
                      "year": (row.get("release_date") or row.get("first_air_date") or "")[:4],
                      "url": f"https://www.themoviedb.org/{kind}/{int(row['id'])}/watch"})
    return items
