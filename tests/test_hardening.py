"""Regression tests for the review hardening pass: provenance, timers, training splits."""
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.datasets import build_training
from collector.extract import grounded_case
from collector.knowledge import Knowledge
from collector.schema import CaseData, Review, now
from collector.store import Store

TEXT = "Keep dry\n保持湿润\n译文颠倒了含义。"
RAW = {
    "source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
    "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。",
    "error_type": "mistranslation", "corrected_text": "保持干燥",
    "error_analysis": "语义反转", "prevention": "核对指令的含义",
}


def case_fixture(identifier, url, **extra):
    base = {"id": identifier, "status": "verified", "source_lang": "en", "target_lang": "zh",
            "source_text": "source " + identifier, "translated_text": "wrong " + identifier,
            "corrected_text": "right " + identifier, "holdout": False,
            "evidence": [{"url": url, "article_id": "article-" + url}]}
    return {**base, **extra}


class ExtractionProvenanceTests(unittest.TestCase):
    def test_model_analysis_quote_is_only_a_suggestion(self):
        case = grounded_case({**RAW, "analysis_quote": "译文颠倒了含义。"}, TEXT, "llm", "m1")
        self.assertEqual(case["analysis_basis"], "suggestion")

    def test_labelled_source_analysis_stays_source(self):
        case = grounded_case({**RAW, "analysis_quote": "译文颠倒了含义。"}, TEXT, "structured")
        self.assertEqual(case["analysis_basis"], "source")

    def test_model_attribution_is_reset_to_unknown_for_review(self):
        text = TEXT + "\n该译文由 ExampleEngine 机器翻译。"
        raw = {**RAW, "translation_origin": "mt", "tool_name": "ExampleEngine",
               "attribution_quote": "由 ExampleEngine 机器翻译"}
        case = grounded_case(raw, text, "llm", "m1")
        self.assertEqual(case["translation_origin"], "unknown")
        self.assertEqual(case["tool_name"], "")
        self.assertTrue(any("人工复核" in w for w in case["warnings"]))

    def test_one_character_quote_is_rejected(self):
        with self.assertRaises(ValueError):
            grounded_case({**RAW, "source_text": "K", "evidence_quote": "译文颠倒了含义。"}, TEXT, "structured")


class StoreAndReviewTests(unittest.TestCase):
    def setUp(self):
        artifacts = Path(__file__).resolve().parent.parent / ".test-artifacts"
        artifacts.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix="hardening-", dir=artifacts)
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.knowledge = Knowledge(self.store)

    def article(self, plan="plan", text=TEXT, url="https://example.com/a"):
        return self.store.save_article({
            "url": url, "title": "离线测试", "text": text,
            "content_hash": hashlib.sha256(text.encode()).hexdigest(),
            "collected_at": now(), "status": "collected", "plan_id": plan,
        })

    def test_seen_urls_is_scoped_to_plan(self):
        self.article(plan="p1", url="https://example.com/a")
        self.assertIn("https://example.com/a", self.store.seen_urls("p1"))
        self.assertNotIn("https://example.com/a", self.store.seen_urls("p2"))

    def test_review_keeps_source_provenance_until_analysis_changes(self):
        article = self.article()
        raw = grounded_case({**RAW, "analysis_quote": "译文颠倒了含义。"}, TEXT, "structured")
        case, _ = self.store.ingest_case(raw, article, "plan")
        fields = {name: case[name] for name in CaseData.model_fields}
        kept = self.store.review_case(case["id"], Review(**fields, version=case["version"], status="pending"))
        self.assertEqual(kept["analysis_basis"], "source")
        fields.update(error_analysis="人工改写的分析")
        changed = self.store.review_case(case["id"], Review(**fields, version=kept["version"], status="pending"))
        self.assertEqual(changed["analysis_basis"], "manual")

    def test_suggested_analysis_is_labelled_in_knowledge(self):
        article = self.article()
        raw = grounded_case(RAW, TEXT, "manual")
        raw = {**raw, "analysis_basis": "suggestion", "extraction_method": "llm"}
        case, _ = self.store.ingest_case(raw, article, "plan")
        self.knowledge.organize()
        item = next(i for i in self.store.all("knowledge_item") if i.get("source_case_id") == case["id"])
        self.assertEqual(item["analysis_label"], "自动建议")
        self.assertIn("分析为自动建议", item["citation_kind"])

    def test_manual_organize_does_not_postpone_scheduled_run(self):
        self.knowledge.save_settings(True, 60, 100)
        with self.store.connect(True) as conn:
            self.knowledge._settings(conn, {**self.knowledge.settings(conn), "next_run": "2000-01-01T00:00:00+00:00"})
        self.knowledge.organize()
        self.assertEqual(self.knowledge.settings()["next_run"], "2000-01-01T00:00:00+00:00")
        self.knowledge.organize(automatic=True)
        self.assertGreater(self.knowledge.settings()["next_run"], "2000-01-01T00:00:00+00:00")

    def test_rejecting_case_does_not_require_grounding(self):
        article = self.article()
        case, _ = self.store.ingest_case(grounded_case(RAW, TEXT, "manual"), article, "plan")
        fields = {name: case[name] for name in CaseData.model_fields}
        fields.update(status="rejected", review_note="重复案例")
        saved = self.store.review_case(case["id"], Review(**fields, version=case["version"]))
        self.assertEqual(saved["status"], "rejected")


class TrainingSplitTests(unittest.TestCase):
    def provenance(self, cases, universe=None):
        archive = zipfile.ZipFile(io.BytesIO(build_training(cases, universe)))
        return [json.loads(line) for line in archive.read("provenance.jsonl").decode().splitlines()]

    def test_cases_sharing_a_source_url_stay_in_one_group(self):
        cases = [case_fixture("a", "https://x.test/1"), case_fixture("b", "https://x.test/1"),
                 case_fixture("c", "https://x.test/2")]
        rows = {row["case_id"]: row for row in self.provenance(cases)}
        self.assertEqual(rows["a"]["group"], rows["b"]["group"])
        self.assertNotEqual(rows["a"]["group"], rows["c"]["group"])

    def test_holdout_propagates_to_connected_cases(self):
        cases = [case_fixture("held", "https://x.test/3", holdout=True),
                 case_fixture("linked", "https://x.test/3"),
                 case_fixture("other", "https://x.test/4")]
        rows = {row["case_id"]: row for row in self.provenance(cases)}
        self.assertEqual(rows["held"]["split"], "test")
        self.assertEqual(rows["linked"]["split"], "test")
        self.assertNotEqual(rows["other"]["split"], "test")

    def test_filtered_zip_resolves_transitive_holdout_across_unselected_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(directory, testing=True)
            cases = [
                case_fixture("selected", "https://x.test/1", source_text="Shared text"),
                case_fixture("clean", "https://x.test/2"),
                case_fixture("bridge", "https://x.test/3", status="pending", source_text="Shared  text"),
                case_fixture("held", "https://x.test/3", holdout=True, status="rejected"),
                case_fixture("private", "https://x.test/2", holdout=True, instance_kind="production"),
            ]
            for case in cases:
                app.state.store.put("case", case)
            with TestClient(app) as client:
                response = client.get("/api/export/training", params={"case_ids": "selected,clean"})
            self.assertEqual(response.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["selected_cases"], 2)
                self.assertEqual(manifest["counts"], {"test": 1, "validation": 0, "train": 1})
                provenance = [json.loads(row) for row in archive.read("provenance.jsonl").splitlines()]
                self.assertEqual({row["case_id"]: row["split"] for row in provenance}, {"selected": "test", "clean": "train"})
                self.assertEqual(json.loads(archive.read("test.jsonl"))["messages"][-1]["content"], "right selected")
                reviewed = [json.loads(row)["id"] for row in archive.read("reviewed-cases.jsonl").splitlines()]
                self.assertEqual(reviewed, ["clean", "selected"])

    def test_same_text_in_different_source_languages_is_kept(self):
        first = case_fixture("ja", "https://x.test/5", source_lang="ja", source_text="same", corrected_text="right")
        second = case_fixture("en", "https://x.test/6", source_lang="en", source_text="same", corrected_text="right")
        ids = {row["case_id"] for row in self.provenance([first, second])}
        self.assertEqual(ids, {"ja", "en"})


if __name__ == "__main__":
    unittest.main()
