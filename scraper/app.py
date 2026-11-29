#!/usr/bin/env python3
"""Web UI for the video agent. Run:  python app.py  then open http://127.0.0.1:5000"""
import os
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # so `finder` and `molecule` import from here

from flask import Flask, abort, jsonify, request, send_file, send_from_directory  # noqa: E402

import finder  # noqa: E402
from finder import reddit_source, safety, site_scraper, video_agent  # noqa: E402

VERSION = "v14"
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


decorate = finder.decorate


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
        data = finder.find_site_videos(url)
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
