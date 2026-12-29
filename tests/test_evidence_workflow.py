"""Offline checks for complete review evidence and publication-date filtering."""
import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.extract import grounded_case
from collector.jobs import Runner
from collector.network import Page
from collector.schema import Plan, now
from collector.store import Store


RAW_CASE = {
    "source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
    "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。",
    "corrected_text": "保持干燥", "error_analysis": "语义反转", "prevention": "核对极性",
}
CASE_TEXT = "Keep dry 保持湿润 译文颠倒了含义。"
ATTRIBUTION = "The error was produced by MT engine ExampleEngine."
ANALYSIS = "The translation reversed the original instruction."


class ReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app(temporary.name, testing=True)
        self.store = self.app.state.store
        self.client = self.enterContext(TestClient(self.app))
        self.headers = {"X-TE-Token": self.client.get("/api/bootstrap").json()["token"]}

    def add_sources(self, texts):
        for index, text in enumerate(texts):
            article = self.store.save_article({
                "url": f"https://example.com/article/{index}", "plan_id": "plan",
                "title": "Offline fixture", "collected_at": now(), "text": text,
                "content_hash": hashlib.sha256(text.encode()).hexdigest(),
            })
            case, _ = self.store.ingest_case(grounded_case(RAW_CASE, text, "manual"), article, "plan")
        return case

    def review(self, case, **changes):
        return self.client.put("/api/cases/" + case["id"], headers=self.headers, json={
            **RAW_CASE, "version": case["version"], "status": "verified", "reviewer": "Test reviewer",
            "translation_origin": "mt", "tool_name": "ExampleEngine", "attribution_quote": ATTRIBUTION,
            "analysis_quote": ANALYSIS, **changes,
        })

    def test_review_uses_later_source_with_complete_evidence(self):
        case = self.add_sources([CASE_TEXT, " ".join([CASE_TEXT, ATTRIBUTION, ANALYSIS])])
        incomplete = self.review(case, reviewer="")
        self.assertEqual(incomplete.status_code, 422)
        self.assertIn("表单", incomplete.json()["detail"])
        self.assertNotIn(ATTRIBUTION, incomplete.text)
        self.assertEqual(self.store.get("case", case["id"]), case)
        response = self.review(case)
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        self.assertEqual(saved["translation_origin"], "mt")
        self.assertEqual(saved["analysis_quote"], ANALYSIS)
        self.assertEqual(saved["status"], "verified")
        self.assertEqual(len(self.store.all("revision")), 1)

    def test_review_does_not_stitch_partial_evidence_across_sources(self):
        case = self.add_sources([CASE_TEXT + " " + ATTRIBUTION, CASE_TEXT + " " + ANALYSIS])
        response = self.review(case)
        self.assertEqual(response.status_code, 400)
        self.assertIn("归属或分析引文", response.json()["detail"])
        self.assertEqual(self.store.get("case", case["id"]), case)
        self.assertEqual(self.store.all("revision"), [])

    def test_review_rejects_pair_absent_from_every_source(self):
        case = self.add_sources([" ".join([CASE_TEXT, ATTRIBUTION, ANALYSIS])])
        response = self.review(case, source_text="An unsupported new source")
        self.assertEqual(response.status_code, 400)
        self.assertIn("原文、错误译文及引文", response.json()["detail"])
        self.assertEqual(self.store.get("case", case["id"]), case)

    def test_failed_organization_rolls_back_review_revision_and_rule_support(self):
        case = self.add_sources([" ".join([CASE_TEXT, ATTRIBUTION, ANALYSIS])])
        knowledge = self.app.state.knowledge
        knowledge.organize()
        prior = self.store.all("knowledge_item")
        with patch.object(knowledge, "_build_rules", side_effect=ValueError("整理中断")):
            response = self.review(case, error_type="negation")
        self.assertEqual(response.status_code, 400)
        self.assertIn("整理中断", response.text)
        self.assertEqual(self.store.get("case", case["id"]), case)
        self.assertEqual(self.store.all("revision"), [])
        self.assertEqual(self.store.all("knowledge_item"), prior)
        saved = self.review(case, error_type="negation")
        self.assertEqual(saved.status_code, 200)
        detail = self.client.get("/api/cases/" + case["id"]).json()
        self.assertEqual(detail["case"]["version"], case["version"] + 1)
        self.assertEqual([r["before"] for r in detail["history"]], [case])
        self.assertEqual(self.store.all("knowledge_rule")[0]["support_reviewed"], 1)
        # A stale form is a version conflict even if it also contains an invalid quote.
        self.assertEqual(self.review(case, source_text="no longer valid").status_code, 409)

    def test_failed_manual_entry_can_retry_without_changing_lead_or_run(self):
        article = self.store.save_article({
            "url": "https://example.com/lead", "plan_id": "p", "run_id": "run", "status": "lead",
            "title": "Offline lead", "collected_at": now(), "text": CASE_TEXT, "content_hash": "hash",
        })
        knowledge = self.app.state.knowledge
        knowledge.organize()
        before = self.store.all("knowledge_item")
        url = "/api/articles/" + article["id"] + "/cases"
        with patch.object(knowledge, "_build_rules", side_effect=ValueError("整理中断")):
            response = self.client.post(url, headers=self.headers, json=RAW_CASE)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.all("case"), [])
        self.assertEqual(self.store.get("article", article["id"]), article)
        self.assertEqual(self.store.all("run_result")[0]["case_ids"], [])
        self.assertEqual(self.store.all("knowledge_item"), before)
        retry = self.client.post(url, headers=self.headers, json=RAW_CASE)
        self.assertTrue(retry.json()["inserted"])
        self.assertEqual(self.store.all("run_result")[0]["case_ids"], [retry.json()["case"]["id"]])
        self.assertEqual(self.store.get("knowledge_item", before[0]["id"])["status"], "deprecated")


class PublicationScopeTests(unittest.TestCase):
    def collect(self, *, include_unknown, indexed="20260928T120000Z", published=""):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        store = Store(temporary.name)
        plan = store.save_plan(Plan(
            search="gdelt", keywords=["translation error"], start_date="2026-09-28",
            end_date="2026-09-28", include_unknown_date=include_unknown,
        ))

        class FakeFetcher:
            def __init__(self, delay, cancelled):
                pass

            def get(self, url):
                if "api.gdeltproject.org/" in url:
                    payload = {"articles": [{"url": "https://example.com/article", "seendate": indexed}]}
                else:
                    payload = {"translation_errors": [RAW_CASE], "published_date": published}
                return Page(url, json.dumps(payload).encode(), "application/json")

        run = store.enqueue(plan["id"])
        Runner(store, fetcher_factory=FakeFetcher).execute(store.claim_run())
        return store.all("case"), store.all("article"), store.get("run", run["id"])

    def test_recent_indexing_does_not_make_unknown_publication_known(self):
        cases, articles, run = self.collect(include_unknown=False)
        self.assertEqual(cases, [])
        self.assertEqual(articles[0]["status"], "out_of_scope")
        self.assertEqual(articles[0]["published_date"], "")
        self.assertEqual(run["counts"]["skipped"], 1)

    def test_unknown_publication_allowed_even_when_indexing_is_outside_window(self):
        cases, _, run = self.collect(include_unknown=True, indexed="20250101T120000Z")
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["published_date"], "")
        self.assertEqual(run["status"], "completed")

    def test_actual_publication_date_takes_precedence_over_indexing(self):
        for published, indexed, expected in (
            ("2026-09-28", "20250101T120000Z", 1),
            ("2025-01-01", "20260928T120000Z", 0),
        ):
            with self.subTest(published=published):
                cases, _, _ = self.collect(include_unknown=True, indexed=indexed, published=published)
                self.assertEqual(len(cases), expected)


if __name__ == "__main__":
    unittest.main()
