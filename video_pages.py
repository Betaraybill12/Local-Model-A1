"""Classify navigation destinations before cataloging them as video pages."""
import re
from urllib.parse import urlsplit

FILTER_LABEL = re.compile(r"(?:\d{3,4}p(?:\s+cc)?|[48]k(?:\s+cc)?|interactive|categories|all videos)", re.I)
LISTING_ROUTE = re.compile(r"(?:^|/)(?:categor(?:y|ies)|tags?|channels?|playlists?|search|filters?)(?:/|$)", re.I)


def is_listing(title, url):
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if LISTING_ROUTE.search(path):
        return True
    if FILTER_LABEL.fullmatch((title or "").strip()):
        return True
    return False
