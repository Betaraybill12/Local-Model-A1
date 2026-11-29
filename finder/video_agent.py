#!/usr/bin/env python3
"""Video-finding agent.

Give it a topic; it searches the web for videos (YouTube, Vimeo, Dailymotion,
Internet Archive, TikTok, etc.), de-duplicates the results, and prints a ranked list.

Works with no API keys. If ANTHROPIC_API_KEY is set, Claude re-ranks the results
by how well they match what you asked for and says why.

Usage:
    python video_agent.py "css grid tutorial for beginners"
    python video_agent.py "css flexbox" --max 15 --site youtube.com --json
"""
import argparse
import json
import os
import re
import sys
from urllib.parse import parse_qsl, urlencode, urlparse

from ddgs import DDGS

from . import safety
from .formatting import format_duration

# Sites searched in addition to DuckDuckGo's general video index.
VIDEO_SITES = ["youtube.com", "vimeo.com", "dailymotion.com", "archive.org", "ted.com"]


def host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def youtube_search(query: str, n: int = 10) -> list[dict]:
    """Search YouTube directly through yt-dlp (works even if DuckDuckGo is blocked)."""
    import yt_dlp

    opts = {"quiet": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        d = e.get("duration")
        out.append({
            "title": e.get("title", ""),
            "url": f"https://www.youtube.com/watch?v={e['id']}",
            "source": "YouTube",
            "duration": format_duration(d),
            "description": (e.get("description") or "")[:200],
            "published": "",
        })
    return out


def search_videos(query: str, max_results: int = 10, site: str | None = None,
                  warnings: list | None = None) -> list[dict]:
    """Tool #1: search the web's video index, YouTube, and per-site web searches."""
    results: list[dict] = []
    ddgs = DDGS()
    warnings = warnings if warnings is not None else []

    def safe(fn, *args, **kwargs):
        try:
            return list(fn(*args, **kwargs))
        except Exception as e:  # a failing source shouldn't kill the agent
            if "No results found" in str(e):  # just an empty search, not an error
                return []
            msg = str(e).split(" > ")[0][:140]
            print(f"  [warn] source failed: {e}", file=sys.stderr)
            if msg not in warnings:
                warnings.append(msg)
            return []

    if not site or "youtube" in site:
        results += safe(youtube_search, query, max_results)

    q = f"{query} site:{site}" if site else query
    for r in safe(ddgs.videos, q, max_results=max_results, safesearch=safety.SAFE_SEARCH):
        results.append({
            "title": r.get("title", ""),
            "url": r.get("content", ""),
            "source": r.get("publisher") or host(r.get("content", "")),
            "duration": r.get("duration", ""),
            "description": (r.get("description") or "")[:200],
            "published": r.get("published", ""),
        })

    if not site:  # widen the net: look on other video sites too
        for s in VIDEO_SITES:
            for r in safe(ddgs.text, f"{query} video site:{s}", max_results=3, safesearch=safety.SAFE_SEARCH):
                results.append({
                    "title": r.get("title", ""),
                    "url": r.get("href", ""),
                    "source": host(r.get("href", "")),
                    "duration": "",
                    "description": (r.get("body") or "")[:200],
                    "published": "",
                })
    return results


TRACKING_PARAMS = re.compile(r"^(utm_.*|fbclid|gclid|dclid|msclkid|igshid|si|pp|feature|ref|ref_src)$", re.I)


def dedupe_key(url: str) -> str:
    """A canonical form of a result URL, so the same video found twice is only listed once.

    Ignores the scheme, a leading www./m., fragments, trailing slashes and tracking parameters.
    YouTube links keep only the video id, so a playlist or timestamp variant matches the plain link.
    """
    parts = urlparse(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)]
    if host in ("youtube.com", "youtube-nocookie.com") and parts.path == "/watch":
        query = [(k, v) for k, v in query if k == "v"]
    if host == "youtu.be" and len(parts.path.strip("/")) == 11:
        host, parts, query = "youtube.com", parts._replace(path="/watch"), [("v", parts.path.strip("/"))]
    return f"{host}{parts.path.rstrip('/')}?{urlencode(sorted(query))}" if query else f"{host}{parts.path.rstrip('/')}"


def dedupe(results: list[dict]) -> list[dict]:
    seen, out = set(), []
    for r in results:
        url = r.get("url") or ""
        key = dedupe_key(url) if url else ""
        if key and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def rank_with_claude(query: str, results: list[dict]) -> list[dict]:
    """Tool #2 (optional): let Claude judge relevance and write a one-line reason."""
    import anthropic

    client = anthropic.Anthropic()
    listing = "\n".join(f"{i}. {r['title']} ({r['source']}) - {r['description']}"
                        for i, r in enumerate(results))
    msg = client.messages.create(
        model="claude-sonnet-5-5",
        max_tokens=2000,
        messages=[{"role": "user", "content": (
            f"A user wants videos about: {query!r}\n\nCandidates:\n{listing}\n\n"
            "Return ONLY a JSON list, best match first, of objects "
            '{"i": <index>, "why": "<one short sentence>"}. Drop clearly irrelevant ones.')}],
    )
    text = next((block.text for block in msg.content if getattr(block, "type", "") == "text"), "")
    ranked = json.loads(text[text.index("["): text.rindex("]") + 1])
    out, used = [], set()
    for item in ranked:
        # Skip malformed entries instead of losing the whole ranking.
        index = item.get("i") if isinstance(item, dict) else None
        if type(index) is int and 0 <= index < len(results) and index not in used:
            used.add(index)
            why = item.get("why")
            out.append({**results[index], "why": why.strip()[:200] if isinstance(why, str) else ""})
    return out


def run(query: str, max_results: int, site: str | None, use_ai: bool,
        warnings: list | None = None) -> list[dict]:
    query = safety.check_query(query)              # raises ValueError for blocked/invalid searches
    max_results = safety.clamp_count(max_results)  # never more than the safety cap
    if site and safety.is_blocked_host(f"https://{site}"):
        raise ValueError("That site isn't supported.")
    print(f"Searching for: {query}", file=sys.stderr)
    warnings = warnings if warnings is not None else []
    results, hidden = safety.filter_results(dedupe(search_videos(query, max_results, site, warnings)))
    if hidden:
        warnings.append(f"{hidden} result(s) hidden by the safety filter.")
    print(f"Found {len(results)} unique candidates", file=sys.stderr)
    if use_ai and results and os.environ.get("ANTHROPIC_API_KEY"):
        try:
            print("Ranking with Claude...", file=sys.stderr)
            results = rank_with_claude(query, results)
        except Exception as e:
            print(f"  [warn] AI ranking skipped: {e}", file=sys.stderr)
            warnings.append(f"Claude ranking skipped: {str(e)[:100]}")
    return results[:max_results]


def main():
    p = argparse.ArgumentParser(description="Find videos anywhere on the internet.")
    p.add_argument("query", help="what you want videos about")
    p.add_argument("--max", type=int, default=10, help="max results (default 10)")
    p.add_argument("--site", help="limit to one site, e.g. youtube.com")
    p.add_argument("--no-ai", action="store_true", help="skip Claude ranking")
    p.add_argument("--json", action="store_true", help="print JSON instead of text")
    a = p.parse_args()

    try:
        results = run(a.query, a.max, a.site, not a.no_ai)
    except ValueError as e:
        sys.exit(str(e))
    if a.json:
        print(json.dumps(results, indent=2))
        return
    if not results:
        print("No videos found.")
        return
    for n, r in enumerate(results, 1):
        dur = f" [{r['duration']}]" if r["duration"] else ""
        print(f"\n{n}. {r['title']}{dur}\n   {r['source']}  {r['url']}")
        if r.get("why"):
            print(f"   why: {r['why']}")


if __name__ == "__main__":
    main()
