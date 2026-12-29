"""Review, provenance, repeat intake and automatic organization boundaries."""
import base64
import csv
import io
import tempfile
import unittest

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.knowledge import Knowledge
from collector.knowledge_import import LIVE_HEADERS
from collector.schema import now
from collector.store import Conflict, Store


def upload(source="Take 5 mg", wrong="服用50毫克", domain="医疗健康", severity="严重"):
    headers = [*LIVE_HEADERS, "入库版本", "状态"]
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(headers)
    writer.writerow(["N1", "英语", "中文", "英→中", "准确性", "数字错误", domain, source, wrong, "服用5毫克", "剂量增加十倍", "未实测", "研究", "https://example.com/research", "2026-09-29", "高", severity, "类型重构", "v2", "现行"])
    return stream.getvalue().encode()


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.knowledge = Knowledge(self.store)

    def intake(self, content=None):
        preview = self.knowledge.preview(content or upload(), "rows.csv")
        self.assertEqual(preview["summary"]["invalid"], 0)
        result = self.knowledge.commit(preview["preview_id"])
        return preview, result, self.store.all("knowledge_item")[0]

    def test_import_is_pending_and_idempotent_without_legacy_cases(self):
        preview, result, item = self.intake()
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["source_status"], "现行")
        self.assertFalse(item["evidence_verified"])
        self.assertEqual(self.knowledge.commit(preview["preview_id"]), result)
        _, repeated, _ = self.intake()
        self.assertEqual(repeated["inserted"], 0)
        self.assertEqual(repeated["merged"], 1)
        self.assertEqual(self.store.all("case"), [])
        self.assertEqual(len(self.store.all("knowledge_import")), 2)

    def test_second_reviewer_and_conflict_protection(self):
        _, _, item = self.intake()
        first = self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "Alice", "首审")
        self.assertEqual(first["status"], "pending")
        same = self.knowledge.review("knowledge_item", item["id"], first["version"], "reviewed", "Alice", "重复确认")
        self.assertEqual(same["status"], "pending")
        second = self.knowledge.review("knowledge_item", item["id"], same["version"], "reviewed", "Bob", "独立复核")
        self.assertEqual(second["status"], "reviewed")
        with self.assertRaises(Conflict):
            self.knowledge.review("knowledge_item", item["id"], 1, "deprecated", "Bob", "过期版本")

    def test_rule_needs_reviewed_support_and_changed_evidence_revokes_activation(self):
        _, _, item = self.intake(upload(domain="技术", severity="轻微"))
        rule = self.store.all("knowledge_rule")[0]
        with self.assertRaises(ValueError):
            self.knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "Alice", "启用")
        self.knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "Alice", "核对教学模式")
        rule = self.store.get("knowledge_rule", rule["id"])
        active = self.knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "Alice", "仅人工检查")
        self.assertEqual(active["status"], "active")
        # Same original, alternative output is merged without replacing the reviewed primary.
        self.intake(upload(wrong="服用500毫克", domain="技术", severity="轻微"))
        primary = self.store.get("knowledge_item", item["id"])
        self.assertEqual(primary["translated_text"], "服用50毫克")
        self.assertEqual(primary["status"], "reviewed")
        self.assertTrue(primary["conflicting_sources"])
        self.assertEqual(self.store.get("knowledge_rule", rule["id"])["status"], "draft")

    def test_organize_unchanged_does_not_append_cycles_and_disabled_is_offline(self):
        self.intake()
        cycles = len(self.store.all("knowledge_cycle"))
        self.assertTrue(self.knowledge.organize()["unchanged"])
        self.assertEqual(len(self.store.all("knowledge_cycle")), cycles)
        self.assertIsNone(self.knowledge.organize(automatic=True))
        self.knowledge.save_settings(True, 60, 100)
        self.knowledge.organize(automatic=True)
        self.assertIsNone(self.knowledge.organize(automatic=True))

    def test_gap_is_reviewed_count_and_numbers_do_not_inflate_diversity(self):
        self.intake()
        self.intake(upload(source="Take 6 mg"))
        row = self.knowledge.dashboard()["coverage"][0]
        self.assertEqual((row["total"], row["reviewed"], row["deficit"], row["pattern_families"]), (2, 0, 100, 1))
        plan = self.knowledge.coverage_plan("en>zh", False)
        self.assertFalse(plan["enabled"])
        self.assertFalse(plan["use_llm"])
        self.assertEqual(plan["id"], self.knowledge.coverage_plan("en>zh", False)["id"])
        with self.assertRaises(ValueError):
            self.knowledge.coverage_plan("多→多")

    def test_persisted_source_backoff_survives_new_store(self):
        url = "https://example.com/page"
        self.knowledge.record_source(url, "HTTP 429", 3600)
        fresh = Knowledge(Store(self.store.directory))
        self.assertGreater(fresh.source_cooldown(url), now())
        fresh.record_source(url)
        self.assertIsNone(fresh.source_cooldown(url))

    def test_manual_classification_keeps_original_and_updates_draft(self):
        _, _, item = self.intake(upload(domain="技术", severity="轻微"))
        reviewed = self.knowledge.review("knowledge_item", item["id"], item["version"], "pending", "审校", "按领域核对",
            taxonomy_code="accuracy.negation_logic", prevention="核对否定范围")
        self.assertTrue(reviewed["classification_manual"])
        self.assertEqual(reviewed["error_l2"], "数字错误")
        self.assertEqual(reviewed["prevention"], "核对否定范围")
        self.assertEqual(reviewed["sources"][0]["error_l2"], "数字错误")
        self.assertTrue(any(r["taxonomy_code"] == "accuracy.negation_logic" for r in self.store.all("knowledge_rule")))

    def test_dynamic_plan_reserves_budget_and_body_notes_never_generate_rules(self):
        self.intake()
        plan = self.knowledge.source_plan()
        self.assertFalse(plan["enabled"])
        self.assertFalse(plan["use_llm"])
        self.assertFalse(plan["revisit"])
        self.assertLess(len(plan["page_urls"]), plan["max_pages"])
        self.assertIn("https://legendsoflocalization.com/feed/", plan["feed_urls"])
        self.store.save_article({"url": "https://example.com/readable", "title": "Error discussion", "status": "lead", "text": "No bilingual evidence is given.",
            "content_hash": "hash", "plan_id": plan["id"], "collected_at": now()})
        rules = len(self.store.all("knowledge_rule"))
        self.knowledge.organize()
        notes = [i for i in self.store.all("knowledge_item") if i["entry_type"] == "source_note"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["source_text"], "")
        self.assertFalse(notes[0]["evidence_verified"])
        self.assertEqual(len(self.store.all("knowledge_rule")), rules)


class KnowledgeAPITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app(temp.name, testing=True)
        self.client = self.enterContext(TestClient(self.app))
        self.headers = {"X-TE-Token": self.client.get("/api/bootstrap").json()["token"]}

    def test_preview_commit_export_and_no_training_pollution(self):
        body = {"filename": "rows.csv", "content_base64": base64.b64encode(upload()).decode()}
        self.assertEqual(self.client.post("/api/knowledge/import/preview", json=body).status_code, 403)
        response = self.client.post("/api/knowledge/import/preview", headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        result = self.client.post(f'/api/knowledge/import/{response.json()["preview_id"]}/commit', headers=self.headers, json={})
        self.assertEqual(result.json()["inserted"], 1)
        self.assertEqual(self.client.get("/api/cases").json()["total"], 0)
        data = self.client.get("/api/knowledge/export.jsonl?entry_type=reconstructed").text
        self.assertIn('"entry_type":"reconstructed"', data)
        self.assertNotIn(str(self.app.state.store.path), data)
        self.assertEqual(self.client.get("/api/knowledge/export.jsonl?status=reviewed").text, "")
        self.assertEqual(self.client.get("/assets/knowledge.js").status_code, 200)
        self.assertEqual(self.client.get("/assets/knowledge.py").status_code, 404)

    def test_bad_encoding_and_unexpected_fields_are_safe(self):
        body = {"filename": "secret.csv", "content_base64": "not base64"}
        response = self.client.post("/api/knowledge/import/preview", json=body, headers=self.headers)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("not base64", response.text)
        response = self.client.put("/api/knowledge/settings", json={"enabled": True, "api_key": "secret"}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn('"secret"', response.text)


if __name__ == "__main__":
    unittest.main()
