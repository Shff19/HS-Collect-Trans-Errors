"""Discovery metadata and per-run source isolation, without live requests."""
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from collector.jobs import Runner, SourceDeferred
from collector.network import Page
from collector.schema import Plan
from collector.store import Store


URL = "https://example.com/article"
FEED = "https://example.com/feed"
RAW = {"source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
       "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。"}
TEXT = "Keep dry\n保持湿润\n译文颠倒了含义。"


class DiscoveryQualityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(temporary.name)
        self.store.update_setting(lambda setting: {**setting, "model": "offline-test"})

    def execute(self, plan, get, model=None):
        saved = self.store.save_plan(plan)
        run = self.store.enqueue(saved["id"])
        fetcher = Mock(get=Mock(side_effect=get))
        model = model if model is not None else Mock(side_effect=AssertionError("unexpected model call"))
        runner = Runner(self.store, fetcher_factory=lambda *_: fetcher, model_extract=model)
        runner.execute(self.store.claim_run())
        return self.store.get("run", run["id"]), fetcher, model

    def test_duplicate_feed_enriches_direct_page_date_before_scope_check(self):
        feed = f"<rss><channel><item><link>{URL}</link><title>Source report</title><pubDate>Thu, 01 Oct 2026 10:00:00 GMT</pubDate></item></channel></rss>"
        body = json.dumps({"translation_errors": [RAW]}).encode()
        def get(url):
            return Page(url, feed.encode() if url == FEED else body,
                        "application/rss+xml" if url == FEED else "application/json")
        run, fetcher, _ = self.execute(Plan(search="none", page_urls=[URL], feed_urls=[FEED],
                                           start_date="2026-10-01", end_date="2026-10-01",
                                           include_unknown_date=False), get)
        self.assertEqual(run["counts"]["discovered"], 1)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(fetcher.get.call_count, 2)
        article = self.store.all("article")[0]
        self.assertEqual(article["published_date"], "2026-10-01")
        self.assertEqual(article["date_basis"], "feed")

    def test_page_publication_date_still_overrides_feed_date(self):
        feed = f"<rss><channel><item><link>{URL}</link><pubDate>Thu, 01 Oct 2026 10:00:00 GMT</pubDate></item></channel></rss>"
        html = '<meta property="article:published_time" content="2026-09-01"><p>' + TEXT + '</p>'
        def get(url):
            return Page(url, (feed if url == FEED else html).encode(),
                        "application/rss+xml" if url == FEED else "text/html")
        run, _, _ = self.execute(Plan(search="none", page_urls=[URL], feed_urls=[FEED],
                                      start_date="2026-10-01", include_unknown_date=False), get)
        self.assertEqual(run["counts"]["new_cases"], 0)
        self.assertEqual(self.store.all("article")[0]["published_date"], "2026-09-01")
        self.assertEqual(self.store.all("article")[0]["status"], "out_of_scope")

    def test_redirect_alias_does_not_repeat_model_or_duplicate_count(self):
        model = Mock(return_value=[RAW])
        run, fetcher, _ = self.execute(Plan(search="none", page_urls=[URL + "?ref=feed", URL],
                                           revisit=True, use_llm=True),
                                      lambda _: Page(URL, TEXT.encode(), "text/plain"), model)
        self.assertEqual(fetcher.get.call_count, 2)
        self.assertEqual(run["counts"]["fetched"], 2)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(run["counts"]["duplicates"], 0)
        self.assertEqual(run["counts"]["skipped"], 1)
        self.assertEqual(model.call_count, 1)

    def test_redirect_alias_does_not_retry_failed_paid_request(self):
        model = Mock(side_effect=ValueError("offline model failure"))
        run, _, _ = self.execute(Plan(search="none", page_urls=[URL + "?ref=feed", URL],
                                      revisit=True, use_llm=True),
                                 lambda _: Page(URL, TEXT.encode(), "text/plain"), model)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(run["counts"]["llm_calls"], 1)
        self.assertEqual(run["counts"]["errors"], 1)
        self.assertEqual(self.store.all("article")[0]["status"], "extract_error")

    def test_changed_snapshot_at_same_destination_is_not_suppressed(self):
        other = {**RAW, "source_text": "Do not enter", "translated_text": "请进入"}
        pages = iter([Page(URL, json.dumps({"translation_errors": [row]}).encode(), "application/json")
                      for row in (RAW, other)])
        run, _, _ = self.execute(Plan(search="none", page_urls=[URL + "?ref=feed", URL], revisit=True),
                                 lambda _: next(pages))
        self.assertEqual(run["counts"]["new_cases"], 2)
        self.assertEqual(len(self.store.all("article")), 2)

    def test_bad_discovered_hostname_does_not_abort_other_candidates(self):
        candidates = [{"url": url, "title": "", "published_date": "", "date_basis": "unknown"}
                      for url in ("https://bad..example.com/article", URL)]
        body = json.dumps({"translation_errors": [RAW]}).encode()
        with patch("collector.jobs.discovery_entries", return_value=candidates):
            run, fetcher, _ = self.execute(Plan(search="none", feed_urls=[FEED]),
                                           lambda url: Page(url, body, "application/json"))
        self.assertEqual(run["status"], "completed_with_errors")
        self.assertEqual(run["counts"]["errors"], 1)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(fetcher.get.call_count, 2)
        self.assertEqual(run["errors"][0]["url"], candidates[0]["url"])

    def test_cooling_search_provider_skips_remaining_queries_but_keeps_direct_source(self):
        body = json.dumps({"translation_errors": [RAW]}).encode()
        def get(url):
            if url == URL:
                return Page(url, body, "application/json")
            if "api.gdeltproject.org" in url:
                return Page(url, b'{"articles": []}', "application/json")
            raise SourceDeferred("搜索来源处于冷却期。")
        run, fetcher, _ = self.execute(Plan(search="bing_news", keywords=["wrong translation", "mistranslation", "翻译错误"],
                                           page_urls=[URL]), get)
        bing_calls = [call for call in fetcher.get.call_args_list if "bing.com" in call.args[0]]
        self.assertEqual(len(bing_calls), 1)
        self.assertEqual(run["counts"]["errors"], 1)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(run["status"], "completed_with_errors")

    def test_unexpected_failure_is_visible_in_error_summary(self):
        with patch.object(Runner, "_discover", side_effect=RuntimeError("private diagnostic")):
            run, _, _ = self.execute(Plan(search="none", page_urls=[URL]),
                                     Mock(side_effect=AssertionError("unexpected request")))
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["counts"]["errors"], 1)
        self.assertEqual(len(run["errors"]), 1)
        self.assertNotIn("private diagnostic", json.dumps(run))


if __name__ == "__main__":
    unittest.main()
