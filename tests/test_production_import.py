import unittest

from collector.datasets import build_training
from collector.production import checklist_package, production_record, strip_preview


class ProductionImportTests(unittest.TestCase):
    def test_preview_strips_names_paths_and_mail_before_commit(self):
        preview = strip_preview("客户 Acme 的文件在 /home/qa/secret.txt ，联系 a@b.co", ["Acme"])
        self.assertNotIn("Acme", preview["text"])
        self.assertNotIn("/home/qa/secret.txt", preview["text"])
        self.assertNotIn("a@b.co", preview["text"])
        self.assertFalse(preview["committed"])
        self.assertGreaterEqual(len(preview["redactions"]), 3)
        self.assertEqual({r["kind"]: r["value"] for r in preview["redactions"]},
                         {"客户名": "[客户名]", "路径": "[路径]", "邮箱": "[邮箱]"})
        with self.assertRaises(ValueError):
            production_record(preview, confirmed=False)
        saved = production_record(preview, confirmed=True)
        self.assertEqual(saved["status"], "待复核")
        self.assertEqual(saved["instance_kind"], "production")

    def test_production_rows_stay_out_of_training_and_the_checklist_is_human(self):
        research = {"id": "c1", "status": "verified", "corrected_text": "付款", "translated_text": "支付",
                    "source_text": "Pay", "source_lang": "en", "target_lang": "zh", "holdout": False, "evidence": []}
        production = {**research, "id": "c2", "instance_kind": "production"}
        with self.assertRaises(ValueError):
            build_training([production])
        archive = build_training([research, production])
        self.assertTrue(archive)
        pack = checklist_package([{"text": "核对金额"}])
        self.assertEqual(pack["purpose"], "人工清单")
        self.assertFalse(pack["sets"][0]["enabled"])
        self.assertIn("不能据此自动判定", pack["honesty"])

    def test_high_risk_merge_reverts_reviewed_item_to_pending_d1(self):
        import tempfile
        from pathlib import Path
        from collector.knowledge import Knowledge
        from collector.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            knowledge = Knowledge(store)
            normal = {
                "entry_type": "reported",
                "pair": "en>zh", "source_lang": "en", "target_lang": "zh",
                "domain": "技术文档",
                "source_text": "Terminate immediately",
                "translated_text": "立即结束",
                "corrected_text": "立即终止",
                "explanation": "术语不准确",
                "error_l1": "准确性", "error_l2": "误译",
                "severity_original": "轻微",
                "citation_kind": "逐字引用",
                "status": "pending",
                "version": 1,
                "reviews": [],
                "provenance": {"file_sha256": "a1", "sheet": "s1", "row": 1, "source_url": "https://example.com/1"},
            }
            p1 = store.put("knowledge_preview", {
                "file": "f1.xlsx", "items": [normal], "summary": {"invalid": 0}, "errors": [],
                "expires": "2099-01-01T00:00:00Z", "committed": False,
            })
            knowledge.commit(p1["id"])
            item = knowledge.query()["items"][0]
            reviewed = knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "审校甲", "确认普通证据")
            self.assertEqual(reviewed["status"], "reviewed")

            # Merge a high-risk critical source with identical source/translated/classification key.
            critical = {
                **normal,
                "domain": "法律合同",
                "severity_original": "严重",
                "provenance": {"file_sha256": "b2", "sheet": "s1", "row": 2, "source_url": "https://example.com/2"},
            }
            p2 = store.put("knowledge_preview", {
                "file": "f2.xlsx", "items": [critical], "summary": {"invalid": 0}, "errors": [],
                "expires": "2099-01-01T00:00:00Z", "committed": False,
            })
            knowledge.commit(p2["id"])
            merged = knowledge.query()["items"][0]
            self.assertTrue(merged["require_second_review"])
            self.assertEqual(merged["status"], "pending")
            self.assertEqual(merged["reviews"][0]["reviewer"], "审校甲")
            rule = knowledge.query_rules()[0]
            with self.assertRaisesRegex(ValueError, "至少复核一条依据"):
                knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "审校甲", "试图绕过双人复核")

            second = knowledge.review("knowledge_item", merged["id"], merged["version"], "reviewed", "审校乙", "第二人复核通过")
            self.assertEqual(second["status"], "reviewed")
            rule = knowledge.query_rules()[0]
            activated = knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "审校乙", "双人复核后启用")
            self.assertEqual(activated["status"], "active")

    def test_oversized_production_blocked_on_approve_and_never_truncated_on_export_d2(self):
        import tempfile
        from pathlib import Path
        from collector.store import Store

        tail_note = "例外：不可直译品牌专有名词"
        long_text = ("A" * 2000) + tail_note
        self.assertGreater(len(long_text), 2000)
        preview = strip_preview(long_text)
        self.assertTrue(preview["over_limit"])
        rec = production_record(preview, confirmed=True, language_pair="en>zh")

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "prod.sqlite3")
            saved = store.save_production(rec)
            with self.assertRaisesRegex(ValueError, "2,000"):
                store.review_production(saved["id"], version=saved["version"], approval="approved", reviewer="QA")

        # Even if a >2000 char record already exists as approved, checklist_package splits losslessly instead of truncating.
        pack = checklist_package([{"text": long_text, "approval": "approved", "language_pair": "en>zh"}], only_approved=True)
        rules = pack["sets"][0]["rules"]
        self.assertEqual(len(rules), 2)
        self.assertTrue(all(len(r["text"].encode("utf-16-le")) // 2 <= 2000 for r in rules))
        self.assertIn(tail_note, "".join(r["text"] for r in rules))


if __name__ == "__main__":
    unittest.main()
