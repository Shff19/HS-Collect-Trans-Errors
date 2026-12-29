"""Evidence changes, provenance review and legacy export boundaries."""
import copy
import csv
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.extract import grounded_case
from collector.jobs import ObservedFetcher, Runner
from collector.knowledge import Knowledge
from collector.knowledge_import import DETAIL_HEADERS
from collector.network import Page
from collector.schema import CaseData, Plan, Review, now
from collector.store import Store
from collector.taxonomy import classify


class KnowledgeReviewExtraTests(unittest.TestCase):
    def setUp(self):
        artifacts = Path(__file__).resolve().parent.parent / ".test-artifacts"
        artifacts.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="knowledge-review-", dir=artifacts)
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.knowledge = Knowledge(self.store)

    def item(self, **changes):
        body = {
            "pair": "en>zh", "source_lang": "en", "target_lang": "zh", "domain": "技术文档",
            "source_text": "Keep dry", "translated_text": "保持湿润", "corrected_text": "保持干燥",
            "entry_type": "reported", "citation_kind": "逐字引用", "status": "pending",
            "version": 1, "reviews": [], "explanation": "含义相反", "require_second_review": False,
            "sources": [{"source_url": "https://example.com/evidence", "entry_type": "reported"}],
            **classify("准确性", "误译"), **changes,
        }
        return self.store.put("knowledge_item", body)

    def activate(self, item):
        self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "审校甲", "核对原始依据")
        rule = self.store.all("knowledge_rule")[0]
        return self.knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "审校甲", "按此项目启用核查清单")

    def csv_content(self, citation="技术博客", output="保持湿润", corrected="保持干燥", domain="技术文档", severity="重大"):
        row = ["E01", "2026-09-29", "英→中", domain, "来源未披露", "准确性", "误译", severity,
               "Keep dry", output, corrected, "含义相反", citation, "来源报告", "https://example.com/evidence"]
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(DETAIL_HEADERS)
        writer.writerow(row)
        return stream.getvalue().encode("utf-8")

    def test_deprecating_only_support_disables_active_rule_and_retains_approval_history(self):
        item = self.item()
        active = self.activate(item)
        reviewed = self.store.get("knowledge_item", item["id"])
        self.knowledge.review("knowledge_item", item["id"], reviewed["version"], "deprecated", "审校乙", "依据不再适用")
        rule = self.store.get("knowledge_rule", active["id"])
        self.assertEqual(rule["status"], "draft")
        self.assertTrue(rule["stale"])
        self.assertEqual(rule["support_ids"], [])
        self.assertGreater(rule["version"], active["version"])
        self.assertEqual(rule["reviews"], active["reviews"])
        self.assertTrue(self.knowledge.rule_summaries()[0]["stale"])
        self.assertEqual(self.knowledge.rules_checklist_package([rule])["sets"][0]["rules"], [])
        with self.assertRaisesRegex(ValueError, "至少复核一条依据|依据已变化"):
            self.knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "审校甲", "旧依据不能继续启用")

    def test_rule_definition_change_requires_fresh_approval_even_when_support_is_same(self):
        item = self.item()
        active = self.activate(item)
        import collector.knowledge as module
        taxonomy = copy.deepcopy(module.TAXONOMY)
        subtype = next(t for t in taxonomy if t["code"] == active["taxonomy_code"])
        subtype["check"] += " 追加合同限定范围核查。"
        with patch.object(module, "TAXONOMY", taxonomy):
            self.knowledge.organize()
            revised = self.store.get("knowledge_rule", active["id"])
        self.assertEqual(revised["status"], "draft")
        self.assertGreater(revised["version"], active["version"])
        self.assertEqual(revised["check"], subtype["check"])
        self.assertEqual(revised["reviews"], active["reviews"])

    def test_same_file_import_is_idempotent_after_human_review(self):
        content = self.csv_content()
        first = self.knowledge.preview(content, "first.csv")
        self.knowledge.commit(first["preview_id"])
        item = self.store.all("knowledge_item")[0]
        self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "审校甲", "保留已复核结论")
        before = self.store.get("knowledge_item", item["id"])
        second = self.knowledge.preview(content, "renamed.csv")
        self.knowledge.commit(second["preview_id"])
        after = self.store.get("knowledge_item", item["id"])
        self.assertEqual(len(self.store.all("knowledge_item")), 1)
        self.assertEqual(after["sources"], before["sources"])
        self.assertEqual(after["status"], "reviewed")
        self.assertEqual(after["version"], before["version"])
        self.assertEqual(after["reviews"], before["reviews"])
        cycles_before = len(self.store.all("knowledge_cycle"))
        self.assertTrue(self.knowledge.organize()["unchanged"])
        self.assertEqual(len(self.store.all("knowledge_cycle")), cycles_before)

    def test_new_conflicting_provenance_preserves_review_and_reverts_rule_to_draft(self):
        first = self.knowledge.preview(self.csv_content(), "first.csv")
        self.knowledge.commit(first["preview_id"])
        item = self.store.all("knowledge_item")[0]
        active = self.activate(item)
        before = self.store.get("knowledge_item", item["id"])
        second = self.knowledge.preview(self.csv_content(output="保持潮湿"), "second.csv")
        self.knowledge.commit(second["preview_id"])
        after = self.store.get("knowledge_item", item["id"])
        self.assertEqual(after["translated_text"], before["translated_text"])
        self.assertEqual(after["corrected_text"], before["corrected_text"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["reviews"], before["reviews"])
        self.assertEqual(len(after["sources"]), 2)
        self.assertTrue(after["conflicting_sources"])
        self.assertEqual(self.store.get("knowledge_rule", active["id"])["status"], "draft")

    def test_merged_source_retains_original_risk_and_language_metadata(self):
        first = self.knowledge.preview(self.csv_content(), "first.csv")
        self.knowledge.commit(first["preview_id"])
        second = self.knowledge.preview(self.csv_content(domain="医疗健康", severity="严重"), "second.csv")
        self.knowledge.commit(second["preview_id"])
        item = self.store.all("knowledge_item")[0]
        self.assertEqual(len(item["sources"]), 2)
        original, new = item["sources"]
        self.assertEqual(original["severity_original"], "重大")
        self.assertEqual(new["severity_original"], "严重")
        self.assertEqual(new["domain"], "医疗健康")
        self.assertEqual(new["original_pair"], "英→中")
        self.assertEqual(new["source_language_original"], "英")
        self.assertEqual(new["target_language_original"], "中")

    def test_reviewed_statistics_do_not_enter_legacy_case_or_training_exports(self):
        item = self.item(entry_type="statistical", citation_kind="统计结论", source_text="错误率统计")
        self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "研究员", "已核对研究口径")
        client = TestClient(create_app(self.temp.name, testing=True))
        self.addCleanup(client.close)
        self.assertEqual(client.get("/api/cases").json()["total"], 0)
        self.assertEqual(client.get("/api/export/jsonl").content, b"")
        response = client.get("/api/export/training")
        self.assertEqual(response.status_code, 400)
        self.assertIn("没有已复核", response.json()["detail"])
        knowledge_export = client.get("/api/knowledge/export.jsonl").text
        self.assertIn('"entry_type":"statistical"', knowledge_export)
        self.assertIn('"status":"reviewed"', knowledge_export)

    def test_original_case_review_states_drive_separate_knowledge_projection(self):
        text = "Keep dry\n保持湿润\n译文颠倒了含义。"
        article = self.store.save_article({
            "url": "https://example.com/article", "title": "实际证据", "text": text,
            "content_hash": hashlib.sha256(text.encode()).hexdigest(), "plan_id": "example-plan",
            "collected_at": now(), "status": "collected",
        })
        raw = {"source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
               "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。", "error_type": "negation"}
        case, _ = self.store.ingest_case(grounded_case(raw, text, "manual"), article, "example-plan")
        self.knowledge.organize()
        item = self.store.all("knowledge_item")[0]
        self.assertEqual(item["source_case_id"], case["id"])
        self.assertEqual(item["status"], "pending")
        with self.assertRaisesRegex(ValueError, "案例库"):
            self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "审校甲", "不能绕过案例复核")
        fields = {name: case[name] for name in CaseData.model_fields}
        verified = self.store.review_case(case["id"], Review(**{**fields, "corrected_text": "保持干燥",
            "error_analysis": "正反含义错误", "prevention": "核对警示的状态与逻辑", "status": "verified", "version": case["version"], "reviewer": "审校甲"}))
        self.knowledge.organize()
        projection = self.store.get("knowledge_item", item["id"])
        self.assertEqual(projection["status"], "reviewed")
        self.assertTrue(projection["evidence_verified"])
        self.assertEqual(projection["source_case_version"], verified["version"])
        active_rule = self.store.all("knowledge_rule")[0]
        active_rule = self.knowledge.review("knowledge_rule", active_rule["id"], active_rule["version"], "active", "审校甲", "已核对真实案例")
        fields = {name: verified[name] for name in CaseData.model_fields}
        self.store.review_case(case["id"], Review(**fields, status="rejected", version=verified["version"], reviewer="审校乙", review_note="证据不足"))
        self.knowledge.organize()
        self.assertEqual(self.store.get("knowledge_item", item["id"])["status"], "deprecated")
        self.assertEqual(self.store.get("knowledge_rule", active_rule["id"])["status"], "draft")

    def test_source_backoff_survives_store_and_fetcher_restart(self):
        self.knowledge.save_settings(True, 60, 100)
        self.knowledge.record_source("https://example.com/feed", "HTTP 429", 600)
        restarted = Knowledge(Store(self.temp.name))
        original = Mock()
        fetcher = ObservedFetcher(original, restarted)
        with self.assertRaisesRegex(ValueError, "暂停至"):
            fetcher.get("https://example.com/article")
        original.get.assert_not_called()
        self.assertIsNotNone(restarted.source_cooldown("https://example.com/other"))

    def test_high_risk_return_to_pending_starts_new_two_person_review_round(self):
        item = self.item(domain="医疗健康", require_second_review=True, severity_original="严重")
        first = self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "审校甲", "初轮第一人复核")
        self.assertEqual(first["status"], "pending")
        second = self.knowledge.review("knowledge_item", item["id"], first["version"], "reviewed", "审校乙", "初轮第二人复核")
        self.assertEqual(second["status"], "reviewed")
        pending = self.knowledge.review("knowledge_item", item["id"], second["version"], "pending", "审校丙", "发现剂量适用语境不足，重新复核")
        self.assertEqual(pending["status"], "pending")
        restarted = self.knowledge.review("knowledge_item", item["id"], pending["version"], "reviewed", "审校甲", "第二轮第一人重新核对")
        self.assertEqual(restarted["status"], "pending")
        self.assertEqual(restarted["reviews"][:len(second["reviews"])], second["reviews"])
        self.assertEqual(len(restarted["reviews"]), 4)
        reconfirmed = self.knowledge.review("knowledge_item", item["id"], restarted["version"], "reviewed", "审校乙", "第二轮第二人重新确认")
        self.assertEqual(reconfirmed["status"], "reviewed")

    def test_invalid_rss_content_is_recorded_as_functional_source_failure(self):
        self.knowledge.save_settings(True, 60, 100)
        plan = self.store.save_plan(Plan(search="bing_news", keywords=["translation error"]))
        self.store.enqueue(plan["id"])
        run = self.store.claim_run()

        def get(url):
            if "bing.com" in url:
                return Page(url, b"<!DOCTYPE html><html><body>No RSS here</body></html>", "text/html")
            return Page(url, b'{"articles":[]}', "application/json")

        Runner(self.store, fetcher_factory=lambda *_: Mock(get=Mock(side_effect=get))).execute(run)
        health = next(s for s in self.store.all("knowledge_source_health") if s["host"] == "www.bing.com")
        self.assertGreater(health["failures"], 0)
        self.assertGreater(health["consecutive_failures"], 0)
        self.assertTrue(health["next_attempt"])


if __name__ == "__main__":
    unittest.main()
