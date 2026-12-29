"""Offline regression coverage; all data lives in disposable directories."""
import io
import json
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.extract import grounded_case
from collector.jobs import Runner
from collector.network import Page
from collector.schema import Plan, now
from collector.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)

    def test_schedule_failure_defers_unchanged_plan(self):
        plan = self.store.save_plan(Plan(enabled=True, use_llm=True))
        Runner(self.store).schedule()
        current = self.store.get("plan", plan["id"])
        self.assertTrue(current["schedule_error"])
        self.assertGreater(current["next_run"], now())
        self.assertEqual(self.store.all("run"), [])

    def test_schedule_failure_cannot_overwrite_concurrent_plan_edits(self):
        for changes in ({"enabled": False}, {"name": "新名称", "max_pages": 7}, {"interval_minutes": 60}):
            with self.subTest(changes=changes):
                plan = self.store.save_plan(Plan(enabled=True, use_llm=True))
                saved = []

                def fail_after_edit(identifier, automatic=False):
                    saved.append(self.store.save_plan(Plan(enabled=True, use_llm=True).model_copy(update=changes), identifier))
                    raise ValueError("model is not configured")

                with patch.object(self.store, "enqueue", side_effect=fail_after_edit):
                    # Isolate this iteration's snapshot to model the scheduler race.
                    with patch.object(self.store, "all", return_value=[plan]):
                        Runner(self.store).schedule()
                self.assertEqual(self.store.get("plan", plan["id"]), saved[0])

    def test_schedule_failure_cannot_overwrite_successful_enqueue(self):
        plan = self.store.save_plan(Plan(enabled=True))
        self.store.enqueue(plan["id"])
        saved = self.store.get("plan", plan["id"])
        self.assertFalse(self.store.defer_plan(plan))
        self.assertEqual(self.store.get("plan", plan["id"]), saved)

    def test_offline_collection_deduplicates_and_preserves_pending_status(self):
        raw = {"source_text": "Keep dry", "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。"}
        page = Page("https://example.com/article", json.dumps({"translation_errors": [raw]}).encode(), "application/json")

        class FakeFetcher:
            def __init__(self, delay, cancelled):
                pass

            def get(self, url):
                return page

        plan = self.store.save_plan(Plan(search="none", page_urls=[page.url], revisit=True))
        runner = Runner(self.store, fetcher_factory=FakeFetcher)
        for _ in range(2):
            self.store.enqueue(plan["id"])
            runner.execute(self.store.claim_run())
        cases = self.store.all("case")
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["status"], "pending")
        self.assertEqual(len(cases[0]["evidence"]), 1)
        self.assertEqual(len(self.store.all("article")), 1)
        self.assertTrue(all(r["status"] == "completed" for r in self.store.all("run")))
        self.assertEqual(sum(r["counts"]["new_cases"] for r in self.store.all("run")), 1)
        self.assertEqual(sum(r["counts"]["duplicates"] for r in self.store.all("run")), 1)


class ApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app(temp.name, testing=True)
        self.client = self.enterContext(TestClient(self.app))
        self.boot = self.client.get("/api/bootstrap").json()
        self.headers = {"X-TE-Token": self.boot["token"]}

    def test_search_providers_round_trip(self):
        for provider in ("google_news_rss", "bing_news", "bing_web", "gdelt", "none"):
            with self.subTest(provider=provider):
                body = Plan(search=provider, page_urls=["https://example.com/"]).model_dump(mode="json")
                response = self.client.post("/api/plans", json=body, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                identifier = response.json()["id"]
                response = self.client.put(f"/api/plans/{identifier}", json=body, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["search"], provider)

    def test_local_guards_and_static_allowlist(self):
        self.assertEqual(self.client.get("/api/health", headers={"Host": "example.com"}).status_code, 403)
        self.assertEqual(self.client.get("/api/bootstrap", headers={"Origin": "https://example.com"}).status_code, 403)
        self.assertEqual(self.client.post("/api/plans", json={}).status_code, 403)
        for path in ("/", "/assets/app.js", "/assets/style.css"):
            self.assertEqual(self.client.get(path).status_code, 200)
        for path in ("/collector/app.py", "/assets/.env", "/assets/__pycache__", "/data/translation-errors.sqlite3"):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_settings_validation_does_not_echo_secret(self):
        response = self.client.put("/api/settings", json={"api_key": "private-test-value", "max_output_tokens": 1}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("private-test-value", response.text)
        self.assertNotIn("secret", self.client.get("/api/settings").json())

    def test_review_conflict_and_training_export(self):
        store = self.app.state.store
        article = store.save_article({"url": "https://example.com/article", "plan_id": "plan", "title": "示例",
            "collected_at": now(), "content_hash": "test", "text": "Keep dry 保持湿润 译文颠倒了含义。"})
        raw = {"source_lang": "en", "target_lang": "zh", "source_text": "Keep dry", "translated_text": "保持湿润",
            "evidence_quote": "译文颠倒了含义。", "corrected_text": "保持干燥", "error_analysis": "语义反转", "prevention": "核对极性"}
        case, _ = store.ingest_case(grounded_case(raw, article["text"], "manual"), article, "plan")
        self.assertEqual(self.client.get("/api/export/training").status_code, 400)
        body = {**raw, "version": case["version"], "status": "verified", "reviewer": "测试"}
        path = "/api/cases/" + case["id"]
        self.assertEqual(self.client.put(path, json=body, headers=self.headers).status_code, 200)
        self.assertEqual(self.client.put(path, json=body, headers=self.headers).status_code, 409)
        self.assertEqual(len(self.client.get(path).json()["history"]), 1)
        response = self.client.get("/api/export/training")
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(json.loads(archive.read("manifest.json"))["counts"], {"train": 1, "validation": 0, "test": 0})


if __name__ == "__main__":
    unittest.main()
