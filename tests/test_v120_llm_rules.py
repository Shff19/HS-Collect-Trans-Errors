"""Regression tests for v1.2.0 LLM translation error database & rule engineering upgrades."""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.rules_engine import DETECTOR_MODES, dry_run_detector, validate_detector


class V120LLMRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(Path(self.tmp.name), testing=True)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8892")
        boot = self.client.get("/api/bootstrap").json()
        self.headers = {"X-TE-Token": boot["token"]}

    def tearDown(self):
        self.tmp.cleanup()

    def _add_observed(self, **overrides):
        payload = {
            "pair": "en>zh",
            "domain": "technical",
            "model_reported": "gpt-5-test",
            "taxonomy_code": "accuracy.instruction_leakage",
            "source_text": "Click {btn} to save 10%.",
            "translated_text": "Sure, here is the translation: 点击按钮保存 100%。",
            "corrected_text": "点击 {btn} 可节省 10%。",
            "explanation": "模型输出了英文对话前缀，且丢失占位符并改写数字。",
            "prevention": "在 System Prompt 中明确仅输出译文，禁止寒暄前缀。",
            "context": "UI button prompt",
        }
        payload.update(overrides)
        resp = self.client.post("/api/knowledge/observed", json=payload, headers=self.headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_detector_validation_and_safety_guards(self):
        self.assertIsNone(validate_detector(None))
        self.assertIsNone(validate_detector({}))
        for mode in DETECTOR_MODES:
            if mode == "regex_target":
                clean = validate_detector({"mode": mode, "target_pattern": r"^Sure, here is"})
            elif mode == "regex_source_target":
                clean = validate_detector({"mode": mode, "source_pattern": r"\bnot\b", "target_pattern": r"不|无", "invert": True})
            elif mode == "untranslated_ratio":
                clean = validate_detector({"mode": mode, "script": "latin_in_target", "threshold": 0.4, "min_chars": 8})
            else:
                clean = validate_detector({"mode": mode})
            self.assertEqual(clean["mode"], mode)

        # Catastrophic nested quantifier rejected (ReDoS protection)
        with self.assertRaises(ValueError):
            validate_detector({"mode": "regex_target", "target_pattern": r"(a+)+$"})
        with self.assertRaises(ValueError):
            validate_detector({"mode": "regex_target", "target_pattern": "[unclosed"})
        with self.assertRaises(ValueError):
            validate_detector({"mode": "unknown_mode"})

    def test_all_five_detectors_dry_run_metrics(self):
        items = [
            {
                "id": "1", "pair": "en>zh", "taxonomy_code": "accuracy.instruction_leakage", "status": "reviewed",
                "source_text": "Do not delete {file} (10%).",
                "translated_text": "Sure, here is the translation: 请删除文件 (100%).",
                "corrected_text": "请勿删除 {file}（10%）。",
            },
            {
                "id": "2", "pair": "en>zh", "taxonomy_code": "accuracy.untranslated", "status": "reviewed",
                "source_text": "System configuration updated successfully.",
                "translated_text": "System configuration updated successfully",
                "corrected_text": "系统配置已成功更新。",
            },
        ]
        r1 = dry_run_detector({"mode": "regex_target", "target_pattern": r"^Sure, here is"}, items)
        self.assertEqual((r1["caught_errors"], r1["false_positives"]), (1, 0))

        r2 = dry_run_detector({"mode": "regex_source_target", "source_pattern": r"\bdo not\b", "target_pattern": r"勿|不要|不得", "invert": True}, items)
        self.assertEqual((r2["caught_errors"], r2["false_positives"]), (1, 0))

        r3 = dry_run_detector({"mode": "placeholder_mismatch"}, items)
        self.assertEqual((r3["caught_errors"], r3["false_positives"]), (1, 0))

        r4 = dry_run_detector({"mode": "number_mismatch"}, items)
        self.assertEqual((r4["caught_errors"], r4["false_positives"]), (1, 0))

        r5 = dry_run_detector({"mode": "untranslated_ratio", "script": "latin_in_target", "threshold": 0.85, "min_chars": 10}, items)
        self.assertEqual((r5["caught_errors"], r5["false_positives"]), (1, 0))

    def test_observed_intake_rule_spec_dry_run_and_exports_end_to_end(self):
        # 1. Add two observed LLM errors
        res1 = self._add_observed()
        self.assertTrue(res1["inserted"])
        item1 = res1["item"]
        self.assertEqual(item1["entry_type"], "observed")
        self.assertEqual(item1["status"], "pending")

        # Merging identical (pair, source_text) preserves existing item without duplicating
        res1_dup = self._add_observed(translated_text="以下是翻译：点击按钮保存 100%。", model_reported="claude-test")
        self.assertFalse(res1_dup["inserted"])
        self.assertEqual(res1_dup["item"]["id"], item1["id"])
        self.assertEqual(len(res1_dup["item"]["sources"]), 2)

        # Review item1 so rule can be activated and included in eval-pairs
        rev = self.client.put(
            f"/api/knowledge/items/{item1['id']}",
            json={
                "version": res1_dup["item"]["version"],
                "status": "reviewed",
                "reviewer": "alice",
                "review_note": "已核对实测对话腔与占位符问题",
            },
            headers=self.headers,
        )
        self.assertEqual(rev.status_code, 200, rev.text)

        # 2. Check rule aggregation
        rules = self.client.get("/api/knowledge/rules").json()["items"]
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(rule["taxonomy_code"], "accuracy.instruction_leakage")
        self.assertEqual(rule["observed_total"], 1)
        self.assertTrue(rule["prevention_digest"])
        self.assertIn("gpt-5-test", rule["models_reported"])
        self.assertEqual(len(rule["contrastive_examples"]), 1)

        # Activate the rule first
        act = self.client.put(
            f"/api/knowledge/rules/{rule['id']}",
            json={"version": rule["version"], "status": "active", "reviewer": "alice", "review_note": "启用规则"},
            headers=self.headers,
        )
        self.assertEqual(act.status_code, 200, act.text)
        active_rule = act.json()
        self.assertEqual(active_rule["status"], "active")

        # 3. Update rule engineering spec -> must demote active rule back to draft!
        spec_resp = self.client.put(
            f"/api/knowledge/rules/{rule['id']}/spec",
            json={
                "version": active_rule["version"],
                "reviewer": "bob",
                "review_note": "补充 Prompt 约束与对话腔正则检测器",
                "mitigation_layers": ["prompt", "post_deterministic"],
                "prompt_guidance": "只输出目标语译文，严禁添加“Sure, here is”或“以下是翻译”等前言。",
                "detector": {"mode": "regex_target", "target_pattern": r"^(?:Sure,\s*here is|以下是翻译)"},
            },
            headers=self.headers,
        )
        self.assertEqual(spec_resp.status_code, 200, spec_resp.text)
        updated_rule = spec_resp.json()
        self.assertEqual(updated_rule["status"], "draft")
        self.assertEqual(updated_rule["mitigation_layers"], ["prompt", "post_deterministic"])

        # Re-approve rule after spec update
        act2 = self.client.put(
            f"/api/knowledge/rules/{rule['id']}",
            json={"version": updated_rule["version"], "status": "active", "reviewer": "alice", "review_note": "复核工程规格后重新启用"},
            headers=self.headers,
        )
        self.assertEqual(act2.status_code, 200)

        # 4. Dry-run saved rule
        dr = self.client.post(f"/api/knowledge/rules/{rule['id']}/dry-run", json={}, headers=self.headers)
        self.assertEqual(dr.status_code, 200, dr.text)
        dr_data = dr.json()
        self.assertEqual(dr_data["evaluated_bad"], 1)
        self.assertEqual(dr_data["caught_errors"], 1)
        self.assertEqual(dr_data["false_positives"], 0)

        # 5. Analytics matrix
        mx = self.client.get("/api/analytics/matrix?scope=reviewed&pair=en>zh").json()
        self.assertEqual(mx["summary"]["items_reviewed"], 1)
        self.assertEqual(mx["summary"]["rules_engineered"], 1)
        self.assertEqual(mx["summary"]["rules_with_detector"], 1)
        self.assertEqual(mx["model_matrix"][0]["model"], "gpt-5-test")
        self.assertIn("样本数量", mx["honesty"])

        # 6. Engineering exports: prompt-pack (md & json), rule-spec (with dry-run), eval-pairs
        md = self.client.get("/api/knowledge/rules/export.prompt-pack?format=md&only_active=true")
        self.assertEqual(md.status_code, 200)
        self.assertIn("只输出目标语译文", md.text)
        self.assertIn("Click {btn} to save 10%.", md.text)

        js = self.client.get("/api/knowledge/rules/export.prompt-pack?format=json&only_active=true").json()
        self.assertEqual(js["format"], "te-prompt-pack")
        self.assertEqual(js["rule_count"], 1)

        spec_exp = self.client.get("/api/knowledge/rules/export.rule-spec?only_active=true&with_dry_run=true").json()
        self.assertEqual(spec_exp["format"], "te-rule-spec")
        self.assertEqual(spec_exp["summary"]["with_detector"], 1)
        self.assertEqual(spec_exp["rules"][0]["dry_run_summary"]["caught_errors"], 1)
        self.assertIn(rule["id"], spec_exp["by_layer"]["post_deterministic"])

        eval_resp = self.client.get("/api/export/eval-pairs?include_knowledge=true")
        self.assertEqual(eval_resp.status_code, 200)
        eval_lines = [json.loads(line) for line in eval_resp.text.splitlines() if line.strip()]
        self.assertEqual(len(eval_lines), 1)
        self.assertEqual(eval_lines[0]["record_source"], "knowledge")
        self.assertEqual(eval_lines[0]["bad_translation"], "Sure, here is the translation: 点击按钮保存 100%。")
        self.assertEqual(eval_lines[0]["good_translation"], "点击 {btn} 可节省 10%。")

    def test_interleaved_evaluation_rows_preserve_order_risk_and_review_on_reimport(self):
        store, knowledge = self.app.state.store, self.app.state.knowledge
        first = self._add_observed()["item"]
        reviewed = knowledge.review("knowledge_item", first["id"], first["version"], "reviewed", "甲", "核对")
        rows = [
            {"pair": "en>zh", "source": source, "hypothesis": f"输出 {i}", "domain": "medical",
             "severity": "critical" if i == 2 else "minor", "id": str(i), "taxonomy_code": "accuracy.omission"}
            for i, source in enumerate([first["source_text"], "Value 42", first["source_text"], "Value  42", first["source_text"]])
        ]
        content = "\n".join(json.dumps(row) for row in rows).encode()
        preview = knowledge.preview(content, "variants.jsonl")
        self.assertEqual(preview["summary"]["duplicates"], 4)
        result = knowledge.commit(preview["preview_id"])
        self.assertEqual((result["inserted"], result["merged"]), (1, 4))
        new, old = store.all("knowledge_item")
        self.assertEqual(new["source_text"], "Value 42")
        self.assertEqual(new["translated_text"], "输出 1")
        self.assertEqual([s["row"] for s in new["sources"]], [2, 4])
        self.assertEqual(new["version"], 2)
        self.assertTrue(new["conflicting_sources"])
        self.assertEqual(old["translated_text"], reviewed["translated_text"])
        self.assertEqual(old["reviews"], reviewed["reviews"])
        self.assertEqual(old["version"], reviewed["version"] + 3)
        self.assertEqual(old["status"], "pending")
        self.assertTrue(old["require_second_review"])
        self.assertEqual([s["external_id"] for s in old["sources"][1:]], ["0", "2", "4"])
        again = knowledge.commit(knowledge.preview(content, "renamed.jsonl")["preview_id"])
        self.assertEqual((again["inserted"], again["merged"]), (0, 5))
        self.assertEqual(store.all("knowledge_item"), [new, old])

    def test_rule_aggregation_and_matrix_use_the_same_named_models(self):
        knowledge = self.app.state.knowledge
        rows = [{"source": f"word {i}", "hypothesis": "译文", "pair": "en>zh", "entry_type": kind,
                 "model": model, "taxonomy_code": "accuracy.omission"} for i, (kind, model) in enumerate([
                     ("reported", "来源未披露"), ("observed", "N/A"), ("reconstructed", "Fictional"),
                     ("reported", "Known"), ("observed", "Known")])]
        content = "\n".join(json.dumps(row) for row in rows).encode()
        knowledge.commit(knowledge.preview(content, "models.jsonl")["preview_id"])
        matrix = self.client.get("/api/analytics/matrix").json()
        models = {row["model"]: row["total"] for row in matrix["model_matrix"]}
        self.assertEqual(models, {"Known": 2})
        rule = self.app.state.store.all("knowledge_rule")[0]
        self.assertEqual(rule["models_reported"], models)
        self.assertEqual(rule["support_total"], 5)
        self.assertEqual(self.client.get("/api/knowledge/items", params={"q": "Fictional"}).json()["total"], 1)

    def test_jsonl_evaluation_log_import_preview_and_commit(self):
        lines = [
            json.dumps({
                "pair": "en>zh",
                "model": "deepseek-v3-test",
                "domain": "legal",
                "source": "The licensee shall not sublicense the software.",
                "hypothesis": "被许可人可以转许可该软件。",
                "reference": "被许可人不得转许可该软件。",
                "error_type": "准确性",
                "taxonomy_code": "accuracy.negation_logic",
                "reason": "漏译否定词 not，导致法律义务完全反转。",
            }, ensure_ascii=False),
            json.dumps({"source": "missing translation only"}, ensure_ascii=False),
        ]
        b64 = base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")).decode("ascii")
        prev = self.client.post(
            "/api/knowledge/import/preview",
            json={"filename": "wmt_eval.jsonl", "content_base64": b64},
            headers=self.headers,
        )
        self.assertEqual(prev.status_code, 200, prev.text)
        pdata = prev.json()
        self.assertEqual(pdata["summary"]["valid"], 1)
        self.assertEqual(pdata["summary"]["invalid"], 1)
        self.assertTrue(pdata["can_commit"])

        comm = self.client.post(f"/api/knowledge/import/{pdata['preview_id']}/commit", json={}, headers=self.headers)
        self.assertEqual(comm.status_code, 200, comm.text)
        self.assertEqual(comm.json()["inserted"], 1)

        items = self.client.get("/api/knowledge/items?entry_type=observed").json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["taxonomy_code"], "accuracy.negation_logic")
        self.assertEqual(items[0]["model_reported"], "deepseek-v3-test")
        self.assertEqual(items[0]["status"], "pending")

    def test_observation_retry_preserves_approval_and_high_risk_variant_requires_second_signature(self):
        knowledge = self.app.state.knowledge
        item = self._add_observed()["item"]
        reviewed = knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "Alice", "核对实测")
        rule = self.app.state.store.all("knowledge_rule")[0]
        active = knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "Alice", "启用")
        self.assertEqual(self._add_observed()["item"], reviewed)
        self.assertEqual(self.app.state.store.get("knowledge_rule", rule["id"]), active)
        unchanged_spec = knowledge.update_rule_spec(rule["id"], active["version"], "Alice", "重复保存",
                                                   active["mitigation_layers"], active["prompt_guidance"], active["detector"])
        self.assertEqual(unchanged_spec, active)

        variant = dict(domain="medical", severity_original="严重", source_title="第二次评测", context="另一任务",
                       model_reported="第二个模型", prevention="对照原数字", translated_text="另一个输出")
        merged = self._add_observed(**variant)["item"]
        self.assertEqual(merged["status"], "pending")
        self.assertTrue(merged["require_second_review"])
        self.assertEqual(merged["reviews"], reviewed["reviews"])
        self.assertEqual(merged["translated_text"], item["translated_text"])
        self.assertEqual({k: merged["sources"][-1][k] for k in variant}, variant)
        self.assertEqual(knowledge.query({"q": variant["context"]})["total"], 1)
        self.assertEqual(self._add_observed(**variant)["item"], merged)
        self.assertEqual(self.app.state.store.get("knowledge_rule", rule["id"])["status"], "draft")
        repeat = knowledge.review("knowledge_item", item["id"], merged["version"], "reviewed", " ALICE ", "首审确认")
        self.assertEqual(repeat["status"], "pending")
        second = knowledge.review("knowledge_item", item["id"], repeat["version"], "reviewed", "Bob", "独立复核")
        self.assertEqual(second["status"], "reviewed")

    def test_observation_annotations_are_distinct_and_survive_export(self):
        first = self._add_observed()["item"]
        reviewed = self.app.state.knowledge.review("knowledge_item", first["id"], first["version"], "reviewed", "Alice", "核对")
        changes = [{"error_spans": ["100%"]}, {"prev_context": "Before"}, {"next_context": "After"}, {"severity": "major"}]
        for index, fields in enumerate(changes, 2):
            merged = self._add_observed(**fields)["item"]
            self.assertEqual(len(merged["sources"]), index)
            self.assertEqual(self._add_observed(**fields)["item"], merged)
        exported = json.loads(self.client.get("/api/knowledge/export.jsonl").text)
        self.assertEqual(exported, merged)
        for key in ("status", "reviews", "error_spans", "prev_context", "next_context", "severity"):
            self.assertEqual(exported[key], reviewed[key])
        for variant, fields in zip(exported["sources"][1:], changes):
            self.assertEqual({key: variant[key] for key in fields}, fields)

    def test_legacy_observation_annotations_belong_only_to_primary(self):
        fields = {"error_spans": ["100%"], "prev_context": "Before", "next_context": "After", "severity": "major"}
        self._add_observed(**fields)
        legacy = self._add_observed(model_reported="second")["item"]
        for source in legacy["sources"]:
            for key in fields:
                source.pop(key, None)
        self.app.state.store.put("knowledge_item", legacy)
        self.assertEqual(self._add_observed(**fields)["item"], legacy)
        self.assertEqual(self._add_observed(model_reported="second")["item"], legacy)
        updated = self._add_observed(model_reported="second", **fields)["item"]
        self.assertEqual(len(updated["sources"]), 3)
        self.assertEqual(updated["sources"][:2], legacy["sources"])

    def test_retry_of_legacy_observation_only_uses_metadata_known_for_that_source(self):
        store = self.app.state.store
        primary = self._add_observed()["item"]
        merged = self._add_observed(translated_text="另一译法", context="另一任务")["item"]
        for source in merged["sources"]:
            for key in ("source_title", "taxonomy_code", "context", "prevention", "severity_original"):
                source.pop(key)
        store.put("knowledge_item", merged)
        self.assertEqual(self._add_observed()["item"], merged)
        current = self._add_observed(translated_text="另一译法", context=primary["context"])["item"]
        self.assertEqual(len(current["sources"]), 3)
        self.assertNotIn("context", current["sources"][1])
        self.assertEqual(self._add_observed(translated_text="另一译法", context=primary["context"])["item"], current)

    def test_failed_organization_rolls_back_import_and_preview_remains_retryable(self):
        knowledge = self.app.state.knowledge
        preview = knowledge.preview(b'{"source":"Keep dry","hypothesis":"Wet","taxonomy_code":"accuracy.omission"}', "log.jsonl")
        with patch.object(knowledge, "_build_rules", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                knowledge.commit(preview["preview_id"])
        self.assertEqual(self.app.state.store.all("knowledge_item"), [])
        self.assertFalse(self.app.state.store.get("knowledge_preview", preview["preview_id"])["committed"])
        result = knowledge.commit(preview["preview_id"])
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(knowledge.commit(preview["preview_id"]), result)
        self.assertEqual(len(self.app.state.store.all("knowledge_rule")), 1)

    def test_dry_run_domains_batch_and_custom_scope(self):
        knowledge = self.app.state.knowledge
        for domain in ("technical", "legal"):
            self._add_observed(domain=domain, source_text=f"Value 10 in {domain}")
        rules = self.app.state.store.all("knowledge_rule")
        detector = {"mode": "number_mismatch"}
        expected = {}
        for rule in rules:
            knowledge.update_rule_spec(rule["id"], rule["version"], "Alice", "对照数字", detector=detector)
            report = knowledge.dry_run_rule(rule["id"])
            self.assertEqual(report["evaluated_bad"], 1)
            self.assertEqual(report["scope"]["domain"], rule["scope"]["domain"])
            self.assertIn(rule["scope"]["domain"], report["caught_samples"][0]["source_text"])
            expected[rule["id"]] = report
        self.assertEqual(knowledge.dry_run_rule(detector=detector, pair="EN>ZH")["evaluated_bad"], 2)
        self.assertEqual(knowledge.dry_run_rule(detector=detector, only_reviewed=True)["evaluated_bad"], 0)
        with patch.object(knowledge, "_evaluation_items", wraps=knowledge._evaluation_items) as scan:
            package = self.client.get("/api/knowledge/rules/export.rule-spec?with_dry_run=true").json()
            self.assertEqual(scan.call_count, 1)
        for rule in package["rules"]:
            summary = rule["dry_run_summary"]
            self.assertEqual(summary, {k: expected[rule["id"]][k] for k in summary})
        # Older rules may omit some scope fields. A missing domain is a wildcard;
        # an explicit empty domain matches only unlabelled items.
        legacy = [{"id": str(i), "scope": scope, "detector": detector} for i, scope in
                  enumerate(({}, {"domain": "legal"}, {"pair": "EN>ZH", "domain": ""}))]
        with patch.object(knowledge, "_evaluation_items", wraps=knowledge._evaluation_items) as scan:
            summaries = knowledge.rule_dry_run_summaries(legacy)
            self.assertEqual(scan.call_count, 1)
        self.assertEqual([summaries[r["id"]]["evaluated_bad"] for r in legacy], [2, 1, 0])
        # Import preserves unparsed/multilingual language labels, including accents.
        for pair in ("ÉDITION↔ZH", "édition↔ZH"):
            self.app.state.store.put("knowledge_item", {"pair": pair, "domain": "", "entry_type": "reported",
                                      "status": "pending", "source_text": "Value 1", "translated_text": "Value 2"})
        label = "Édition↔zh"
        single = knowledge.dry_run_rule(detector=detector, pair=label)
        with_legacy = knowledge.rule_dry_run_summaries([*legacy, {"id": "accent", "scope": {"pair": label}, "detector": detector}])
        self.assertEqual(single["evaluated_bad"], 1)
        self.assertEqual(with_legacy["accent"]["evaluated_bad"], single["evaluated_bad"])

    def test_matrix_applies_origin_and_review_filters_without_inferring_model_attribution(self):
        store = self.app.state.store
        item = {"pair": "en>zh", "domain": "technical", "taxonomy_code": "accuracy.omission", "status": "reviewed"}
        with store.connect(True) as conn:
            for kind, model, changes in [
                ("observed", "Test LLM", {}), ("reported", "未知", {}), ("reported", "Named system", {}),
                ("reconstructed", "Example only", {}), ("pattern", "Research only", {}),
                ("observed", "Pending model", {"status": "pending", "domain": "other"}),
                ("reported", "", {"source_case_id": "case-mt"}),
                ("reported", "Private", {"instance_kind": "production"}),
            ]:
                store._put(conn, "knowledge_item", {**item, "entry_type": kind, "model_reported": model, **changes})
            for domain in ("technical", "other"):
                store._put(conn, "knowledge_rule", {"scope": {"pair": "en>zh", "domain": domain},
                           "taxonomy_code": "accuracy.omission", "status": "draft"})
            store._put(conn, "case", {"id": "case-mt", "status": "verified", "translation_origin": "mt"})
            store._put(conn, "case", {"status": "pending", "translation_origin": "ai"})
        path = "/api/analytics/matrix?scope=reviewed"
        reviewed = self.client.get(path).json()
        self.assertEqual({r["model"] for r in reviewed["model_matrix"]}, {"Test LLM", "Named system"})
        self.assertEqual(reviewed["summary"]["rules_total"], 1)
        self.assertEqual(sum(r["total"] for r in reviewed["origin_breakdown"]), 1)
        for origin, n in (("ai", 1), ("unknown", 4), ("mt", 1), ("human", 0)):
            scoped = self.client.get(path + "&origin=" + origin).json()
            self.assertEqual(scoped["summary"]["items_total"], n, origin)
            self.assertEqual(sum(r["total"] for r in scoped["origin_breakdown"]), int(origin == "mt"))

    def test_gap_ranking_includes_groups_below_top_25_hotspots(self):
        store = self.app.state.store
        with store.connect(True) as conn:
            for n in range(26):
                scope = {"pair": "en>zh", "domain": f"domain-{n:02}"}
                body = {**scope, "entry_type": "observed", "status": "reviewed", "taxonomy_code": "accuracy.omission"}
                store._put(conn, "knowledge_item", body)
                if n < 25:
                    store._put(conn, "knowledge_item", body)
                    store._put(conn, "knowledge_rule", {"scope": scope, "taxonomy_code": body["taxonomy_code"],
                               "status": "active", "prompt_guidance": "逐项核对"})
        matrix = self.client.get("/api/analytics/matrix").json()
        self.assertEqual(len(matrix["hotspots"]), 25)
        self.assertEqual([r["domain"] for r in matrix["rule_gaps"]], ["domain-25"])

    def test_compact_lists_keep_scope_and_detail_keeps_original_provenance(self):
        item = self._add_observed()["item"]
        full = self.client.get("/api/knowledge/items", params={"q": item["source_text"]}).json()
        brief = self.client.get("/api/knowledge/items", params={"q": item["source_text"], "compact": True}).json()
        self.assertEqual(brief["total"], full["total"])
        self.assertEqual(brief["items"][0]["id"], item["id"])
        self.assertNotIn("sources", brief["items"][0])
        self.assertEqual(self.client.get("/api/knowledge/items/" + item["id"]).json()["sources"], item["sources"])
        rules = self.client.get("/api/knowledge/rules?compact=true").json()["items"]
        self.assertNotIn("support_ids", rules[0])
        self.assertEqual(self.client.get("/api/knowledge/rules/" + rules[0]["id"]).json()["support_ids"], [item["id"]])
        self.assertEqual(self.client.get("/api/knowledge/dashboard?compact=true").json()["rules"], [])
        self.assertEqual(len(self.client.get("/api/knowledge/dashboard").json()["rules"]), 1)

    def test_eval_pairs_never_reintroduces_an_excluded_case_from_its_projection(self):
        store = self.app.state.store
        base = {"pair": "en>zh", "status": "reviewed", "entry_type": "reported",
                "source_text": "Old source", "translated_text": "Wrong", "corrected_text": "Right"}
        store.put("knowledge_item", {**base, "source_case_id": "out-of-scope-case"})
        store.put("knowledge_item", {**base, "instance_kind": "production"})
        independent = store.put("knowledge_item", {**base, "entry_type": "observed", "source_text": "Independent sample"})
        response = self.client.get("/api/export/eval-pairs?case_ids=selected-case&include_knowledge=true")
        self.assertEqual([json.loads(line)["id"] for line in response.text.splitlines()], [independent["id"]])

    def test_exported_eval_pairs_reimport_as_pending_knowledge_with_distinct_provenance(self):
        store, knowledge = self.app.state.store, self.app.state.knowledge
        original = store.put("case", {"source_lang": "en", "target_lang": "zh", "status": "verified",
            "source_text": "Keep dry", "translated_text": "保持湿润", "corrected_text": "保持干燥",
            "model_name": "", "extractor_model": "Not the translator", "error_type": "mistranslation",
            "content_type": "technical", "version": 1, "evidence": []})
        item = self._add_observed()["item"]
        knowledge.review("knowledge_item", item["id"], item["version"], "reviewed", "甲", "已核对")
        export = self.client.get("/api/export/eval-pairs?include_knowledge=true")
        self.assertEqual(export.status_code, 200)
        self.assertEqual(len(export.content.splitlines()), 2)
        preview = knowledge.preview(export.content, "eval-pairs.jsonl")
        self.assertEqual(preview["errors"], [])
        by_id = {x["external_id"]: x for x in preview["samples"]}
        for record in (original, item):
            imported = by_id[record["id"]]
            self.assertEqual(imported["status"], "pending")
            for field in ("source_text", "translated_text", "corrected_text"):
                self.assertEqual(imported[field], record[field])
        self.assertEqual(by_id[original["id"]]["entry_type"], "reported")
        self.assertEqual(by_id[original["id"]]["model_reported"], "")
        self.assertEqual(by_id[original["id"]]["taxonomy_code"], "accuracy.mistranslation")
        self.assertEqual(by_id[item["id"]]["entry_type"], "observed")
        self.assertEqual(by_id[item["id"]]["model_reported"], item["model_reported"])
        private = json.loads(export.content.splitlines()[0])
        private["instance_kind"] = " PRODUCTION "
        blocked = knowledge.preview(json.dumps(private).encode(), "private.jsonl")
        self.assertFalse(blocked["can_commit"])
        self.assertIn("脱敏", blocked["errors"][0]["message"])


if __name__ == "__main__":
    unittest.main()
