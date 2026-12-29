"""Offline source recovery and model budget boundaries; no real API calls."""
import json
import tempfile
import unittest
from unittest.mock import Mock

from collector.jobs import Runner
from collector.network import FetchError, Fetcher, Page, RateLimited
from collector.schema import Plan
from collector.store import Store


RAW = {"source_text": "Keep dry", "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。"}
URL = "https://example.com/article"
TEXT = "Keep dry\n保持湿润\n译文颠倒了含义。"
RSS = f'<rss><channel><item><link>{URL}</link></item></channel></rss>'.encode()


class RobotsTests(unittest.TestCase):
    def test_denied_page_is_never_requested(self):
        f = Fetcher(0)
        f._request = Mock(return_value=(200, {}, b"User-agent: *\nDisallow: /\n"))
        for url in ("https://example.com/one", "https://example.com/two"):
            with self.assertRaisesRegex(FetchError, "robots.txt 不允许"):
                f.get(url)
        self.assertEqual(f._request.call_count, 1)

    def test_regional_redirect_cycle_is_bounded_and_cached(self):
        f = Fetcher(0)
        f._request = Mock(side_effect=[
            (302, {"location": "https://cn.bing.com/robots.txt"}, b""),
            (301, {"location": "https://www.bing.com/robots.txt?mkt=zh-CN"}, b""),
            (302, {"location": "https://cn.bing.com/robots.txt?mkt=zh-CN"}, b""),
            (301, {"location": "https://www.bing.com/robots.txt?mkt=zh-CN&mkt=zh-CN"}, b""),
        ])
        for query in ("one", "two"):
            with self.assertRaisesRegex(FetchError, "重定向循环"):
                f.get("https://www.bing.com/news/search?q=" + query)
        self.assertEqual(f._request.call_count, 4)
        fresh = Fetcher(0)
        fresh._request = Mock(side_effect=[(404, {}, b""), (200, {"content-type": "text/plain"}, b"readable")])
        self.assertEqual(fresh.get("https://www.bing.com/news/search").text, "readable")

    def test_legitimate_robots_redirect_is_respected(self):
        f = Fetcher(0)
        f._request = Mock(side_effect=[
            (301, {"location": "https://policies.example.com/robots.txt"}, b""),
            (200, {}, b"User-agent: *\nDisallow: /private\n"),
            (200, {"content-type": "text/plain"}, b"article"),
        ])
        self.assertEqual(f.get("https://example.com/article").text, "article")
        with self.assertRaises(FetchError):
            f.get("https://example.com/private")
        self.assertEqual(f._request.call_count, 3)


class CollectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        # A configured model must never cause calls in the free mode.
        with self.store.connect(True) as conn:
            conn.execute("UPDATE settings SET body=? WHERE key='model'", [json.dumps({"model": "offline-test-model"})])

    def run_plan(self, plan, get, extract=None):
        saved = self.store.save_plan(plan)
        original = dict(saved)
        self.store.enqueue(saved["id"])
        run = self.store.claim_run()
        fetcher = Mock(get=Mock(side_effect=get))
        model = extract or Mock(side_effect=AssertionError("unexpected model call"))
        Runner(self.store, fetcher_factory=lambda *_: fetcher, model_extract=model).execute(run)
        self.assertEqual(self.store.get("plan", saved["id"]), original)
        return self.store.get("run", run["id"]), fetcher, model

    def test_free_mode_collects_structured_case_without_model(self):
        page = Page(URL, json.dumps({"translation_errors": [RAW]}).encode(), "application/json")
        run, _, model = self.run_plan(Plan(search="none", page_urls=[URL]), lambda _: page)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(run["counts"]["llm_calls"], 0)
        model.assert_not_called()
        self.assertEqual(self.store.all("case")[0]["status"], "pending")

    def test_free_mode_retains_unstructured_lead(self):
        run, _, model = self.run_plan(Plan(search="none", page_urls=[URL]), lambda _: Page(URL, TEXT.encode(), "text/plain"))
        self.assertEqual(run["counts"]["leads"], 1)
        self.assertEqual(run["counts"]["new_cases"], 0)
        model.assert_not_called()
        self.assertIn("免模型采集", self.store.all("article")[0]["note"])

    def test_api_mode_enforces_budget_and_grounding(self):
        model = Mock(return_value=[RAW, {**RAW, "source_text": "invented text"}])
        run, _, _ = self.run_plan(Plan(search="none", page_urls=[URL, URL + "2"], use_llm=True, max_llm_calls=1),
                                  lambda url: Page(url, TEXT.encode(), "text/plain"), model)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(run["counts"]["llm_calls"], 1)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(run["counts"]["leads"], 1)

    def test_model_failure_is_not_retried(self):
        model = Mock(side_effect=ValueError("model timeout"))
        run, _, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                  lambda _: Page(URL, TEXT.encode(), "text/plain"), model)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(run["status"], "completed_with_errors")
        self.assertEqual(run["counts"]["leads"], 1)

    def test_blocked_search_falls_back_without_changing_plan(self):
        def get(url):
            if "news.google.com" in url:
                raise FetchError("robots blocked")
            if "bing.com" in url:
                return Page(url, RSS, "application/rss+xml")
            return Page(url, TEXT.encode(), "text/plain")
        run, fetcher, model = self.run_plan(Plan(), get)
        self.assertEqual(run["counts"]["discovered"], 1)
        self.assertEqual(run["counts"]["fetched"], 1)
        self.assertTrue(any("备用入口" in e["message"] for e in run["events"]))
        self.assertFalse(any("gdelt" in call.args[0] for call in fetcher.get.call_args_list))
        self.assertEqual(run["plan_snapshot"]["search"], "google_news_rss")
        model.assert_not_called()

    def test_valid_empty_feed_does_not_trigger_fallback(self):
        run, fetcher, _ = self.run_plan(Plan(keywords=["empty"]), lambda url: Page(url, b"<rss><channel/></rss>", "application/rss+xml"))
        self.assertEqual(fetcher.get.call_count, 1)
        self.assertEqual(run["status"], "completed")

    def test_empty_success_plus_failed_feed_remains_partial(self):
        def get(url):
            if url == URL:
                raise FetchError("feed unavailable")
            return Page(url, b"<rss><channel/></rss>", "application/rss+xml")
        run, fetcher, _ = self.run_plan(Plan(keywords=["test"], feed_urls=[URL]), get)
        self.assertEqual(run["status"], "completed_with_errors")
        self.assertEqual(fetcher.get.call_count, 2)

    def test_gdelt_fallback_uses_json_and_page_budget(self):
        def get(url):
            if "bing.com" in url or "news.google.com" in url:
                raise FetchError("blocked")
            if "api.gdeltproject.org" in url:
                return Page(url, json.dumps({"articles": [{"url": URL}, {"url": URL + "2"}]}).encode(), "application/json")
            return Page(url, TEXT.encode(), "text/plain")
        run, _, model = self.run_plan(Plan(keywords=["test"], max_pages=1), get)
        self.assertEqual(run["counts"]["discovered"], 2)
        self.assertEqual(run["counts"]["fetched"], 1)
        self.assertEqual(run["counts"]["leads"], 1)
        model.assert_not_called()

    def test_rate_limited_provider_does_not_send_remaining_queries(self):
        def get(url):
            if "api.gdeltproject.org" in url:
                raise RateLimited(60)
            if "bing.com" in url:
                return Page(url, RSS, "application/rss+xml")
            return Page(url, TEXT.encode(), "text/plain")
        run, fetcher, _ = self.run_plan(Plan(search="gdelt", keywords=["first", "second"]), get)
        self.assertEqual(sum("api.gdeltproject.org" in call.args[0] for call in fetcher.get.call_args_list), 1)
        self.assertEqual(run["counts"]["fetched"], 1)
        self.assertTrue(any("跳过该入口剩余关键词" in event["message"] for event in run["events"]))

    def test_all_sources_fail_with_actionable_status(self):
        run, fetcher, model = self.run_plan(Plan(keywords=["test"]), Mock(side_effect=FetchError("blocked")))
        self.assertEqual(fetcher.get.call_count, 3)
        self.assertEqual(run["status"], "failed")
        self.assertIn("填写允许抓取", run["events"][-1]["message"])
        model.assert_not_called()

    def test_explicit_sources_never_trigger_search(self):
        run, fetcher, _ = self.run_plan(Plan(search="none", feed_urls=[URL]), Mock(side_effect=FetchError("blocked")))
        self.assertEqual(fetcher.get.call_count, 1)
        self.assertEqual(run["status"], "failed")


if __name__ == "__main__":
    unittest.main()
