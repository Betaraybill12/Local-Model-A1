Video Finder v13
===============
Setup (once), from the Molecule folder (this app shares its safety rules with the main server):
  pip install -r requirements.txt -r scraper/requirements.txt
  playwright install chromium        <- lets it read JavaScript-heavy sites
Then:  cd scraper

Run:
  python app.py                      then open http://127.0.0.1:5000

Tabs:
  Search the web   - type a topic
  From a website   - paste a page, channel or playlist URL

Notes:
  - Close any old copy first (Ctrl+C) or you'll see "Port 5000 is already in use".
  - Only download videos you have the right to keep.
  - If downloads break: pip install -U yt-dlp

Downloads (fixes for "HTTP Error 410: Gone"):
  - Install Node.js (nodejs.org) - YouTube downloads need a JavaScript runtime.
  - pip install -U "yt-dlp[default]"
  - The terminal banner tells you whether a runtime was found.
  - Less common sites: the app tries the direct file, then yt-dlp, then a hidden browser
    that finds the real video address. DRM-protected or login-only videos can't be downloaded.

Reddit:
  "From a website" tab -> type r/funny/top/?t=all  (or paste the full reddit.com link)
  Sorts: hot, new, top, rising, controversial.  Time range: ?t=hour|day|week|month|year|all
  Reddit may rate-limit or block automated tools - if it says so, wait a minute.
  Sound in downloads needs ffmpeg (ffmpeg.org).

Safety (all rules live in ../finder/safety.py - read it, it is short):
  - Clean results only: strict safe-search, a blocklist of sites and words, no adult-flagged Reddit posts.
  - Limits: 200-character searches, at most 30 results, 60 requests a minute, 12 pages crawled.
  - Obeys robots.txt: pages a site asks bots not to read are skipped (and the app says why).
  - Honest about blocks: captcha, age-check, login and bot-block pages are REPORTED, never bypassed.
  - Announces itself as "VideoFinder" instead of pretending to be an ordinary browser (the headless browser too).
  - Refuses localhost / private network addresses.

Tests:  python test_safety.py     (offline, no internet needed; the full suite is `python -m pytest` in the Molecule folder)
