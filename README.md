# Molecule Discovery
The feature scope and offline acceptance checks are documented in [MAINTENANCE.md](MAINTENANCE.md).

Run this edition in its own folder. Install dependencies with `py -m pip install -r requirements.txt`, then run `py server.py`. Open http://127.0.0.1:8091. In private Settings, add a public subreddit listing such as https://www.reddit.com/r/videos/top/?t=week. Reddit may rate-limit or decline automated requests.

The server itself needs only Python's standard library; `requirements.txt` installs what the Video Finder uses. Developers: see [Development](#development).

# Molecule

Molecule runs on your PC and brings together browser-playable media files, saved links to streaming services, and optional online title lookup. The same library is available from another device that can reach the server.

### Scraper companion

For one-off downloads, web searches, Reddit listings, and JavaScript-rendered pages, run `py -m pip install -r requirements.txt -r scraper/requirements.txt` from the Molecule folder, then open a terminal in the scraper folder and run `py -m playwright install chromium` and `py app.py`. The companion shares its safety rules and search code with the main server (the `finder` package), so keep the scraper folder inside the Molecule folder. Open http://127.0.0.1:5000 on that PC. The companion uses its own interface. In Discovery, use private Settings for persistent sources and the catalog. Both accept a Reddit listing such as `r/videos/top/?t=week`. Run `py test_safety.py` in the scraper folder for its offline checks. Some downloads need ffmpeg for audio and Node.js for YouTube.

For iPhone access to Discovery on port 8091, run **Start Phone Access.cmd** beside server.py and follow the certificate instructions.

## Start on Windows

Install Python 3.10 or newer. Unzip Molecule, open PowerShell in the extracted folder, and run:

```powershell
py server.py
```

Choose a library password and optionally enter a 4–12 digit PIN to enable the private section. Open http://127.0.0.1:8091 and sign in as `owner` using the library password. Keep the terminal open while using Molecule. macOS and Linux can use `python3 server.py`.

Put files in `media` and private files in `personal-media`. Video (`.mp4 .m4v .webm .mov .mkv .avi`) and audio (`.mp3 .m4a .aac .ogg .oga .opus .wav .flac`) files are listed; audio plays in the same player. The server creates the folders at startup. Refresh the page to pick up new files. To use existing folders, pass both paths, keeping them separate:

```powershell
py server.py --media "D:\Movies and TV" --private-media "D:\Private"
```

The browser handles playback. H.264/AAC in MP4 is a good starting point across devices. Files with formats the browser cannot decode can still appear in your library. Molecule has no transcoder. A page saved on Windows with CRLF line endings works too: the server normalizes them before computing the page's security hash.

Saved links and sources live in `library.sqlite3` beside `server.py`; pass `--database PATH` to keep it elsewhere. To skip the startup prompts, set `MOLECULE_PASSWORD` and `MOLECULE_PIN` in the environment (the older `WATCHROOM_PASSWORD` and `WATCHROOM_PIN` names still work). Press Ctrl+C to stop the server.

## Playing your library

Use **Play all** or **Shuffle** on the Library or Explore page to queue every title in the current view that can play inside Molecule (local files and direct video URLs). The next title starts automatically, and a title that fails to load is skipped. Titles that only exist on a provider's site, including Netflix, Disney+, Prime Video and similar services, open on that provider instead. Their video is copy-protected and cannot play in Molecule's player. Molecule does not sign in to those services or list their catalogs.

Sort by **A–Z** or **Newest first**. Public local files resume where you stopped, and the most recent appear in a **Continue watching** row on the Library page (**Clear progress** in a title's details removes one). Open a title's details to mark it a favorite, then use **Favorites only** to filter. Resume positions and favorites are stored only in that browser, and never for the private library. Press `/` to jump to search.

**Subtitles:** put `.srt` or `.vtt` files next to a video with the same name, for example `Movie.mp4`, `Movie.srt` and `Movie.en.srt`. Molecule converts them to WebVTT and lists them under the player's captions button (files up to 2 MiB, up to 10 per video; symlinks are ignored). The private library's subtitles use the same six-hour playback link as its videos.

**The player window:** a tile opens a floating glass window, larger than a browser's own picture-in-picture, docked at the bottom right. It never blocks the page, so you can keep browsing, searching and starting other titles while it plays (a new title replaces the one playing). Drag its title bar to move it, drag the corner grip to resize it (it keeps 16:9), choose **Expand** (or double-click the title bar) for a near-full-screen view and **Restore** to shrink it, and **Close** or Esc to end it. Esc first restores an expanded window, then closes it. **Pop out** hands the video to the browser's own always-on-top picture-in-picture window. Molecule remembers where you put the window and how big it is, in that browser only. On a phone the window docks above the tab bar. **Player controls:** Space or K play and pause, Left and Right (or J and L) skip 10 seconds, F fullscreen, M mute, N next title in a Play all queue. These keys act while the player window has focus (it takes focus when it opens); click elsewhere on the page and they go back to scrolling and typing as usual. A speed menu (0.5× to 2×, remembered between titles) sits in the window.

## YouTube, Vimeo, Dailymotion, Internet Archive, Twitch and Reddit

Paste a YouTube, Vimeo, Dailymotion or Internet Archive link into **Add a streaming link** and Molecule fills in the title, provider and thumbnail, then plays the video in its own player using the service's official embed. Vimeo unlisted links (`vimeo.com/ID/HASH`) work. Twitch channel, video (`twitch.tv/videos/ID`) and clip links play through Twitch's official player; Twitch has no title lookup, so enter the title yourself. A Reddit post link (`reddit.com/r/NAME/comments/ID/...`) plays through Reddit's official post embed, and you enter the title yourself there too.

Twitch only plays in a page whose hostname it is told about, so open Molecule at `http://localhost:8091` or at a hostname, rather than a bare IP address, if a Twitch embed stays blank. Live channels start muted.

Only the pages and embeds you save are used. In the public library Molecule does not list channels, subreddits or accounts, and it does not extract the underlying video files. (The private library's optional Download and Swipe features do resolve direct files; see [Download, Swipe and local copies](#download-swipe-and-local-copies-private-library).) Embedded players are sandboxed and cannot reach the Molecule page. Privacy: title lookups go from the server to YouTube or Vimeo, and your browser contacts the service for thumbnails and playback. The embed receives Molecule's address (scheme and host only) as the referrer, which these players need to start. Videos the owner has disabled for embedding will not play; use **Open provider** for those.

## iPhone and TV

On your home network, follow the HTTPS setup below and open the server’s address in Safari or the TV browser. Use the same login. If Windows asks about the firewall, allow access on private networks only. In Safari you can add the page to your Home Screen from the Share menu. TV playback and controls depend on the TV browser.

Keep the port off the public internet.

## Streaming and title lookup

Use **Add a streaming link** to save a title page from a subscription service or free source. Mark it free to include it in the **Free only** filter. The search box filters saved links and local files as you type. Provider links open the provider's website.

For online title searches, set your TMDB API Read Access Token before startup:

```powershell
$env:TMDB_TOKEN = "your API Read Access Token"
py server.py
```

**Search TMDB** looks up movies and shows by title and opens their TMDB Watch page to check availability. Watch availability depends on region and coverage.

Open a saved link's details to **edit** its title, provider, address or free flag, or to remove it. Saving an address that is already saved updates that link instead of adding a second copy. Saved links persist in `library.sqlite3`. This is a single-owner server. The PIN gates private lists and playback-link issuance. Private playback links expire after six hours. Don’t share them with other users.

## Browsing Molecule

The glass rail on the left (a tab bar along the bottom on a phone) switches between **Home**, **Library**, **Explore**, **Search** and **Settings**; the round buttons at the top right are a search shortcut and the private-library lock. Home greets you with four tiles (Videos, Audio, Streaming, Explore) that take you to that part of the library, then Continue watching and Recently added. The Library lists your files, audio and every saved link, in the private library too, including links that can only open on a provider's site; Explore is a grid of videos that can play or be opened. Everything is shown as portrait tiles, six across on a wide screen and fewer as the window narrows (four, three, then two). Select a tile and it plays at once in a floating window (below); a title that cannot play inside Molecule opens its details instead, where you can open the provider, edit it or remove it. TMDB results can show a poster and synopsis when available. The look is deep navy with translucent "liquid glass" panels: a blurred, saturated, translucent fill with a bright edge. It is built from CSS blur and highlights, so it works in any current browser but does not bend the light behind it. The splash and animations follow your device’s reduced-motion setting, and translucency becomes solid where the device asks for reduced transparency or cannot blur.

If upgrading an earlier version, stop the server and extract all files from the update into the existing Molecule folder, including the finder package, then run `py -m pip install -r requirements.txt`. Keep your media folders and `library.sqlite3` there. On upgrade, general saved links and provider shortcuts remain available. Earlier private catalog entries and source lists are archived in the database and excluded from browsing and scanning. The new private library uses the personal-media folder and starts with no configured sources. This version also adds an `added` column and an index to `links` the first time it starts; existing rows are kept.

## Backup and restore

Settings has a **Backup** card with **Export this library**. It downloads a JSON file with that library's saved links (with their titles, provider, addresses, descriptions, durations, thumbnails and embeds), its automatic sources (private library) or service shortcuts (public library). The private library can only be exported while it is unlocked. Local media files stay in their folders and are not part of a backup. The file is plain text: keep a private backup as carefully as the library.

To restore, stop Molecule and run `py server.py --restore molecule-private-backup.json` (add `--database PATH` if your library lives elsewhere). Restoring merges: a link whose address is already saved is updated, nothing is deleted, and running it twice changes nothing. A backup is checked completely before anything is stored, and one with an invalid entry is refused whole.

## Download, Swipe and local copies (private library)

These features belong to the private library. They only act on a title you choose, never on a whole source.

**Download.** A private link tile that can be saved shows **Download** under it. Molecule fetches one MP4 file and keeps it as a local copy: a direct `.mp4` address is fetched as it is; a watch page that advertises an MP4 download link is read (honoring its `robots.txt`) and that link is used; otherwise Molecule asks **yt-dlp** to resolve a direct HTTPS MP4. Only public HTTPS addresses are used, DRM-protected videos are refused, and a file must be a real MP4 of at most 2 GiB, written to a temporary file and renamed only when complete. One download runs at a time, inside the request, so a large file keeps the button on "Downloading…" until it is done. The yt-dlp route does not itself consult `robots.txt`, so use it only for pages you are entitled to save. If yt-dlp is missing, Molecule says so (run `py -m pip install -r requirements.txt`).

The copy appears in the private library under the link's title, plays in Molecule, and the link tile then offers **Play saved copy**. If the link has a thumbnail it is saved next to the video as a `.thumb` file (JPEG, PNG or WebP up to 5 MiB) and used as the poster; you can also put your own `Name.thumb` beside any private video.

**Where copies go.** By default into the private media folder. To use another folder, create `download-folder.txt` beside `server.py` containing the folder's full path, for example `D:\Molecule Quarantine` (a path in quotes, a leading comment line or a Notepad byte-order mark are all fine). Molecule lists from that folder only files it wrote itself (`Molecule-<64 hex>.mp4` and `SheeshFans-<number>.mp4`), so anything else you drop in there is never shown. Interrupted downloads leave a `tmp*.part` file; ones older than a day are removed on the next download.

**Delete local video** permanently deletes a video file and its `.thumb` from disk after a confirmation. It cannot be undone. On a computer with a mouse the button appears when you hover a tile or tab to it; on a touch screen it is always visible. Audio files and anything outside the media folders cannot be deleted this way.

**Swipe** (in the navigation) is a full-screen, scroll-snapping feed of the videos Explore would show with its current filters, in a shuffled order that favors videos that play directly and fit your screen's shape. The visible video plays muted; use its controls to unmute. For saved links Molecule asks the provider's extractor for a direct MP4 and sends your browser to it (at most two at a time), falling back to the embedded player. Esc or **Close** ends it, and locking the private library closes it.

**Explore sources.** In Settings, **Explore Sources** lists every source in the private Explore and lets you **View videos** from one or **Remove source**, which stops that site's automatic scans and hides the titles its scans produced. Titles you saved or imported yourself are never hidden, and saving or scanning the site again brings its titles back. Names are compared without `www.` and without a port.

## Streaming services and privacy

In Settings, save or remove shortcuts to supported providers. Saved shortcuts appear above the streaming title links. Molecule stores only the provider ID for a shortcut and opens the provider’s HTTPS website in a separate tab. Sign in directly with the provider. Shortcuts do not connect accounts, verify subscriptions, or sync history. Use public title URLs when adding individual streaming links. Avoid URLs containing private share codes or sign-in tokens.

The host stores shortcuts and title links in `library.sqlite3`, which is not encrypted by Molecule. Configure full-disk encryption and restrict access to the PC and backups if you need to protect the file at rest. Molecule keeps its library password and optional PIN in process memory when entered at startup. The optional TMDB token is read from the server environment. TMDB receives only the title searches you submit there, including private searches, and its image service receives requests for artwork.

Molecule serves its page with a Content-Security-Policy, answers repeated wrong passwords with a one-minute pause (10 failures per address), and completes HTTPS handshakes per connection so one stalled device cannot block the others. When it fetches pages for the Video Finder it checks the address it actually connected to, not only the one it looked up, so a hostname that switches to a private address after the check is still refused.

### HTTPS for other devices

The default listener stays on the host PC. For access over your home network, use these options with a PEM certificate trusted by your devices and a matching private key:

```powershell
py server.py --host 0.0.0.0 --tls-cert "C:\certs\molecule.pem" --tls-key "C:\certs\molecule-key.pem"
```

Open `https://YOUR-CERTIFICATE-HOSTNAME:8091` using a hostname or IP address covered by the certificate. Settings shows whether the current browser connection uses HTTPS. Plain HTTP does not protect your password, PIN, or library data on the network.

## Import a private catalog

Use JSON exports or HTTPS feeds that the source permits you to use. The importer checks the URLs you supply when you run it, updates matching titles, and exits. Existing films stay in the catalog when they disappear from a feed. The importer does not download video, crawl linked pages, sign in to a source, or follow feed redirects.

```powershell
py server.py --import-feed "C:\Catalogs\video-titles.json"
py server.py --import-feed "https://catalog.example/authorized-feed.json"
```

Repeat the option to import several feeds together. Each feed can contain up to 1,000 titles and 1 MiB of JSON. Use a direct HTTPS media URL that the provider permits for embedded playback. Omit the optional preview if the provider only supports playback on its own site.

```json
[
  {
    "title": "Example title",
    "provider": "Example catalog",
    "url": "https://catalog.example/title/123",
    "preview": "https://media.example/previews/123.mp4",
    "free": true
  }
]
```

Enable a private PIN at server startup and open that library to browse or search imported titles. Select a title to open its provider or play its preview. Playback makes a network request directly from your browser to the preview host, which can see your IP address. A provider can block embedded playback or remove a preview.

### Catalog individual watch pages

For sites that permit automated cataloging, supply the HTTPS watch pages you want to import:

```powershell
py server.py --catalog-page "https://catalog.example/watch/123" --catalog-page "https://catalog.example/watch/456"
```

Molecule reads the page's published JSON-LD `VideoObject` metadata. It stores the title, available description and duration, and the watch link in the PIN-protected library. Pages with no supported metadata are reported as skipped, and successful imports from the same run are retained.

Add `--include-page-media` only if the source permits direct playback in Molecule. It adds compatible direct HTTPS video URLs published in that metadata when available. This makes the video available through the external player in the title preview. Playback depends on the provider and browser. Re-running without this flag leaves previously imported player URLs in place. Remove the saved title and re-import it to clear an existing player URL.

Pages with no video metadata of their own are also checked for players they embed from YouTube, Vimeo, Dailymotion and the Internet Archive (iframes). Each one is cataloged as its own title, named from the iframe's `title` or the page title, and plays through the service's official embed. Only those four services are recognized, and the embedded video's address is stored, never its file. Molecule does not download videos, read streams a player loads, or send a browser identity or referrer meant to get past a site's protections.

**What the crawler reads from a page** (only on sites you point it at):

- Every schema.org `VideoObject` in the page's JSON-LD, including lists (`ItemList`) and nested graphs, up to 50 per page. A video with its own same-site `url` gets its own link. Videos that share the page's URL cannot be told apart, so only the first is kept.
- `embedUrl` values that point at YouTube, Vimeo, Dailymotion or Internet Archive play through that service's official embed. Other embeds must come from the page's own site.
- `<video>` and `<source>` files, `og:video` and `twitter:player` tags, and supported players in `<iframe>` tags. Direct files and embeds are only used with `--include-page-media`, as before.
- On listing pages, `rel="next"` links are followed on the same site, up to three pages per listing.
- Sitemaps, including gzip-compressed ones (`sitemap.xml.gz`), are read newest-first using each entry's `lastmod`, so the most recent videos are checked first. A page whose `lastmod` is not newer than your last visit is skipped, so a large site settles instead of being fetched again every pass; it is still looked at again after 30 days, which refreshes artwork. Automatic sources also use the sitemaps a site declares in its `robots.txt`.

Pages that publish Open Graph video tags (`og:type` of `video.*`, or `og:video`) are cataloged when they have no JSON-LD metadata. Redirects are followed only within the same site, where `example.com` and `www.example.com` count as the same site. A redirect to any other site is refused and reported as such in the source status.

All automated page requests honor the site's `robots.txt` and are limited to public internet addresses. A `robots.txt` that cannot be read (an HTTP error or a timeout) is never treated as permission: that site is skipped, and Molecule waits a few minutes before asking it again instead of retrying on every page. Molecule leaves at least half a second between requests to a site and honors a longer `Crawl-delay` from its `robots.txt` (up to ten seconds). Molecule always announces itself (`Molecule/1.0`, or `VideoFinder/1.0` in the finder and companion), including in the headless browser, and reports captcha, age-check and sign-in pages instead of getting past them. Hosts that resolve to private, loopback or link-local addresses are refused unless you start the server with `--allow-private-hosts`.

The command handles up to 25 pages per run. It requests only the URLs you provide, uses no provider credentials, and does not follow redirects, run page scripts, or download videos. Requirements for site-specific APIs or official embeds vary by provider.

### Discover watch pages automatically

Give Molecule an XML sitemap from a source that permits automated cataloging and specify the path used by its watch pages.

```powershell
py server.py --discover-sitemap "https://catalog.example/sitemap.xml" --watch-path "/watch/" --discovery-limit 25 --include-page-media
```

Replace the example URL and path with your source's values. Only include `--include-page-media` where the source permits direct playback. You can repeat `--discover-sitemap` for sources that share the same path prefix. The importer follows same-host sitemap indexes up to eight XML documents per source, then checks up to the requested number of eligible watch pages. Unchecked pages take priority on later runs. Re-running the command picks up new titles without duplicating matching entries. This command runs to completion and exits. Refresh your library after a run.

Open any title with **Play in Molecule** to use the same video player for local files and compatible direct video URLs. External titles also offer **Open provider** in the player. Discovery does not make a regular watch-page URL playable on its own.

### Explore source portals

Explore blends local videos and imported watch pages from the current library into a single grid of video tiles. Use the source and section filters to narrow that grid. Private videos appear after unlocking the private library.

To import a source's homepage and its same-site navigation sections, replace this example hostname and watch-page path with the source’s values:

```powershell
py server.py --portal-home "https://catalog.example/" --watch-path "/watch/" --include-page-media
```

The importer reads homepage links and up to twelve navigation links in HTML nav elements. It catalogs matching watch pages with VideoObject metadata. Run it again for other sources to blend their titles into Explore. Sites that generate their navigation in JavaScript may need a dedicated adapter. Where the provider permits embedding, the media option also recognizes a published same-origin HTTPS embedUrl. Choose **Play provider embed** on the video bubble’s detail panel to open that player within Molecule. Browser sandbox rules and provider restrictions may limit playback.

### What you can paste into Add a site

One box covers several kinds of source. Molecule recognises the address and picks the method:

| You paste | What Molecule does |
| --- | --- |
| A website | Scans its pages and sitemaps as described above. If it finds no watch pages but the page advertises an RSS/Atom feed (`<link rel="alternate" ...>`), it uses that feed. |
| An RSS, Atom or Media-RSS feed (an address ending `.rss`, `.atom`, `.xml`, `/feed` or `/rss`), including podcasts | Reads up to 200 items. Video and audio enclosures play in Molecule; items with a YouTube/Vimeo/Dailymotion/Internet Archive link play through the official embed; anything else opens on its own page. |
| A YouTube channel (`youtube.com/channel/UC...`) or playlist (`youtube.com/playlist?list=...`) | Reads YouTube's own public feed for it (latest videos) and plays them through the official embed. A `youtube.com/@handle` page is handled through the feed that page advertises. |
| An Internet Archive collection (`archive.org/details/NAME`) or search (`archive.org/search?query=...`) | Uses the Archive's official search API for videos and audio (up to 200, newest first) and plays them in the Archive's own player. An address that is a single item is saved as that item. |
| `r/NAME` or a Reddit listing | As before. |

All of these go through the same guards as every other scan: public hosts only, `robots.txt`, the half-second (or `Crawl-delay`) spacing, hourly rescans and backoff when a source keeps failing. Molecule does not sign in to these services. The feed, YouTube and Internet Archive sources use only official feeds and APIs; the separate, user-started Download and Swipe features are described below.

### Add videos automatically from a site

Start Molecule with a private-library PIN. Unlock that library, open Settings, and expand **Automatic video sources**. Enter a permitted source homepage and select **Start automatic discovery**. If you know the site's watch-page prefix, entering it helps prioritize videos.

Molecule remembers the source on the host PC, scans its homepage and supported navigation sections, and checks up to 25 linked pages per pass (change it with `--scan-limit`, 1 to 200). Pages not yet checked go first on the next pass, so large sites fill in over several hourly passes. It reads published VideoObject metadata and saves supported player or direct-media URLs. The worker processes each saved site when due, starting shortly after you add it and repeating an hour after each pass while the server runs. The private Explore grid refreshes about every 30 seconds while visible. Source status shows how many videos were found or refreshed. Removing a source stops future checks; a running pass can finish. A source whose scans keep failing is retried after 1, 2, 4, 8 and 16 hours, then daily, and the status line says when; one successful scan resets this. Already cataloged titles can be removed individually. Playback streams from the provider.

Imported video tiles display published thumbnail artwork. Rechecking a source updates its artwork. Feed imports accept an optional HTTPS `thumbnailUrl`. The image host can see a request when the tile appears. A colored tile with the title's initials appears when artwork is missing or unavailable. Network listeners require TLS. Ten failed private PIN attempts pause unlocking for one minute.

### Tile previews

On a desktop with a mouse, hover briefly over a video tile to preview compatible local files or direct preview URLs; the preview plays muted inside the tile for up to five seconds. External media hosts receive a request when hover playback starts. Moving the pointer away stops it. Click or tap a playable tile to open the player immediately; use Title details in the player for more options. Reduced-motion mode disables the tile animations and automatic hover playback.

In the unlocked private library, open Settings → Automatic video sources to refresh one source or queue all sources. Active scans continue. Select Play in Molecule on a title with a local file, supported direct URL, or published provider embed.

Library and Explore automatically group matching video titles or watch URLs on each refresh. The current filters apply first. Title matching ignores case and repeated whitespace. URL matching ignores fragments and common tracking parameters. A group favors a local file, then a direct video or preview, then an embed. Same-named videos can share a tile even if their content differs. Source records and media files remain available.

## Private Video Finder

Install the agent dependencies with `py -m pip install -r requirements.txt`, then start Molecule with `py server.py` and choose a private-library PIN. Unlock the private library and open Settings → Video Finder. Choose Add a site and enter its address. Molecule saves the source on this PC, queues its first scan, and checks it hourly while running. You can also choose Web search and enter a topic. Results are saved in private Explore. Repeating a scan refreshes matching entries. Direct media and supported provider embeds open in Molecule; other results link to the original page.

Web searches send the topic to external search providers. Website scans make signed-out requests to the source. Saved-source scans follow pagination and target up to 200 unique videos. The --scan-limit setting controls the page-check budget (default 25). For recurring scans, use Automatic video sources in the same settings screen.

Private listings keep their scan position in library.sqlite3. For sources with a next page, Molecule queues the next batch after one minute while the private catalog contains fewer than 3,000 verified titles. After that it continues hourly. A completed listing starts again from its homepage on the next pass. Explore shows 60 tiles per page; search, sort and playback queues use the full catalog. The cache stores catalog metadata and remote media addresses. Playback and remote thumbnails still require the source.

## Development

```powershell
py -m pip install -r requirements-dev.txt
py -m pytest          # offline: 160+ checks, no internet or real sites needed
ruff check .
```

| Path | What it is |
| --- | --- |
| `server.py` | The Molecule server. Importing it has no side effects; `main()` parses arguments, opens the database and serves. |
| `index.html` | The whole front end (served with a hash-based Content-Security-Policy, so inline scripts must be edited together with the page). |
| `finder/` | The Video Finder, shared by the server and the scraper companion: `safety.py` (limits, blocklists, robots.txt, block-page detection), `site_scraper.py`, `video_agent.py`, `reddit_source.py`. |
| `scraper/` | The standalone companion (Flask). Its `site_scraper.py` is deliberately separate: it never lists adult providers and can download files. |
| `tests/` | End-to-end server tests (a real server on a loopback port with a throwaway database), crawler and finder tests. |
| `vendor/protego/` | Third-party robots.txt parser, kept as published. |

The tests start a real server, so they take about ten seconds. See [MAINTENANCE.md](MAINTENANCE.md) before changing crawling, age-check, permission or rate-limit behavior.
