#!/usr/bin/env python3
"""Video-finding agent.

Give it a topic; it searches the web for videos (YouTube, Vimeo, Dailymotion, Internet Archive, ...),
de-duplicates the results and prints a ranked list. Works with no API keys. If ANTHROPIC_API_KEY is
set, Claude re-ranks the results by how well they match what you asked for and says why.

Usage:
    python -m finder.video_agent "css grid tutorial for beginners"
    python -m finder.video_agent "css flexbox" --max 15 --site youtube.com --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import urlparse

from . import safety

# Sites searched in addition to DuckDuckGo's general video index.
VIDEO_SITES = ["youtube.com", "vimeo.com", "dailymotion.com", "archive.org", "ted.com"]
RANKING_MODEL = os.environ.get("MOLECULE_RANK_MODEL", "claude-sonnet-5-5")


def host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _duration(seconds) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else ""


def youtube_search(query: str, n: int = 10) -> list[dict]:
    """Search YouTube directly through yt-dlp (works even if DuckDuckGo is blocked)."""
    import yt_dlp

    with yt_dlp.YoutubeDL({"quiet": True, "extract_flat": True, "skip_download": True}) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    return [{"title": e.get("title", ""), "url": f"https://www.youtube.com/watch?v={e['id']}",
             "source": "YouTube", "duration": _duration(e.get("duration")),
             "description": (e.get("description") or "")[:200], "published": ""}
            for e in (info.get("entries") or []) if e and e.get("id")]


def search_videos(query: str, max_results: int = 10, site: str | None = None,
                  warnings: list | None = None) -> list[dict]:
    """Search the web's video index, YouTube, and per-site web searches."""
    from ddgs import DDGS

    results: list[dict] = []
    ddgs = DDGS()
    warnings = warnings if warnings is not None else []

    def safe(fn, *args, **kwargs):
        try:
            return list(fn(*args, **kwargs))
        except Exception as error:  # a failing source shouldn't kill the agent
            if "No results found" in str(error):  # just an empty search, not an error
                return []
            message = str(error).split(" > ")[0][:140]
            print(f"  [warn] source failed: {error}", file=sys.stderr)
            if message not in warnings:
                warnings.append(message)
            return []

    if not site or "youtube" in site:
        results += safe(youtube_search, query, max_results)
    q = f"{query} site:{site}" if site else query
    for r in safe(ddgs.videos, q, max_results=max_results, safesearch=safety.SAFE_SEARCH):
        results.append({"title": r.get("title", ""), "url": r.get("content", ""),
                        "source": r.get("publisher") or host(r.get("content", "")),
                        "duration": r.get("duration", ""), "description": (r.get("description") or "")[:200],
                        "published": r.get("published", "")})
    if not site:  # widen the net: look on other video sites too
        for s in VIDEO_SITES:
            for r in safe(ddgs.text, f"{query} video site:{s}", max_results=3, safesearch=safety.SAFE_SEARCH):
                results.append({"title": r.get("title", ""), "url": r.get("href", ""),
                                "source": host(r.get("href", "")), "duration": "",
                                "description": (r.get("body") or "")[:200], "published": ""})
    return results


def dedupe(results: list[dict]) -> list[dict]:
    seen, out = set(), []
    for r in results:
        key = r["url"].split("&")[0].rstrip("/")
        if r["url"] and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def rank_with_claude(query: str, results: list[dict]) -> list[dict]:
    """Optional: let Claude judge relevance and write a one-line reason."""
    import anthropic

    listing = "\n".join(f"{i}. {r['title']} ({r['source']}) - {r['description']}" for i, r in enumerate(results))
    message = anthropic.Anthropic().messages.create(
        model=RANKING_MODEL, max_tokens=2000,
        messages=[{"role": "user", "content": (
            f"A user wants videos about: {query!r}\n\nCandidates:\n{listing}\n\n"
            "Return ONLY a JSON list, best match first, of objects "
            '{"i": <index>, "why": "<one short sentence>"}. Drop clearly irrelevant ones.')}])
    text = message.content[0].text
    ranked = json.loads(text[text.index("["): text.rindex("]") + 1])
    return [{**results[item["i"]], "why": item.get("why", "")}
            for item in ranked if isinstance(item.get("i"), int) and 0 <= item["i"] < len(results)]


def run(query: str, max_results: int, site: str | None, use_ai: bool, warnings: list | None = None) -> list[dict]:
    query = safety.check_query(query)              # raises ValueError for blocked/invalid searches
    max_results = safety.clamp_count(max_results)  # never more than the safety cap
    if site and safety.is_blocked_host(f"https://{site}"):
        raise ValueError("That site isn't supported.")
    warnings = warnings if warnings is not None else []
    print(f"Searching for: {query}", file=sys.stderr)
    results, hidden = safety.filter_results(dedupe(search_videos(query, max_results, site, warnings)))
    if hidden:
        warnings.append(f"{hidden} result(s) hidden by the safety filter.")
    print(f"Found {len(results)} unique candidates", file=sys.stderr)
    if use_ai and results and os.environ.get("ANTHROPIC_API_KEY"):
        try:
            print("Ranking with Claude...", file=sys.stderr)
            results = rank_with_claude(query, results)
        except Exception as error:
            print(f"  [warn] AI ranking skipped: {error}", file=sys.stderr)
            warnings.append(f"Claude ranking skipped: {str(error)[:100]}")
    return results[:max_results]


def main(argv=None):
    p = argparse.ArgumentParser(description="Find videos anywhere on the internet.")
    p.add_argument("query", help="what you want videos about")
    p.add_argument("--max", type=int, default=10, help="max results (default 10)")
    p.add_argument("--site", help="limit to one site, e.g. youtube.com")
    p.add_argument("--no-ai", action="store_true", help="skip Claude ranking")
    p.add_argument("--json", action="store_true", help="print JSON instead of text")
    a = p.parse_args(argv)
    try:
        results = run(a.query, a.max, a.site, not a.no_ai)
    except ValueError as error:
        sys.exit(str(error))
    if a.json:
        print(json.dumps(results, indent=2))
        return
    if not results:
        print("No videos found.")
        return
    for n, r in enumerate(results, 1):
        duration = f" [{r['duration']}]" if r["duration"] else ""
        print(f"\n{n}. {r['title']}{duration}\n   {r['source']}  {r['url']}")
        if r.get("why"):
            print(f"   why: {r['why']}")


if __name__ == "__main__":
    main()
