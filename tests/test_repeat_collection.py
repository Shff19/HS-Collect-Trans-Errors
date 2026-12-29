"""Repeat collection preserves approvals; new evidence still invalidates them."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collector.extract import grounded_case
from collector.knowledge import Knowledge
from collector.schema import CaseData, Review, now
from collector.store import Store


class RepeatCollectionTests(unittest.TestCase):
    def setUp(self):
        artifacts = Path(__file__).resolve().parent.parent / ".test-artifacts"
        artifacts.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix="repeat-collection-", dir=artifacts)
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.knowledge = Knowledge(self.store)
        self.text = "Keep dry\n保持湿润\n译文颠倒了含义。"
        self.raw = grounded_case({
            "source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
            "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。",
            "error_type": "mistranslation", "corrected_text": "保持干燥",
            "error_analysis": "语义反转", "prevention": "核对指令的含义",
        }, self.text, "manual")
        self.article = self.article_for(self.text)
        case, _ = self.store.ingest_case(self.raw, self.article, "plan")
        fields = {name: case[name] for name in CaseData.model_fields}
        self.case = self.store.review_case(case["id"], Review(
            **fields, version=case["version"], status="verified", reviewer="审校员",
        ))
        self.knowledge.organize()
        rule = self.store.all("knowledge_rule")[0]
        self.rule = self.knowledge.review("knowledge_rule", rule["id"], rule["version"],
                                          "active", "审校员", "依据已核对")

    def article_for(self, text):
        return self.store.save_article({
            "url": "https://example.com/article", "title": "离线测试证据",
            "text": text, "content_hash": hashlib.sha256(text.encode()).hexdigest(),
            "collected_at": now(), "status": "collected", "plan_id": "plan",
        })

    def test_same_snapshot_and_plan_does_not_revise_case_or_active_rule(self):
        before_item = self.store.all("knowledge_item")[0]
        before_cycles = self.store.all("knowledge_cycle")
        with patch.object(self.store, "_put", wraps=self.store._put) as write:
            duplicate, inserted = self.store.ingest_case(self.raw, self.article, "plan")
            write.assert_not_called()
        self.assertFalse(inserted)
        self.assertEqual(duplicate, self.case)
        self.assertTrue(self.knowledge.organize()["unchanged"])
        self.assertEqual(self.store.all("knowledge_item"), [before_item])
        self.assertEqual(self.store.get("knowledge_rule", self.rule["id"]), self.rule)
        self.assertEqual(self.store.all("knowledge_cycle"), before_cycles)
        fields = {name: self.case[name] for name in CaseData.model_fields}
        saved = self.store.review_case(self.case["id"], Review(
            **fields, version=self.case["version"], status="verified",
            reviewer="审校员", review_note="重访后继续复核，版本有效",
        ))
        self.assertEqual(saved["version"], self.case["version"] + 1)

    def test_changed_snapshot_adds_evidence_and_returns_rule_to_draft(self):
        article = self.article_for(self.text + "\nUpdated source context.")
        updated, inserted = self.store.ingest_case(self.raw, article, "plan")
        self.assertFalse(inserted)
        self.assertEqual(updated["version"], self.case["version"] + 1)
        self.assertEqual(len(updated["evidence"]), 2)
        self.assertEqual(updated["evidence"][0], self.case["evidence"][0])
        self.knowledge.organize()
        rule = self.store.get("knowledge_rule", self.rule["id"])
        self.assertEqual(rule["status"], "draft")
        self.assertGreater(rule["version"], self.rule["version"])
        self.assertEqual(rule["reviews"], self.rule["reviews"])

    def test_new_plan_is_preserved_once_without_duplicate_evidence(self):
        updated, inserted = self.store.ingest_case(self.raw, self.article, "another-plan")
        self.assertFalse(inserted)
        self.assertEqual(updated["version"], self.case["version"] + 1)
        self.assertEqual(updated["plan_ids"], ["plan", "another-plan"])
        self.assertEqual(updated["evidence"], self.case["evidence"])
        repeated, _ = self.store.ingest_case(self.raw, self.article, "another-plan")
        self.assertEqual(repeated, updated)


if __name__ == "__main__":
    unittest.main()
