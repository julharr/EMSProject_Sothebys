import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ.setdefault("NEWSAPI_KEY", "test-key")

from app import db, enrich  # noqa: E402


def fake_get(url, **p):
    if url == enrich.WIKI_API:          # search ranks other pages first and leaves her out
        return {"query": {"search": [{"title": "Heroes (American TV series)"}, {"title": "Nashville (2012 TV series)"}]}}
    if url.startswith(enrich.WIKI_SUMMARY):
        if url.endswith("Hayden_Panettiere"):
            return {"title": "Hayden_Panettiere", "titles": {"normalized": "Hayden Panettiere"}, "type": "standard",
                    "wikibase_item": "Q190386", "extract": "Hayden Lesley Panettiere is an American actress.",
                    "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Hayden_Panettiere"}}}
        raise AssertionError(url)
    if url == enrich.WIKIDATA_API:
        if p.get("props") == "claims|descriptions":
            return {"entities": {"Q190386": {"claims": {"P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q5"}}}}]}}}}
        return {"entities": {}}
    raise AssertionError(url)


class WikiLookupTests(unittest.TestCase):
    def setUp(self):
        db.init()

    def test_exact_title_found_even_when_search_misses_it(self):
        db.put_person("hayden panettiere", {"name": "Hayden Panettiere", "found": False})   # an old cached miss
        with mock.patch.object(enrich, "_get", side_effect=fake_get):
            p = enrich.profile("Hayden Panettiere")
        self.assertTrue(p["found"])
        self.assertEqual(p["name"], "Hayden Panettiere")

    def test_recent_miss_is_kept_unless_retry_requested(self):
        db.put_person("nobody here", {"name": "Nobody Here", "found": False, "checked_at": db.now_iso()})
        with mock.patch.object(enrich, "_get", side_effect=AssertionError("no lookup")):
            self.assertFalse(enrich.profile("Nobody Here")["found"])
        with mock.patch.object(enrich, "_get", return_value={"query": {"search": []}}) as g, \
             mock.patch.object(enrich, "_summary", return_value=None):
            enrich.profile("Nobody Here", retry_miss=True)
            self.assertTrue(g.called)


if __name__ == "__main__":
    unittest.main()


class DisplayNameTests(unittest.TestCase):
    def setUp(self):
        db.init()

    def test_wikipedia_capitalization_wins(self):
        from app import live
        db.put_person("lebron james", {"name": "LeBron James", "found": True})
        self.assertEqual(live.display_name("lebron james"), "LeBron James")
        db.put_person("michael jordan", {"name": "Michael Jordan (basketball)", "found": True})
        self.assertEqual(live.display_name("michael jordan"), "Michael Jordan")

    def test_fallback_title_case(self):
        from app import live
        self.assertEqual(live.display_name("mary-kate o'neil mcdonald"), "Mary-Kate O'Neil McDonald")
        self.assertEqual(live.display_name("ludwig van beethoven"), "Ludwig van Beethoven")
        self.assertEqual(live.display_name("Jane DOE"), "Jane DOE")        # typed with capitals: left alone
