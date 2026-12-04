import json
import os
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest import mock

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ.setdefault("NEWSAPI_KEY", "test-key")

from app import claude_research as cr, config, db, enrich, live  # noqa: E402


def text_msg(text, stop="end_turn", citations=(), results=()):
    blocks = [NS(type="web_search_tool_result", content=[NS(url=u) for u in results])] if results else []
    return NS(stop_reason=stop, content=blocks + [NS(type="text", text=text, citations=list(citations))],
              usage=NS(input_tokens=1000, output_tokens=200))


class ClaudeResearchTests(unittest.TestCase):
    def setUp(self):
        db.init()
        self.on = mock.patch.multiple(config, USE_CLAUDE=True, CLAUDE_RESEARCH=True, SCRAPECREATORS_API_KEY="k",
                                      SOCIAL_PAGES=2, RESEARCH_WEB_SEARCHES=2, CLAUDE_MODEL="claude-haiku-5-5",
                                      RESEARCH_MODEL="claude-haiku-5-5")
        self.on.start()
        self.addCleanup(self.on.stop)

    def test_wikidata_social_accounts(self):
        claims = {"P2003": [{"mainsnak": {"datavalue": {"value": "kingjames"}}}],
                  "P2002": [{"mainsnak": {"datavalue": {"value": "KingJames"}}}]}
        self.assertEqual(enrich._socials(claims), {"instagram": "kingjames", "x": "KingJames"})

    def test_social_posts_keeps_only_collecting_posts_and_needs_a_wikidata_account(self):
        db.put_person("lena stroud", {"name": "Lena Stroud", "found": True, "socials": {"instagram": "lenastroud"}})
        page = {"items": [{"code": "A1", "taken_at": 1790000000, "caption": {"text": "Added another beauty to my collection: a 1962 Ferrari"}},
                          {"code": "B2", "taken_at": 1790000100, "caption": {"text": "Great practice today"}}],
                "more_available": False}
        with mock.patch.object(cr, "_sc_get", return_value=page) as g:
            out = cr.social_posts("Lena Stroud")
        self.assertEqual(g.call_args.args[0], "/v2/instagram/user/posts")
        self.assertEqual(out["scanned"], 2)
        self.assertEqual([p["url"] for p in out["posts"]], ["https://www.instagram.com/p/A1/"])
        db.put_person("ivo kade", {"name": "Ivo Kade", "found": True, "socials": {}})
        with mock.patch.object(cr, "_sc_get", side_effect=AssertionError("no account, no call")):
            self.assertEqual(cr.social_posts("Ivo Kade")["posts"], [])

    def test_research_grades_categories_and_feeds_the_profile(self):
        db.put_person("nora vale", {"name": "Nora Vale", "found": True, "bio": "Nora Vale is an investor.", "socials": {}})
        verdict = {"bio": "Nora Vale is a New York investor who collects watches and wine.",
                   "categories": [{"key": "watches", "level": "active", "proof": "first_hand", "evidence": "Posted her Patek purchase, 2026.", "sources": ["Instagram"]},
                                  {"key": "handbags", "level": "reported", "proof": "weak", "evidence": "One listicle.", "sources": ["https://example.com/list"]},
                                  {"key": "wine", "level": "reported", "proof": "multiple_reputable", "evidence": "Profiled as a Burgundy collector, 2021.", "sources": ["https://example.com/wine"]}],
                   "markers": [{"kind": "aff", "label": "Consigned through Christie's (2025)", "source": "https://example.com/c"},
                               {"kind": "aff", "label": "Forbes self-made list rank 10", "source": "Forbes"}]}
        client = mock.Mock()
        client.beta.messages.create.side_effect = [
            text_msg("searching", stop="pause_turn"),
            text_msg("She is a reported Burgundy collector.", citations=[NS(url="https://example.com/wine")],
                     results=["https://example.com/wine"]),
            text_msg(json.dumps(verdict))]
        with mock.patch.object(cr, "_client", return_value=client):
            out = cr.research("Nora Vale", ["Nora Vale sells $40M stake"])
        calls = client.beta.messages.create.call_args_list
        self.assertEqual(calls[0].kwargs["tools"][0]["type"], "web_search_20250305")   # Haiku: basic web search
        self.assertEqual(calls[1].kwargs["messages"][1]["role"], "assistant")          # paused turn sent back
        self.assertNotIn("fallbacks", calls[2].kwargs)
        self.assertEqual(out["web_sources"], ["https://example.com/wine"])

        prof = live.build_tags("Nora Vale", db.get_person("nora vale"), {"credits": []}, {"credits": []}, [], sec=[], forbes={})
        self.assertEqual(prof["claude_bio"], verdict["bio"])
        cats = {t[0]: t for t in prof["tags"] if t[0] not in ("wealth", "aff")}
        self.assertEqual(cats["watches"][1], ["claude", "social"])
        self.assertTrue(cats["wine"][2].startswith("Proven (several reputable outlets):"))
        self.assertTrue(cats["handbags"][2].startswith("Reported (single source):"))   # lower bar: shown, labelled
        self.assertEqual(len(out["categories"]), 3)
        labels = [t[1] for t in prof["tags"] if t[0] in ("wealth", "aff")]
        self.assertIn("Active collector: Watches", labels)
        self.assertNotIn("Active collector: Wine & Spirits", labels)
        self.assertIn("Consigned through Christie's (2025)", labels)
        self.assertNotIn("Forbes self-made list rank 10", labels)        # restated facts are not links
        self.assertTrue(prof["find"]["claude"][0].startswith("3 collecting links (1 active, 0 brand deals)"))

        with mock.patch.object(cr, "_client", side_effect=AssertionError("cached")):
            self.assertEqual(cr.research("Nora Vale"), out)

    def test_failure_is_cached_for_a_day_not_retried_every_minute(self):
        db.put_person("rex ford", {"name": "Rex Ford", "found": False})
        client = mock.Mock()
        client.beta.messages.create.side_effect = RuntimeError("boom")
        with mock.patch.object(cr, "_client", return_value=client):
            out = cr.research("Rex Ford")
        self.assertIn("boom", out["error"])
        self.assertTrue(cr._fresh(out))
        prof = live.build_tags("Rex Ford", {"found": False}, {"credits": []}, {"credits": []}, [], sec=[], forbes={})
        self.assertTrue(prof["find"]["claude"][0].startswith("Failed"))

    def test_clean_names_fixes_stored_rules_stories(self):
        pid = db.start_pull("everything")
        db.insert_articles([{"url": "u-cash", "title": "Cash App Owner Block Sees Shares Jump", "description": "Jack Dorsey...",
                             "event_type": "Liquidity Event", "event_confidence": "medium", "classifier": "rules",
                             "people": [{"name": "Cash App", "role": None}]}], pid)
        with db.connect() as c:
            aid = c.execute("SELECT id FROM articles WHERE url='u-cash'").fetchone()[0]
        fixed = {"stories": [{"id": aid, "people": [{"name": "Jack Dorsey", "role": "co-founder"}]}]}
        with mock.patch.object(cr, "_client"), mock.patch.object(cr, "_structured", return_value=(fixed, None)):
            self.assertEqual(cr.clean_names(), 1)
        art = db.get_article(aid)
        self.assertEqual(art["people"][0]["name"], "Jack Dorsey")
        self.assertEqual(art["classifier"], "rules+claude")       # the keyword refresh leaves it alone now


    def test_batch_command_researches_top_people_and_skips_done_ones(self):
        people = {"p:a": {"name": "Ann Rich", "signal": "buy", "worth": 5e9}, "p:b": {"name": "Bo Less", "signal": "buy", "worth": 1e8},
                  "p:c": {"name": "Cy Cons", "signal": "consign"}}
        stories = [{"person": "p:a", "pulled": "2026-12-01", "headline": "Ann Rich sells stake", "summary": ""},
                   {"person": "p:b", "pulled": "2026-12-02", "headline": "Bo Less IPO", "summary": ""}]
        db.put_person("cr:bo less", {"checked_at": db.now_iso(), "categories": [], "markers": [], "bio": ""})
        seen = []
        fake = lambda name, texts=(): seen.append(name) or {"categories": [{"key": "wine", "level": "active"}], "markers": [], "bio": "x"}
        with mock.patch("app.live.stories_and_people", return_value=(stories, people)), \
             mock.patch.object(cr, "research", side_effect=fake), mock.patch("app.live.fetch_sources"):
            self.assertEqual(cr.main(["--people", "5", "--workers", "2"]), 0)
        self.assertEqual(seen, ["Ann Rich"])          # Bo Less already done; consignment people never researched


    def test_report_summarizes_without_api_calls(self):
        db.put_person("cr:zed one", {"checked_at": db.now_iso(), "bio": "", "markers": [], "social": {},
                                     "categories": [{"key": "cars", "level": "active", "proof": "first_hand", "evidence": "x", "sources": ["Instagram"]}]})
        db.put_person("cr:zed two", {"checked_at": db.now_iso(), "error": "web search is disabled", "categories": [], "markers": []})
        import io, contextlib
        buf = io.StringIO()
        with mock.patch.object(cr, "_client", side_effect=AssertionError("no calls")), contextlib.redirect_stdout(buf):
            self.assertEqual(cr.main(["--report"]), 0)
        out = buf.getvalue()
        self.assertIn("web search is disabled", out)
        self.assertIn("Zed One: Collectible Cars (active)", out)


    def test_brand_deals_and_single_sources_show_with_labels_but_unsourced_and_unrelated_do_not(self):
        r = {"categories": [
                {"key": "watches", "level": "brand", "proof": "first_hand", "evidence": "Co-designed a Richard Mille", "sources": ["Instagram"]},
                {"key": "wine", "level": "reported", "proof": "weak", "evidence": "One article", "sources": ["https://a.com/1"]},
                {"key": "cars", "level": "reported", "proof": "weak", "evidence": "No source", "sources": []}],
             "markers": [{"kind": "aff", "label": "Agnes Gund, prominent art collector, gave works to a museum", "source": "x"},
                         {"kind": "aff", "label": "Agent Rich Paul curated a Sotheby's sale", "source": "y"}]}
        self.assertEqual([c["key"] for c in cr.proven(r)], ["watches", "wine"])
        self.assertEqual(cr.strength(r["categories"][0]), "Brand deal")
        self.assertEqual(cr.strength(r["categories"][1]), "Reported (single source)")
        self.assertEqual([m["label"] for m in cr.meaningful_markers(r)], ["Agent Rich Paul curated a Sotheby's sale"])

    def test_role_line_prefers_clean_sources(self):
        db.put_person("tess orr", {"name": "Tess Orr", "found": True, "description": "American hedge fund manager"})
        self.assertEqual(live.role_for("Tess Orr", ["billionaire whose fund raised a stake in a chipmaker"]), "American hedge fund manager")
        self.assertEqual(live.role_for("Nobody Known", ["billionaire whose fund raised a stake in a chipmaker", "founder"]), "Founder")


    def test_failed_web_search_is_retried_and_never_saved_as_memory(self):
        db.put_person("una vale", {"name": "Una Vale", "found": False})
        err = NS(stop_reason="end_turn", usage=NS(input_tokens=10, output_tokens=10), content=[
            NS(type="web_search_tool_result", content=NS(error_code="too_many_requests")),
            NS(type="text", text="From memory only, and unverified: she likes wine.", citations=[])])
        client = mock.Mock()
        client.beta.messages.create.return_value = err
        with mock.patch.object(cr, "_client", return_value=client), mock.patch.object(cr.time, "sleep") as nap:
            out = cr.research("Una Vale")
        self.assertEqual(client.beta.messages.create.call_count, 3)          # three tries, then give up
        self.assertEqual(nap.call_count, 3)
        self.assertIn("too_many_requests", out["error"])                      # saved as a failure, retried tomorrow
        self.assertEqual(out["categories"], [])


    def test_clear_removes_only_research(self):
        db.put_person("cr:del me", {"checked_at": db.now_iso(), "categories": []})
        db.put_person("del me", {"name": "Del Me", "found": False})
        import io, contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cr.main(["--clear"]), 0)
        self.assertIsNone(db.get_person("cr:del me"))
        self.assertIsNotNone(db.get_person("del me"))


if __name__ == "__main__":
    unittest.main()
