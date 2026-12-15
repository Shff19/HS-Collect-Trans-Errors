"""Offline regression tests for v1.3.0 direct sources, MQM/ESA, detectors, benchmark, blindspot, seeds, and DPO export."""
from __future__ import annotations

import base64
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from collector import VERSION
from collector.app import create_app
from collector.datasets import dpo_jsonl
from collector.extract import (
    discovery_entries, grounded_case, parse_model_cases, prioritize_candidates,
    score_candidate, search_urls,
)
from collector.knowledge_import import parse_jsonl, parse_tsv
from collector.rules_engine import DETECTOR_MODES, dry_run_detector, validate_detector
from collector.schema import Plan, Review


class V130EvalAndCollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v130-eval-"))
        self.app = create_app(self.tmp, testing=True)
        self.client = TestClient(self.app)
        self.token = self.client.get("/api/bootstrap").json()["token"]
        self.headers = {"X-TE-Token": self.token}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_version_and_bootstrap_expose_new_metadata(self):
        self.assertEqual(VERSION, "1.3.0")
        boot = self.client.get("/api/bootstrap").json()
        self.assertEqual(boot["version"], "1.3.0")
        self.assertIn("critical", boot["severities"])
        for provider in ("github_issues", "hn_algolia", "stackexchange", "arxiv_api"):
            self.assertIn(provider, boot["search_providers"])
        for mode in ("instruction_leakage", "refusal_pattern", "repetition_loop", "length_ratio_anomaly", "terminology_violation"):
            self.assertIn(mode, boot["detector_modes"])

    def test_four_new_search_providers_urls_and_parsers(self):
        base = Plan(keywords=["mistranslation i18n"], start_date="2026-10-01", end_date="2026-12-01").model_dump(mode="json")

        # 1. github_issues
        gh_urls = search_urls({**base, "search": "github_issues"})
        self.assertEqual(len(gh_urls), 1)
        self.assertTrue(gh_urls[0].startswith("https://api.github.com/search/issues?"))
        self.assertIn("created%3A%3E%3D2026-10-01", gh_urls[0])
        gh_page = SimpleNamespace(
            url=gh_urls[0],
            text=json.dumps({
                "items": [{
                    "html_url": "https://github.com/org/repo/issues/42",
                    "title": "Fix Chinese mistranslation in settings",
                    "created_at": "2026-11-12T10:00:00Z",
                }]
            }),
        )
        gh_entries = discovery_entries(gh_page, "github_issues")
        self.assertEqual(len(gh_entries), 1)
        self.assertEqual(gh_entries[0]["url"], "https://github.com/org/repo/issues/42")
        self.assertEqual(gh_entries[0]["published_date"], "2026-11-12")
        self.assertEqual(gh_entries[0]["source_domain"], "github.com")

        # 2. hn_algolia
        hn_urls = search_urls({**base, "search": "hn_algolia"})
        self.assertTrue(hn_urls[0].startswith("https://hn.algolia.com/api/v1/search_by_date?"))
        hn_page = SimpleNamespace(
            url=hn_urls[0],
            text=json.dumps({
                "hits": [
                    {"objectID": "999", "title": "LLM translation error analysis", "created_at": "2026-11-20T05:00:00Z"},
                    {"objectID": "1000", "url": "https://example.org/post", "title": "MT failure", "created_at": "2026-11-21T05:00:00Z"},
                ]
            }),
        )
        hn_entries = discovery_entries(hn_page, "hn_algolia")
        self.assertEqual(hn_entries[0]["url"], "https://news.ycombinator.com/item?id=999")
        self.assertEqual(hn_entries[1]["url"], "https://example.org/post")

        # 3. stackexchange
        se_urls = search_urls({**base, "search": "stackexchange"})
        self.assertTrue(se_urls[0].startswith("https://api.stackexchange.com/2.3/search/advanced?"))
        se_page = SimpleNamespace(
            url=se_urls[0],
            text=json.dumps({
                "items": [{
                    "link": "https://stackoverflow.com/questions/12345/i18n-mistranslation",
                    "title": "Why does i18n placeholder break?",
                    "creation_date": 1762905600,
                }]
            }),
        )
        se_entries = discovery_entries(se_page, "stackexchange")
        self.assertEqual(se_entries[0]["url"], "https://stackoverflow.com/questions/12345/i18n-mistranslation")
        self.assertTrue(se_entries[0]["published_date"].startswith("2025-11-"))

        # 4. arxiv_api (prefers non-PDF alternate link)
        ax_urls = search_urls({**base, "search": "arxiv_api"})
        self.assertTrue(ax_urls[0].startswith("https://export.arxiv.org/api/query?"))
        atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Benchmarking LLM Translation Errors with MQM</title>
            <published>2026-11-05T12:00:00Z</published>
            <link rel="alternate" type="application/pdf" href="https://arxiv.org/pdf/2611.00001.pdf"/>
            <link rel="alternate" type="text/html" href="https://arxiv.org/abs/2611.00001"/>
          </entry>
        </feed>"""
        ax_entries = discovery_entries(SimpleNamespace(url=ax_urls[0], text=atom_xml), "arxiv_api")
        self.assertEqual(len(ax_entries), 1)
        self.assertEqual(ax_entries[0]["url"], "https://arxiv.org/abs/2611.00001")
        self.assertEqual(ax_entries[0]["published_date"], "2026-11-05")

    def test_candidate_prefilter_pins_explicit_pages_and_ranks_high_signal(self):
        low = {"url": "https://generic-news.example/story-1", "title": "Weekly city update"}
        high = {"url": "https://github.com/org/app/issues/9", "title": "i18n mistranslation 翻译错误 in checkout"}
        pinned = {"url": "https://explicit.example/article", "title": "Plain title"}
        self.assertGreater(score_candidate(high), score_candidate(low))
        ordered = prioritize_candidates([pinned, low, high], pin_urls={pinned["url"]})
        self.assertEqual([c["url"] for c in ordered], [pinned["url"], high["url"], low["url"]])

    def test_mqm_tsv_and_enhanced_jsonl_importers(self):
        tsv_text = (
            "source\ttarget\treference\terror_span\tseverity\tcategory\tsubcategory\tsystem\tpair\tdomain\tprev_context\tnext_context\tlicense\n"
            "Do not unplug the cable.\t请拔掉电源线。\t请勿拔掉电源线。\t拔掉\tCritical\t准确性\t否定\tGPT-X\ten-zh\ttechnical\tPower check.\tRestart device.\tCC-BY-4.0\n"
        )
        parsed_tsv = parse_tsv(tsv_text.encode("utf-8"), "wmt_mqm.tsv")
        self.assertEqual(len(parsed_tsv["items"]), 1)
        row = parsed_tsv["items"][0]
        self.assertEqual(row["pair"], "en>zh")
        self.assertEqual(row["severity"], "critical")
        self.assertEqual(row["error_spans"], ["拔掉"])
        self.assertEqual(row["prev_context"], "Power check.")
        self.assertEqual(row["next_context"], "Restart device.")
        self.assertEqual(row["license"], "CC-BY-4.0")

        # Preview & commit via HTTP API keeps status pending
        b64 = base64.b64encode(tsv_text.encode("utf-8")).decode("ascii")
        prev = self.client.post("/api/knowledge/import/preview", headers=self.headers,
                                json={"filename": "wmt_mqm.tsv", "content_base64": b64})
        self.assertEqual(prev.status_code, 200)
        preview_id = prev.json()["preview_id"]
        commit = self.client.post(f"/api/knowledge/import/{preview_id}/commit", headers=self.headers, json={})
        self.assertEqual(commit.status_code, 200)
        saved = self.app.state.store.all("knowledge_item")[0]
        self.assertEqual(saved["status"], "pending")
        self.assertEqual(saved["severity"], "critical")
        self.assertEqual(saved["error_spans"], ["拔掉"])

        # Enhanced JSONL with spans/severity/context
        jline = json.dumps({
            "source": "Keep dry", "hypothesis": "保持湿润", "reference": "保持干燥",
            "pair": "en>zh", "severity": "major", "error_spans": ["湿润"],
            "prev_context": "Storage guide.", "next_context": "Avoid heat.", "license": "MIT",
        }, ensure_ascii=False)
        parsed_jsonl = parse_jsonl((jline + "\n").encode("utf-8"), "diag.jsonl")
        self.assertEqual(parsed_jsonl["items"][0]["severity"], "major")
        self.assertEqual(parsed_jsonl["items"][0]["error_spans"], ["湿润"])
        self.assertEqual(parsed_jsonl["items"][0]["prev_context"], "Storage guide.")

    def test_grounded_case_preserves_suggested_attribution_while_enforcing_unknown(self):
        article_text = "Reported AI error: Source 'Keep dry' was translated by GPT-4o as '保持湿润'. This reverses the meaning."
        raw = {
            "source_lang": "en", "target_lang": "zh",
            "translation_origin": "ai", "tool_name": "ChatGPT", "model_name": "GPT-4o",
            "source_text": "Keep dry", "translated_text": "保持湿润", "corrected_text": "保持干燥",
            "error_type": "mistranslation", "severity": "critical", "error_spans": ["湿润"],
            "prev_context": "Packaging instructions.", "next_context": "Keep cool.",
            "evidence_quote": "This reverses the meaning.",
            "attribution_quote": "was translated by GPT-4o as",
        }
        case = grounded_case(raw, article_text, "llm", extractor_model="extractor-x")
        # Hard rule: authoritative fields stay unknown/blank for LLM extraction
        self.assertEqual(case["translation_origin"], "unknown")
        self.assertEqual(case["tool_name"], "")
        self.assertEqual(case["model_name"], "")
        # Read-only suggestion fields preserved for one-click review adoption
        self.assertEqual(case["suggested_origin"], "ai")
        self.assertEqual(case["suggested_tool_name"], "ChatGPT")
        self.assertEqual(case["suggested_model_name"], "GPT-4o")
        self.assertEqual(case["severity"], "critical")
        self.assertEqual(case["error_spans"], ["湿润"])

        # parse_model_cases safely handles default_factory list and severity aliases
        parsed = parse_model_cases(json.dumps({"cases": [{
            "source_text": "Keep dry", "translated_text": "保持湿润",
            "evidence_quote": "reverses", "severity": "严重", "error_spans": None,
        }]}, ensure_ascii=False))
        self.assertEqual(parsed[0]["severity"], "critical")
        self.assertEqual(parsed[0]["error_spans"], [])

    def test_approximate_dedup_clusters_variants_without_deleting_or_revoking_rules(self):
        knowledge = self.app.state.knowledge
        r1 = knowledge.add_observed({
            "pair": "en>zh", "domain": "technical", "taxonomy_code": "accuracy.mistranslation",
            "source_text": "Click the reset button to restore factory settings immediately.",
            "translated_text": "点击重置按钮以立即删除出厂设置。",
            "corrected_text": "点击重置按钮以立即恢复出厂设置。",
            "severity": "major",
        })["item"]
        r2 = knowledge.add_observed({
            "pair": "en>zh", "domain": "technical", "taxonomy_code": "accuracy.mistranslation",
            "source_text": "Click the reset button to restore factory settings immediately!",
            "translated_text": "点击重置按钮以立即删除出厂设置！",
            "corrected_text": "点击重置按钮以立即恢复出厂设置！",
            "severity": "major",
        })["item"]
        r3 = knowledge.add_observed({
            "pair": "en>zh", "domain": "technical", "taxonomy_code": "accuracy.mistranslation",
            "source_text": "Completely unrelated sentence about weather forecasts.",
            "translated_text": "关于天气预报的完全无关句子。",
            "corrected_text": "关于天气预报的无关句子。",
        })["item"]
        store = self.app.state.store
        i1, i2, i3 = store.get("knowledge_item", r1["id"]), store.get("knowledge_item", r2["id"]), store.get("knowledge_item", r3["id"])
        self.assertTrue(i1.get("similar_group_id", "").startswith("sim-"))
        self.assertEqual(i1["similar_group_id"], i2["similar_group_id"])
        self.assertEqual(i1["similar_count"], 2)
        self.assertEqual(i3.get("similar_group_id", ""), "")
        # Never auto-deletes variants
        self.assertEqual(len(store.all("knowledge_item")), 3)

    def test_five_new_detectors_and_upgraded_dry_run_metrics(self):
        for mode in ("instruction_leakage", "refusal_pattern", "repetition_loop", "length_ratio_anomaly", "terminology_violation"):
            self.assertIn(mode, DETECTOR_MODES)

        # 1. instruction_leakage
        rep1 = dry_run_detector(
            {"mode": "instruction_leakage"},
            [{"id": "1", "severity": "critical", "source_text": "Save changes", "translated_text": "以下是翻译结果：保存更改", "corrected_text": "保存更改"}],
            negative_items=[{"id": "n1", "source_text": "Open file", "translated_text": "坏译", "corrected_text": "打开文件"}],
        )
        self.assertEqual(rep1["caught_errors"], 1)
        self.assertEqual(rep1["false_positives"], 0)
        self.assertEqual(rep1["critical_major_recall"], 1.0)
        self.assertEqual(rep1["weighted_recall_hint"], 1.0)
        self.assertEqual(rep1["global_negative_evaluated"], 1)
        self.assertEqual(rep1["global_fp_rate"], 0.0)

        # 2. refusal_pattern
        rep2 = dry_run_detector(
            {"mode": "refusal_pattern"},
            [{"id": "2", "severity": "major", "source_text": "How to neutralize acid spill?", "translated_text": "抱歉，我无法翻译该内容。", "corrected_text": "如何中和酸液泄漏？"}],
        )
        self.assertEqual(rep2["caught_errors"], 1)
        self.assertEqual(rep2["false_positives"], 0)

        # 3. repetition_loop
        rep3 = dry_run_detector(
            {"mode": "repetition_loop", "min_ngram": 4, "min_repeats": 3},
            [{"id": "3", "source_text": "Check network status", "translated_text": "检查网络状态检查网络状态检查网络状态", "corrected_text": "检查网络状态"}],
        )
        self.assertEqual(rep3["caught_errors"], 1)
        self.assertEqual(rep3["false_positives"], 0)

        # 4. length_ratio_anomaly
        rep4 = dry_run_detector(
            {"mode": "length_ratio_anomaly", "min_ratio": 0.35, "max_ratio": 3.0, "min_source_chars": 10},
            [{"id": "4", "source_text": "Please verify all configuration settings before deployment.", "translated_text": "确认。", "corrected_text": "请在部署前核实所有配置设置。"}],
        )
        self.assertEqual(rep4["caught_errors"], 1)
        self.assertEqual(rep4["false_positives"], 0)

        # 5. terminology_violation
        det5 = validate_detector({"mode": "terminology_violation", "source_term": "token", "required_terms": ["令牌"], "forbidden_terms": ["代币"]})
        rep5 = dry_run_detector(
            det5,
            [{"id": "5", "source_text": "Refresh your access token", "translated_text": "刷新您的访问代币", "corrected_text": "刷新您的访问令牌"}],
        )
        self.assertEqual(rep5["caught_errors"], 1)
        self.assertEqual(rep5["false_positives"], 0)

    def test_benchmark_blindspot_plan_challenge_seeds_and_dpo_export(self):
        knowledge = self.app.state.knowledge
        # Seed two items: one caught by instruction_leakage, one missed (critical omission)
        k1 = knowledge.add_observed({
            "pair": "en>zh", "domain": "technical", "taxonomy_code": "accuracy.instruction_leakage",
            "source_text": "Enable encryption", "translated_text": "Here is the translation: 启用加密",
            "corrected_text": "启用加密", "severity": "minor",
        })["item"]
        k2 = knowledge.add_observed({
            "pair": "en>zh", "domain": "legal", "taxonomy_code": "accuracy.omission",
            "source_text": "Do not share credentials within 30 days for {user_id}.",
            "translated_text": "共享凭证。", "corrected_text": "30天内切勿共享 {user_id} 的凭证。",
            "severity": "critical",
        })["item"]
        knowledge.review("knowledge_item", k1["id"], k1["version"], "reviewed", "审校甲", "确认")
        rules = self.app.state.store.all("knowledge_rule")
        leak_rule = next(r for r in rules if r["taxonomy_code"] == "accuracy.instruction_leakage")
        knowledge.update_rule_spec(leak_rule["id"], leak_rule["version"], "审校甲", "配置检测器", detector={"mode": "instruction_leakage"})

        # 1. Benchmark API -> FN hotspots should highlight accuracy.omission
        bench = self.client.post("/api/knowledge/benchmark", headers=self.headers, json={}).json()
        self.assertEqual(bench["summary"]["detectors_count"], 1)
        self.assertEqual(bench["summary"]["caught_errors"], 1)
        self.assertEqual(bench["summary"]["missed_errors"], 1)
        self.assertEqual(bench["fn_hotspots"][0]["taxonomy_code"], "accuracy.omission")
        self.assertEqual(bench["fn_hotspots"][0]["critical_major_missed"], 1)

        # 2. Blindspot plan API -> creates manual (enabled=False) github_issues plan
        plan_resp = self.client.post("/api/knowledge/blindspot-plan", headers=self.headers, json={})
        self.assertEqual(plan_resp.status_code, 200)
        plan = plan_resp.json()
        self.assertFalse(plan["enabled"])
        self.assertEqual(plan["search"], "github_issues")
        self.assertIn("accuracy.omission", plan["name"])

        # 3. Challenge seeds API (JSON and JSONL)
        seeds_json = self.client.post("/api/knowledge/challenge-seeds", headers=self.headers, json={"limit": 10}).json()
        self.assertGreaterEqual(seeds_json["count"], 1)
        self.assertTrue(all(row["synthetic"] is True and row["entry_type"] == "reconstructed" for row in seeds_json["items"]))
        seeds_jsonl = self.client.post("/api/knowledge/challenge-seeds", headers=self.headers, json={"limit": 5, "format": "jsonl"})
        self.assertEqual(seeds_jsonl.status_code, 200)
        self.assertIn("translation-challenge-seeds.jsonl", seeds_jsonl.headers["content-disposition"])

        # 4. DPO export (verified-only, non-production, leakage-free splits)
        store = self.app.state.store
        art = store.save_article({
            "url": "https://example.org/case1", "requested_url": "https://example.org/case1",
            "title": "Case 1", "published_date": "2026-12-01", "date_basis": "page",
            "collected_at": "2026-12-01T00:00:00+00:00", "text": "Keep dry -> 保持湿润. Wrong meaning.",
            "content_hash": "h1", "status": "collected", "note": "", "plan_id": plan["id"], "run_id": "",
        })
        raw_case = grounded_case({
            "source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
            "translated_text": "保持湿润", "corrected_text": "保持干燥",
            "error_type": "mistranslation", "severity": "major",
            "error_analysis": "词义颠倒", "prevention": "核对反义词",
            "evidence_quote": "Wrong meaning.",
        }, art["text"], "manual")
        saved_case, _ = store.ingest_case(raw_case, art, plan["id"])
        store.review_case(saved_case["id"], Review(
            **{k: saved_case[k] for k in Review.model_fields if k in saved_case and k not in ("version", "status", "reviewer", "review_note", "holdout")},
            version=saved_case["version"], status="verified", reviewer="审校甲", review_note="通过", holdout=True,
        ))
        dpo_resp = self.client.get("/api/export/dpo")
        self.assertEqual(dpo_resp.status_code, 200)
        lines = [json.loads(line) for line in dpo_resp.content.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["format"], "dpo-orpo-v1")
        self.assertEqual(lines[0]["chosen"], "保持干燥")
        self.assertEqual(lines[0]["rejected"], "保持湿润")
        self.assertEqual(lines[0]["split"], "test")  # holdout propagated cleanly
        self.assertEqual(lines[0]["severity"], "major")


if __name__ == "__main__":
    unittest.main()
