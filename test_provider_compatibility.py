"""Offline acceptance checks for the private catalog's public listing integrations."""
import unittest

from finder import decorate, site_scraper


class ListingCompatibility(unittest.TestCase):
    def test_listing_to_player(self):
        examples = [
            ("https://www.xvideos.com", "/video.demo123/sample", "/embedframe/demo123"),
            ("https://www.pornhub.com", "/view_video.php?viewkey=demo123", "/embed/demo123"),
            ("https://xhamster.com", "/videos/sample-xh12345", "/embed/xh12345"),
        ]
        for origin, watch, embed in examples:
            with self.subTest(origin=origin):
                fixture = (f'<a href="{watch}"><img src="/cover.jpg"></a>'
                           f'<a href="{watch}" title="Sample film">Sample film</a>'
                           '<a href="/categories">Categories</a>')
                page = site_scraper.scrape_site(origin, fetch=lambda url, html=fixture: (html, url))
                cards = [decorate(row) for row in page["results"]]
                self.assertEqual(len(cards), 1)
                card = cards[0]
                self.assertEqual(card["title"], "Sample film")
                self.assertEqual(card["url"], origin + watch)
                self.assertEqual(card["embed"], origin + embed)
                self.assertEqual(card["thumb"], origin + "/cover.jpg")


if __name__ == "__main__":
    unittest.main()
