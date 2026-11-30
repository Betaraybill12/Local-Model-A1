# Discovery compatibility

“Clean” describes the wording of the interface. The private catalog supports public listing and official player integrations for XVideos, Pornhub, and xHamster. The standalone companion applies its own content filters. These are separate product behaviors. A shared module should accept the relevant caller policy explicitly if the implementations are consolidated.

Use synthetic listings for review. From the application directory, run `py test_provider_compatibility.py`; from the scraper directory run `py test_safety.py`. Preserve saved-source scans, deduplication, title and thumbnail extraction, cached watch links, official embed URLs, and the browser player helpers for previously saved titles. Age-verification handoff, private-library permissions, crawl rules, and rate limits are part of the supported behavior. Document any proposed change to these behaviors before treating it as cleanup.

## Shared code and caller policy (build r8)

`finder/` is now the only copy of the safety rules, the search agent and the Reddit source. The companion in `scraper/` imports them instead of keeping its own copies, which had already drifted apart (different User-Agent text, different import style). Behavior is unchanged: both callers apply the same clean-results policy to web searches and Reddit listings.

Two things stay separate on purpose, because they implement different product policies (see the first paragraph):

- `finder/site_scraper.py` understands public listings from XVideos, Pornhub and xHamster and maps them to their official players. It is used by the private catalog.
- `scraper/site_scraper.py` refuses those hosts, and also downloads files.

If these are ever merged, the module should take the caller's policy as an explicit argument rather than inferring it.

### Fetch behavior now enforced on every path

- The finder's own fetcher (`finder.site_scraper.fetch_html`) previously skipped robots.txt and block-page reporting; the server's scans already honored both. It now checks robots.txt on every hop, and reports 401/403/429/451/503 pages as captcha, age check, sign-in or block (`PageBlocked`) rather than raising a bare HTTP error.
- The headless browser previously presented itself as a stock Chrome. It now appends `VideoFinder/1.0` like the companion, checks robots.txt before opening a page, and keeps Chromium's sandbox on unless it cannot run (as root, or with `MOLECULE_NO_SANDBOX=1`).
- `robots.txt` handling: redirects are followed by hand and never to a non-public address; a 5xx, 401 or 403 means "stay away" (RFC 9309); results are cached for an hour. In the server, a robots.txt that cannot be read is remembered for five minutes so a failing site is not hit on every page.
- `robots_allows()` no longer contacts private or loopback hosts when asked about a URL; it answers "no".
- `server.py` checks the connected socket's address at connect time (`GuardedHTTPSConnection`), closing the window between name lookup and connection that a DNS-rebinding host could use. `--allow-private-hosts` turns this off, as it does the lookup check.

### Scan pacing and rescheduling (r8)

- Requests to one site are spaced by `max(0.5 s, robots.txt Crawl-delay)`, capped at 10 s, in `polite_pause()`. It is called inside `read_page` and the sitemap fetch, so no caller can skip it, and it is shared across scan threads.
- A failed scan backs off 1, 2, 4, 8, 16 hours, then daily (`retry_delay`, stored in `auto_sources.failures`, added to existing databases on first start). Age-verification pauses do not count as failures; a success resets the count.
- `next_discovery_pages` skips pages whose sitemap `lastmod` is not newer than the last visit, until 30 days have passed.
- HEAD requests are answered with the headers GET would send and no body.
- A Reddit 429 with `Retry-After` says how long to wait (capped at one hour).

### Other fixes

- Durations of an hour or more were shown as `61:40`; they are now `1:01:40` (`finder.formatting`).
- Search de-duplication kept only the first query parameter, so `?id=1` and `?id=2` collapsed into one result while a YouTube link with `&list=` and one without did not. It now ignores tracking parameters and normalizes YouTube, `youtu.be` and `m.` links.
- A catalog batch containing the same video twice kept the later copy and lost any preview or thumbnail only the earlier copy had; fields are now merged.
- Claude re-ranking no longer discards the whole ranking because one entry in its reply is malformed.
- The IPv6 scope-id form of an address (`fe80::1%eth0`) crashed the public-address check in `finder`; it is now judged correctly.
- `server.py` no longer parses arguments, prompts, creates folders or opens the database when imported, which is what makes it testable. `--database` sets where the library is stored.

### Acceptance checks

`py -m pytest` runs everything offline (server end to end, parsers, robots.txt, block-page reporting, provider listing-to-player mapping, the companion's endpoints). `py test_provider_compatibility.py` and `py test_safety.py` in `scraper/` still work on their own.

## Feature completeness pass (build r9)

Found by walking the real UI (headless browser) through the private library, then fixed:

- **Private links that cannot play were invisible.** The private Library filtered links with `privateVideo()`, and the `local`/`sources` views that bypassed it are not reachable from the navigation. A private link to, for example, a streaming-service title could be saved but never seen, opened or removed. The Library now lists every saved link; Explore stays a grid of playable videos.
- **Saving the same address twice created duplicates** (and the old copies could not be edited, because they conflicted with each other). Saving an existing address now updates it; an edit conflicts only when it changes the address to one another link uses.
- **Edit a saved link** (`POST /api/links` with an `id`; the preview panel has an Edit link action).
- **Export and restore** (`GET /api/export`, `--restore`): see the README. Private export needs the PIN. Restore validates the whole file first.
- **Audio files** are listed and streamed, and feed audio enclosures play.
- **Sources:** feeds (RSS 2.0, RSS 1.0, Atom, Media RSS, podcasts), YouTube channel and playlist feeds, Internet Archive collections and searches, and feed autodiscovery from pages. They share `read_document()`, which applies the same public-host, robots.txt, pacing and redirect rules as page reads; XML with a document type declaration is refused.

Not covered by an automated browser test: the front-end changes were verified by driving the UI with a headless browser, but the repository has no browser test suite, and the feed, YouTube and Internet Archive scans are tested against fixtures, not the live services.

## Interface redesign (build r10)

- **No bubble design.** The circular masked tiles, the five animated `.jelly` blobs, the hero's floating orb and the drifting backdrop are gone. Tiles are portrait (2:3), six across (`--cols`), with a frosted caption; the backdrop is still. The layered, mutually overriding stylesheet was replaced by one consolidated block.
- **Liquid glass** is a CSS approximation (blur, saturation, a bright rim, an inner highlight, soft lift). It does not refract. Translucency falls back to solid fills under `prefers-reduced-transparency` or when `backdrop-filter` is unsupported.
- **Layout** follows the supplied reference: a left glass rail (a bottom tab bar under 900 px), round search and private-library buttons, a Home view with a welcome banner and category tiles. Category tiles only link to things that exist (Videos, Audio, Streaming, Explore). The reference's Collections and Photos were not built because the app has no such features. The emblem is the supplied artwork (favicon, touch icon, splash); the sidebar glyph is a vector redrawing of it.
- **The player is a floating window**, not a modal `<dialog>`. It uses `show()`, so everything else stays interactive. Consequences handled in code: a playing player must not count as an open modal (the `/` shortcut and Explore polling check `dialog[open]:not(#player)`), and the player's keyboard shortcuts only apply while focus is inside it, otherwise Space and the arrows could never scroll the page.
- **Tile colors** are limited to hues 200 to 309 so they stay within the interface palette.
- `tests/test_ui_contract.py` pins these promises statically (and the Search shortcut, which was once pointed at Home by a careless bulk edit). The visual and interaction checks were done by driving a real headless browser; the repository has no browser test suite.

## Review of the GPT version (build r11)

The GPT version changed `server.py`, `index.html`, `finder/__init__.py` and `finder/site_scraper.py` on top of r10 and left the documentation untouched. Its additions, reviewed, tested (`tests/test_gpt_features.py`, plus end-to-end runs against a real local HTTPS provider and a headless browser) and kept:

- **Private download** (`POST /api/private/download`, `save_mp4`, `write_mp4`), the download folder (`download-folder.txt`, `scan_downloads`), `.thumb` poster sidecars (`/posters/<id>`), local video delete (`/api/local-video/remove`), the Swipe stream (`/swipe-media/<id>`, the Swipe dialog), removal of an Explore source (`/api/explore-source/remove`), and the CSP fix that normalizes CRLF before hashing the page.
- **Site-specific listing parsers** in `finder/site_scraper.py` for three sites (SheeshFans, XNXX, Fapello) and special cases for them in `sync_source`. They read public listing pages through the same robots.txt-honoring fetch as every other scan. They are kept as they were; I did not extend them, and the maintainers should know the tool does not judge what those sites host.

What the tests found and what was changed:

- Removing an Explore source hid every link sharing the provider's name, including ones you saved or imported by hand, with no way to see or remove them. Only scan-produced (verified) titles are hidden now, and deliberate additions (saving the site, a web search, a restore) undo an earlier removal.
- `localhost` and `localhost:8443` were different sources; names are compared by `provider_key` (no `www.`, no port) on both sides.
- A malformed `Content-Length` showed a raw Python error; a link that is not a web page ended in "Response is not an HTML page." and skipped the extractor, now it falls back and ends in plain words (robots.txt blocks still stop it); a missing yt-dlp is named as such.
- `download-folder.txt` failed with a misleading message on a Notepad byte-order mark or a quoted path.
- Interrupted downloads left `tmp*.part` files forever; stale ones are removed.
- The destructive Delete button under every tile is now quiet (hover/focus on desktop, always visible on touch). Swipe pauses the floating player, reports errors from opening, and sets an embed's address once. A dead `/api/private/swipe-stream` entry in the page was removed, with a test that every endpoint the page names exists. An unused import was removed and `DOWNLOAD_CONFIG` made patchable.

Known, deliberately not changed:

- The yt-dlp route (download fallback and Swipe) does not consult robots.txt and runs extractor code for any saved private link. It honors the public-address rule on every request it makes and refuses DRM. Documented in the README.
- A download runs inside the HTTP request (one at a time) with no progress or cancel. A background job with status polling would be the next improvement.
- `MEDIA_TRASH` (`.molecule-trash`) is skipped by the scanner, but nothing moves files there: delete is permanent by design.
- Swipe and the floating player are separate video elements; opening Swipe pauses the player rather than sharing one.
