# What changed in this version (v2.0 work in progress)

Your original upload is untouched in git history (first commit).

## Removed
- Adult-site scraping code (xvideos / pornhub / xhamster extraction in `finder/site_scraper.py`) and the matching
  embed helpers in `index.html`. They contradicted the app's own `safety.py` blocklist and the "Clean" name.
- Duplicate, drifted copies of `safety.py`, `site_scraper.py`, `video_agent.py`, `reddit_source.py` in `scraper/`
  (the companion now imports the shared `finder/` package) and the old `scraper/test_safety.py` (replaced by `tests/`).

## Restructured
- `server.py` is now a thin launcher over the `molecule/` package (config, db, netsafe, robots, crawl, sources,
  media, oembed, web, cli). `py server.py` works exactly as before. No work happens at import time any more.
- `video_pages.py` -> `molecule/listing.py`; `vendor/protego` -> `molecule/_vendor/protego`.

## Fixed / hardened
- Scan budget bug: when a scan ran out of page budget mid-listing, the remaining cards were silently skipped and the
  cursor moved on. Scans now resume exactly where they stopped.
- DNS rebinding: outbound connections are verified against the address actually reached, not only the name.
- Host header check (421) while bound to loopback; cross-site POSTs rejected; sources and crawled titles are checked
  against the clean-results blocklist; URLs with bad ports are rejected.
- Reddit listings honour robots.txt, or use Reddit's official API when REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET are set.
- One robots.txt parser everywhere (Protego; Crawl-delay honoured). The headless browser no longer pretends to be Chrome.
- Truncated responses, redirect loops, hostile sitemaps (DOCTYPE, gzip bombs), 429/503 Retry-After and flaky networks
  are handled with short, readable status messages and bounded retries.
- HTTP/1.1 keep-alive (faster video seeking over HTTPS), SQLite WAL mode, request timeout option.

## Tests
`pip install pytest cryptography beautifulsoup4 requests flask` then `python -m pytest`.
A simulated HTTPS internet (`tests/sim.py`) serves captchas, age gates, robots rules, slow and cut connections.

## Not finished yet
Live-server tests (auth, ranges, tickets), browser smoke test, README rewrite and CI are still to do.
