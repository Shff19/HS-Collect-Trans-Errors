"""Search must surface reviewed lessons and merged evidence without changing exports."""
import json
import tempfile
import unittest

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.extract import grounded_case
from collector.schema import now


class CaseSearchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app(temporary.name, testing=True)
        self.client = self.enterContext(TestClient(self.app))
        self.store = self.app.state.store
        self.raw = {
            "source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
            "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。",
            "corrected_text": "保持干燥", "error_analysis": "反转否定含义",
            "prevention": "复核百分号 50%_done", "context": "包装防潮说明",
        }
        first = self.store.save_article({
            "url": "https://example.com/original", "title": "首发报道", "plan_id": "plan-a",
            "collected_at": now(), "content_hash": "first", "text": "Keep dry 保持湿润 译文颠倒了含义。",
        })
        self.case, _ = self.store.ingest_case(grounded_case(self.raw, first["text"], "manual"), first, "plan-a")
        second = self.store.save_article({
            "url": "https://second.example.com/follow-up", "title": "后续核查报道", "plan_id": "plan-b",
            "collected_at": now(), "content_hash": "second", "text": "Keep dry 保持湿润 后续独有证据。",
        })
        second_raw = {**self.raw, "evidence_quote": "后续独有证据。"}
        self.case, _ = self.store.ingest_case(grounded_case(second_raw, second["text"], "manual"), second, "plan-b")

    def test_source_outcomes_count_distinct_pages_and_all_merged_evidence(self):
        for index, (url, text) in enumerate([
            ("https://example.com/original", "new snapshot"),
            ("https://example.com/second?private=yes", "other content"),
            ("https://example.com/failed", ""),
            ("file:///unrelated", "local"),
        ]):
            self.store.save_article({"url": url, "title": "", "plan_id": "plan-a", "text": text,
                                     "collected_at": now(), "content_hash": str(index)})
        path = "/api/analytics/sources"
        result = self.client.get(path).json()
        self.assertEqual(result, {"total": 2, "items": [
            {"host": "example.com", "pages": 2, "with_cases": 1, "verified": 0},
            {"host": "second.example.com", "pages": 1, "with_cases": 1, "verified": 0},
        ]})
        with self.store.connect(True) as conn:
            self.store._put(conn, "case", {**self.case, "status": "verified"})
        updated = self.client.get(path).json()
        self.assertEqual([s["verified"] for s in updated["items"]], [1, 1])
        self.assertNotIn("private", json.dumps(updated))

    def test_reusable_content_and_merged_evidence_are_searchable(self):
        for query in ("保持干燥", "50%_done", "包装防潮", "后续核查", "SECOND.EXAMPLE.COM", "后续独有证据"):
            with self.subTest(query=query):
                data = self.client.get("/api/cases", params={"q": query}).json()
                self.assertEqual(data["total"], 1)
                self.assertEqual(data["items"][0]["id"], self.case["id"])

    def test_search_is_literal_and_combines_with_existing_filters(self):
        self.assertEqual(self.client.get("/api/cases", params={"q": "%_"}).json()["total"], 1)
        self.assertEqual(self.client.get("/api/cases", params={"q": "50X_done"}).json()["total"], 0)
        self.assertEqual(self.client.get("/api/cases", params={"q": "' OR 1=1 --"}).json()["total"], 0)
        for filters, expected in (({"status": "verified"}, 0), ({"plan_id": "plan-b"}, 1), ({"plan_id": "missing"}, 0)):
            self.assertEqual(self.client.get("/api/cases", params={"q": "后续独有证据", **filters}).json()["total"], expected)

    def test_summary_and_review_queue_filter_on_full_evidence_but_return_only_list_data(self):
        params = {"q": "后续独有证据", "status": "pending", "plan_id": "plan-b"}
        summary = self.client.get("/api/cases", params={**params, "view": "summary"}).json()
        self.assertEqual(summary["total"], 1)
        item = summary["items"][0]
        self.assertEqual(item["evidence_count"], 2)
        for key in ("source_text", "translated_text", "corrected_text", "analysis_basis", "source_title"):
            self.assertEqual(item[key], self.case[key])
        self.assertNotIn("evidence", item)
        self.assertNotIn("error_analysis", item)
        queue = self.client.get("/api/cases", params={**params, "view": "ids"}).json()
        self.assertEqual(queue["items"], [{"id": self.case["id"]}])
        self.assertEqual(self.client.get("/api/cases", params=params).json()["items"], [self.case])
        export = self.client.get("/api/export/jsonl", params={**params, "view": "ids"}).json()
        self.assertEqual(export["evidence"], self.case["evidence"])

    def test_research_export_matches_list_search_across_pages(self):
        params = {"q": "后续独有证据", "status": "pending"}
        listed = self.client.get("/api/cases", params={**params, "page": 2, "page_size": 1}).json()
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"], [])
        exported = self.client.get("/api/export/jsonl", params=params)
        self.assertEqual(exported.status_code, 200)
        rows = [json.loads(line) for line in exported.text.splitlines()]
        self.assertEqual([row["id"] for row in rows], [self.case["id"]])
        csv = self.client.get("/api/export/csv", params=params)
        self.assertEqual(csv.status_code, 200)
        self.assertIn("保持干燥", csv.content.decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
