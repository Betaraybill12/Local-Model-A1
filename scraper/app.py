#!/usr/bin/env python3
"""Web UI for the video agent. Run:  python app.py  then open http://127.0.0.1:5000"""
import os
import re
import shutil
import tempfile
from urllib.parse import parse_qs, urlparse

import _bootstrap  # noqa: F401  (must come first: puts the shared finder package on sys.path)

# isort: split
import site_scraper
from flask import Flask, abort, jsonify, request, send_file, send_from_directory

from finder import reddit_source, safety, video_agent

VERSION = "v13"
app = Flask(__name__, static_folder="static")


@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store"  # always load the newest page
    return resp


@app.before_request
def limit_requests():
    if request.path.startswith("/api/") and safety.rate_limited(request.remote_addr or "local"):
        return jsonify(error="Too many requests - wait a minute and try again."), 429


@app.get("/api/version")
def version():
    return jsonify(version=VERSION)


def embed_url(url: str) -> str | None:
    """Turn a normal video page URL into an embeddable player URL (or None)."""
    u = urlparse(url)
    h = u.netloc.lower().removeprefix("www.")
    if h in ("youtube.com", "m.youtube.com"):
        vid = parse_qs(u.query).get("v", [None])[0]
        if not vid:
            m = re.match(r"/(?:shorts|embed|live)/([\w-]{11})", u.path)
            vid = m.group(1) if m else None
        return f"https://www.youtube-nocookie.com/embed/{vid}" if vid else None
    if h == "youtu.be":
        return f"https://www.youtube-nocookie.com/embed/{u.path.strip('/')}"
    if h == "vimeo.com":
        m = re.match(r"/(\d+)", u.path)
        return f"https://player.vimeo.com/video/{m.group(1)}" if m else None
    if h == "dailymotion.com":
        m = re.match(r"/video/([\w]+)", u.path)
        return f"https://www.dailymotion.com/embed/video/{m.group(1)}" if m else None
    if h == "archive.org":
        m = re.match(r"/details/([^/]+)", u.path)
        return f"https://archive.org/embed/{m.group(1)}" if m else None
    return None


def decorate(r: dict) -> dict:
    """Add the player URL and a thumbnail to a result."""
    r["embed"] = embed_url(r["url"])
    m = re.search(r"youtube-nocookie\.com/embed/([\w-]{11})", r["embed"] or "")
    if m:
        r["thumb"] = f"https://i.ytimg.com/vi/{m.group(1)}/hqdefault.jpg"
    else:
        r.setdefault("thumb", None)
    return r


def is_safe_url(url: str) -> bool:
    return site_scraper.is_public_url(url)


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/api/search")
def search():
    warnings: list = []
    try:
        results = video_agent.run(request.args.get("q", ""), safety.clamp_count(request.args.get("max")),
                                  None, True, warnings)
    except ValueError as e:  # blocked or invalid search
        return jsonify(error=str(e)), 400
    return jsonify(results=[decorate(r) for r in results], warnings=warnings)


GENERIC_HINT = ("No videos found. Try a page with embedded videos, a channel or a playlist.")
YOUTUBE_HINT = ("YouTube's homepage is personalised, so it can't be read. Try a channel "
                "(youtube.com/@name/videos), a playlist, or a search page like "
                "youtube.com/results?search_query=css+grid")


def find_videos(url: str) -> dict:
    """Try each way of finding videos in turn and stop at the first that works.

    1. plain HTML        2. yt-dlp (channels, playlists, known sites)
    3. headless browser  4. follow links to individual video pages
    Steps 1, 3 and 4 only run if the site's robots.txt allows it. Captcha, age-check and
    login pages are reported (PageBlocked) and never bypassed.
    """
    robots_ok = safety.robots_allows(url)
    data: dict = {"page_title": urlparse(url).netloc, "results": []}
    html = ""
    if robots_ok:
        data = site_scraper.scrape_site(url)              # 1) may raise PageBlocked
        html = data.pop("html", "")
    if not data["results"]:
        try:                                              # 2)
            data["results"] = site_scraper.scrape_with_ytdlp(url)
        except Exception:
            pass
    if not data["results"] and robots_ok:                 # 3)
        try:
            data = site_scraper.scrape_rendered(url)
            html, final = data.pop("html", ""), data.pop("final", url)
            data["note"] = "This page uses JavaScript, so it was opened in a headless browser."
            if not data["results"] and not safety.detect_block(html):   # 4)
                data["results"] = site_scraper.crawl_video_pages(html, final)
                if data["results"]:
                    data["note"] = "Followed links on this page to find the videos."
        except ImportError:
            data["hint"] = ("This site needs a headless browser. Run:  pip install playwright  "
                            "then:  playwright install chromium  and restart the app.")
            return data
        except site_scraper.PageBlocked:
            raise
        except Exception as e:
            data["error_detail"] = str(e)[:150]
    if not data["results"]:                               # explain the empty result honestly
        block = safety.detect_block(html)
        if not robots_ok:
            data["hint"] = safety.ROBOTS_MESSAGE
        elif block:
            data["hint"], data["blocked"] = block[1], block[0]
        elif urlparse(url).netloc.lower().removeprefix("www.").endswith("youtube.com"):
            data["hint"] = YOUTUBE_HINT
        else:
            data["hint"] = GENERIC_HINT
    return data


@app.get("/api/site")
def site():
    raw = request.args.get("url", "").strip()
    listing = reddit_source.parse_listing(raw)  # check first: "r/funny" is not a web address
    url = "https://" + raw if raw and "://" not in raw else raw
    if safety.is_blocked_host(url) or safety.looks_adult(raw):
        return jsonify(error="That site isn't supported."), 400
    if listing:  # a subreddit: use Reddit's own listing data
        sub, sort, t = listing
        try:
            data = reddit_source.fetch_listing(sub, sort, t)
        except RuntimeError as e:
            return jsonify(error=str(e)), 502
        data["page_title"] = f"r/{sub} ({sort}{', ' + t if sort in ('top', 'controversial') else ''})"
        data["results"] = [decorate(r) for r in data["results"]]
        notes = ["Videos only. The in-page preview has no sound; Download includes it (needs ffmpeg)."]
        if data.pop("skipped_nsfw", 0):
            notes.append("Adult-flagged posts were left out.")
        data["note"] = " ".join(notes)
        if not data["results"]:
            data["hint"] = "No video posts found in that listing. Try a video-heavy subreddit, or a longer time range (?t=all)."
        return jsonify(data)
    try:
        data = find_videos(url)
    except site_scraper.PageBlocked as b:
        return jsonify(page_title=urlparse(url).netloc, results=[], hint=b.message, blocked=b.code)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        return jsonify(error=f"Couldn't load that page: {str(e)[:150]}"), 502
    data["results"] = [decorate(r) for r in data["results"]]
    return jsonify(data)


def js_runtimes() -> dict:
    """YouTube downloads need a JavaScript runtime. yt-dlp only checks for Deno by default."""
    return {n: {} for n in ("deno", "node", "bun") if shutil.which(n)}


def friendly_error(e: Exception) -> str:
    msg = str(e)
    if "410" in msg or "403" in msg or "Gone" in msg:
        tip = "" if js_runtimes() else " Also install Node.js (nodejs.org), which YouTube downloads need."
        return ("The video host refused the file (HTTP 410/403). The link may have expired, or yt-dlp is out "
                "of date. Run:  pip install -U \"yt-dlp[default]\"  and restart." + tip)
    if "Requested format is not available" in msg:
        return ("No downloadable format was found. Update yt-dlp: pip install -U \"yt-dlp[default]\"" +
                ("" if js_runtimes() else " and install Node.js (nodejs.org)."))
    if "DRM" in msg or "drm" in msg:
        return "This video is copy-protected (DRM), so it can't be downloaded. Use Open original to watch it."
    if "Unsupported URL" in msg or "No downloadable video" in msg:
        return ("Couldn't find a downloadable video on that page. It may need a login, be copy-protected, "
                "or only play inside the site. Try Open original, or paste the direct video link.")
    return "Download failed: " + msg[:200]


def ytdlp_download(url: str, tmp: str, referer: str | None = None) -> str:
    import yt_dlp

    opts = {"outtmpl": os.path.join(tmp, "%(title).80B.%(ext)s"),
            "format": "best[ext=mp4]/best", "noplaylist": True, "quiet": True,
            "retries": 3, "fragment_retries": 3, "js_runtimes": js_runtimes() or {"deno": {}}}
    if referer:
        opts["http_headers"] = {"Referer": referer}
    try:
        import yt_dlp_ejs  # noqa: F401  (bundled solver script)
    except ImportError:
        opts["remote_components"] = ["ejs:github"]  # otherwise let yt-dlp fetch it
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return ydl.prepare_filename(info)


def fetch_video(url: str, tmp: str) -> str:
    """Try several ways to get the video file. Returns the local path or raises the first error."""
    first_error: Exception | None = None

    def attempt(fn, *a, **kw):
        nonlocal first_error
        try:
            return fn(*a, **kw)
        except Exception as e:  # keep the first, most informative, error
            first_error = first_error or e
            return None

    # 1) a plain video file: just download it
    if site_scraper.is_direct_media(url):
        path = attempt(site_scraper.download_direct, url, tmp, referer=url.rsplit("/", 1)[0] + "/")
        if path:
            return path
    # 2) yt-dlp: ~1000 supported sites, plus a generic mode for embedded videos and streams
    path = attempt(ytdlp_download, url, tmp)
    if path:
        return path
    # 3) last resort: open the page in a headless browser, find the real media address it loads
    try:
        found = site_scraper.scrape_rendered(url)["results"]
    except Exception:
        found = []
    for r in found:
        if not site_scraper.STREAM.search(urlparse(r["url"]).path):
            continue  # only real media files / streams
        if site_scraper.is_direct_media(r["url"]) and not r["url"].lower().split("?")[0].endswith(".m3u8"):
            path = attempt(site_scraper.download_direct, r["url"], tmp, referer=url)
        else:
            path = attempt(ytdlp_download, r["url"], tmp, referer=url)
        if path:
            return path
    raise first_error or RuntimeError("No downloadable video found on that page.")


@app.get("/api/download")
def download():
    url = request.args.get("url", "")
    if not is_safe_url(url) or safety.is_blocked_host(url):
        abort(400, "Bad URL")
    tmp = tempfile.mkdtemp(prefix="vdl_")
    try:
        path = fetch_video(url, tmp)
        resp = send_file(path, as_attachment=True)
        resp.call_on_close(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return resp
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return jsonify(error=friendly_error(e)), 502


if __name__ == "__main__":
    import socket

    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 5000)) == 0:
            raise SystemExit("\nPort 5000 is already in use - an OLD copy of this app is probably still "
                             "running.\nClose its terminal window (or press Ctrl+C in it), then run again.\n")
    print(f"\nVideo Finder {VERSION} running -> open http://127.0.0.1:5000")
    rt = list(js_runtimes())
    print("JavaScript runtime for YouTube downloads:", rt[0] if rt else
          "NONE FOUND - install Node.js from nodejs.org or downloads may fail", "\n")
    app.run(host="127.0.0.1", port=5000, debug=False)
