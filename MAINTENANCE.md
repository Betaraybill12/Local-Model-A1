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

### Other fixes

- Durations of an hour or more were shown as `61:40`; they are now `1:01:40` (`finder.formatting`).
- Search de-duplication kept only the first query parameter, so `?id=1` and `?id=2` collapsed into one result while a YouTube link with `&list=` and one without did not. It now ignores tracking parameters and normalizes YouTube, `youtu.be` and `m.` links.
- A catalog batch containing the same video twice kept the later copy and lost any preview or thumbnail only the earlier copy had; fields are now merged.
- Claude re-ranking no longer discards the whole ranking because one entry in its reply is malformed.
- The IPv6 scope-id form of an address (`fe80::1%eth0`) crashed the public-address check in `finder`; it is now judged correctly.
- `server.py` no longer parses arguments, prompts, creates folders or opens the database when imported, which is what makes it testable. `--database` sets where the library is stored.

### Acceptance checks

`py -m pytest` runs everything offline (server end to end, parsers, robots.txt, block-page reporting, provider listing-to-player mapping, the companion's endpoints). `py test_provider_compatibility.py` and `py test_safety.py` in `scraper/` still work on their own.
