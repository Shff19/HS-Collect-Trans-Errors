"""Summary projections and bounded organization retain the prior semantics."""
import json
import sqlite3
import unittest
from collections import Counter, defaultdict
from contextlib import contextmanager
from itertools import combinations
from unittest.mock import patch

from collector.knowledge import (
    ENTRY_TYPES, KNOWLEDGE_STATUSES, RULE_STATUSES, Knowledge, digest, family,
    _jaccard_candidates, _jaccard_similarity,
)
from collector.store import Store
from collector.taxonomy import TAXONOMY, classify


class MemoryStore(Store):
    """Exercise the real record methods without user files or filesystem locks."""
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE records (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, fingerprint TEXT,
                body TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                UNIQUE(kind, fingerprint)
            );
            CREATE INDEX records_kind ON records(kind, created DESC);
            CREATE TABLE settings (key TEXT PRIMARY KEY, body TEXT NOT NULL);
        """)

    @contextmanager
    def connect(self, write=False):
        try:
            if write:
                self.connection.execute("BEGIN IMMEDIATE")
            yield self.connection
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise


def original_dashboard(knowledge):
    """The pre-optimization implementation is the independent result oracle."""
    with knowledge.store.connect() as conn:
        items = knowledge.store.all("knowledge_item", conn)
        rules = knowledge.store.all("knowledge_rule", conn)
        config = knowledge.settings(conn)
        cycles = [json.loads(r[0]) for r in conn.execute("SELECT body FROM records WHERE kind='knowledge_cycle' ORDER BY created DESC,rowid DESC LIMIT 10")]
        imports = [json.loads(r[0]) for r in conn.execute("SELECT body FROM records WHERE kind='knowledge_import' ORDER BY created DESC,rowid DESC LIMIT 10")]
    statuses = Counter(i["status"] for i in items)
    pairs = defaultdict(list)
    for item in items:
        if item["status"] != "deprecated" and item["entry_type"] != "source_note":
            pairs[item["pair"]].append(item)
    coverage = [{"pair": pair, "total": len(values), "reviewed": sum(i["status"] == "reviewed" for i in values), "target": config["pair_target"],
                 "deficit": max(0, config["pair_target"] - sum(i["status"] == "reviewed" for i in values)),
                 "pattern_families": len({(i.get("taxonomy_code"), family(i.get("source_text", ""))) for i in values})} for pair, values in sorted(pairs.items())]
    return {"counts": {"total": len(items), **{key: statuses[key] for key in KNOWLEDGE_STATUSES}, "rules": len(rules), "active_rules": sum(r["status"] == "active" for r in rules)},
            "entry_types": dict(Counter(i["entry_type"] for i in items)), "coverage": coverage, "settings": config, "taxonomy": TAXONOMY,
            "rules": sorted(rules, key=lambda r: (-r["support_total"], r["label"]))[:50], "cycles": cycles, "last_cycle": cycles[0] if cycles else None,
            "imports": imports, "unmapped": sum(i.get("unmapped", False) for i in items), "source_health": knowledge.store.all("knowledge_source_health")[:50],
            "entry_type_labels": ENTRY_TYPES, "status_labels": KNOWLEDGE_STATUSES, "rule_status_labels": RULE_STATUSES}


class KnowledgePerformanceTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.connection.close)
        self.knowledge = Knowledge(self.store)

    def item(self, **changes):
        key = changes.pop("fingerprint_key", None)
        return self.store.put("knowledge_item", {
            "pair": "en>zh", "source_lang": "en", "target_lang": "zh", "domain": "技术文档",
            "source_text": "Value 12", "translated_text": "数值 21", "corrected_text": "数值 12",
            "entry_type": "pattern", "status": "pending", "version": 1, "reviews": [],
            "classification_manual": True, "error_l1": "准确性", "error_l2": "误译",
            "sources": [{"source_url": "https://example.com/reference", "details": "IGNORE_KNOWLEDGE_PAYLOAD_" + "x" * 10000}],
            **classify("准确性", "误译"), **changes,
        }, key)

    def test_dashboard_projection_matches_original_with_null_empty_and_missing_fields(self):
        self.item(id="item-one", status="reviewed")
        self.item(id="item-two", source_text="Value 24")
        self.item(id="item-empty", source_text="", taxonomy_code="", unmapped=True)
        self.item(id="item-null", source_text=None, taxonomy_code=None)
        self.item(id="item-bool", source_text=True)
        self.item(id="item-zero", source_text=0)
        self.item(id="item-array", source_text=["A", 1])
        missing = self.item(id="item-missing", pair="en>ja")
        missing.pop("source_text")
        missing.pop("taxonomy_code")
        missing.pop("unmapped")
        self.store.put("knowledge_item", missing)
        self.item(id="item-statistical", entry_type="statistical", status="reviewed")
        self.item(id="item-note", entry_type="source_note", pair=None)
        self.item(id="item-deprecated", status="deprecated", pair=None)
        self.item(id="item-null-status", status=None, entry_type=None)
        for index in range(65):
            self.store.put("knowledge_rule", {"id": "rule-" + str(index), "label": ["", "规则", "Rule", "受众"][index % 4],
                "support_total": index % 3, "status": "active" if index % 5 == 0 else "draft",
                "created": "2026-10-01T00:00:00+00:00", "original_index": index})
            self.store.put("knowledge_source_health", {"id": "health-" + str(index), "host": "host" + str(index),
                "created": "2026-10-01T00:00:00+00:00"})
        for index in range(12):
            self.store.put("knowledge_cycle", {"id": "cycle-" + str(index), "signature": str(index)})
            self.store.put("knowledge_import", {"id": "import-" + str(index), "summary": {"accepted": index}})
        expected = original_dashboard(self.knowledge)
        actual = self.knowledge.dashboard()
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual["rules"]), 50)
        self.assertEqual(actual["counts"]["rules"], 65)
        self.assertEqual([row["id"] for row in actual["source_health"]], ["health-" + str(index) for index in range(64, 14, -1)])

    def test_dashboard_does_not_decode_full_sources_or_offscreen_rules(self):
        self.item()
        for index in range(60):
            self.store.put("knowledge_rule", {"id": "rule-" + str(index), "label": "same", "support_total": 1,
                "status": "active", "created": "2026-10-01T00:00:00+00:00", "payload": "rule payload " + str(index)})
        self.store.put("knowledge_rule", {"id": "offscreen", "label": "same", "support_total": 0,
            "status": "draft", "payload": "IGNORE_OFFSCREEN_RULE_PAYLOAD_" + "x" * 10000})
        with patch("collector.knowledge.json.loads", wraps=json.loads) as loads:
            result = self.knowledge.dashboard()
        decoded = [call.args[0] for call in loads.call_args_list]
        self.assertFalse(any("IGNORE_KNOWLEDGE_PAYLOAD_" in value for value in decoded))
        self.assertFalse(any("IGNORE_OFFSCREEN_RULE_PAYLOAD_" in value for value in decoded))
        self.assertEqual(result["counts"]["rules"], 61)
        self.assertEqual(result["counts"]["active_rules"], 60)
        self.assertEqual([row["id"] for row in result["rules"]], ["rule-" + str(index) for index in range(59, 9, -1)])

    def test_one_changed_support_only_writes_its_rule(self):
        item = self.item(id="changed-item")
        self.item(id="unchanged-item", pair="en>ja")
        self.knowledge.organize()
        before = {r["scope"]["pair"]: r for r in self.store.all("knowledge_rule")}
        item.update(version=2, corrected_text="数值十二")
        self.store.put("knowledge_item", item)
        with patch.object(self.store, "_put", wraps=self.store._put) as put:
            cycle = self.knowledge.organize()
        written_rules = [call for call in put.call_args_list if call.args[1] == "knowledge_rule"]
        self.assertEqual(len(written_rules), 1)
        self.assertEqual(cycle["draft_rules"], 2)
        self.assertEqual(cycle["changed_rules"], 1)
        after = {r["scope"]["pair"]: r for r in self.store.all("knowledge_rule")}
        self.assertEqual(after["en>ja"], before["en>ja"])
        self.assertGreater(after["en>zh"]["version"], before["en>zh"]["version"])

    def test_unrelated_review_skips_large_provenance_and_authored_rule_bodies(self):
        self.item(id="unchanged", fingerprint_key="file1")
        changed = self.item(id="changed", pair="en>fr", sources=[], fingerprint_key="file2")
        self.knowledge.organize()
        rule = next(r for r in self.store.all("knowledge_rule") if r["scope"]["pair"] == "en>zh")
        rule["prompt_guidance"] = "UNCHANGED_PROMPT_" + "y" * 2500
        saved = self.store.put("knowledge_rule", rule)
        with patch("collector.knowledge.json.loads", wraps=json.loads) as loads:
            self.knowledge.review("knowledge_item", changed["id"], 1, "reviewed", "甲", "核对", prevention="核对数值")
        decoded = [c.args[0] for c in loads.call_args_list]
        self.assertFalse(any("IGNORE_KNOWLEDGE_PAYLOAD_" in s or "UNCHANGED_PROMPT_" in s for s in decoded))
        self.assertEqual(self.store.get("knowledge_rule", saved["id"]), saved)
        updated = next(r for r in self.store.all("knowledge_rule") if r["scope"]["pair"] == "en>fr")
        self.assertEqual(updated["prevention_digest"], ["核对数值"])
        self.assertEqual(updated["support_reviewed"], 1)

    def test_legacy_model_counts_are_corrected_once_without_revoking_unchanged_approval(self):
        item = self.item(id="lesson", status="reviewed", entry_type="reconstructed", model_reported="Example")
        self.knowledge.organize()
        rule = self.store.all("knowledge_rule")[0]
        active = self.knowledge.review("knowledge_rule", rule["id"], rule["version"], "active", "甲", "核对")
        self.store.put("knowledge_rule", {**active, "models_reported": {"Example": 1}})
        previous = self.store.all("knowledge_cycle")[0]
        old_inputs = digest([[item["id"], item["version"], item["status"], item["taxonomy_code"]]])
        self.store.put("knowledge_cycle", {**previous, "signature": digest([old_inputs, TAXONOMY])})
        result = self.knowledge.organize()
        self.assertEqual(result["changed_rules"], 1)
        repaired = self.store.get("knowledge_rule", active["id"])
        self.assertEqual(repaired["models_reported"], {})
        self.assertEqual(repaired["status"], "active")
        self.assertEqual(repaired["reviews"], active["reviews"])
        self.assertEqual(repaired["support_signature"], active["support_signature"])
        self.assertTrue(self.knowledge.organize()["unchanged"])
        self.assertEqual(self.store.get("knowledge_rule", active["id"]), repaired)

    def test_stale_group_returns_with_current_support_and_keeps_review_history(self):
        item = self.item()
        self.knowledge.organize()
        rule = self.store.all("knowledge_rule")[0]
        rule.update(status="active", reviews=[{"reviewer": "审校甲", "requested_status": "active"}])
        self.store.put("knowledge_rule", rule)
        item.update(status="deprecated", version=2)
        self.store.put("knowledge_item", item)
        self.assertEqual(self.knowledge.organize()["changed_rules"], 1)
        stale = self.store.get("knowledge_rule", rule["id"])
        self.assertTrue(stale["stale"])
        item.update(status="pending", version=3)
        self.store.put("knowledge_item", item)
        self.knowledge.organize()
        returned = self.store.get("knowledge_rule", rule["id"])
        self.assertFalse(returned["stale"])
        self.assertEqual(returned["status"], "draft")
        self.assertEqual(returned["support_ids"], [item["id"]])
        self.assertEqual(returned["reviews"], rule["reviews"])

    def test_organize_reuses_item_batch_and_generates_from_refreshed_classification(self):
        item = self.item(classification_manual=False, taxonomy_code="", unmapped=True, classification_basis="旧的未映射结果")
        with patch.object(self.store, "all", wraps=self.store.all) as all_records:
            self.knowledge.organize()
        item_reads = [call for call in all_records.call_args_list if call.args[0] == "knowledge_item"]
        self.assertEqual(item_reads, [])
        saved = self.store.get("knowledge_item", item["id"])
        rule = self.store.all("knowledge_rule")[0]
        self.assertEqual(saved["taxonomy_code"], "accuracy.mistranslation")
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["sources"], item["sources"])
        self.assertEqual(saved["classification_history"][0]["classification_basis"], "旧的未映射结果")
        self.assertEqual(rule["support_ids"], [item["id"]])
        self.assertEqual(rule["examples"][0]["id"], item["id"])

    def test_automatic_not_due_check_never_requests_write_transaction(self):
        for enabled, future in ((False, None), (True, "9999-01-01T00:00:00+00:00")):
            with self.store.connect(True) as conn:
                self.knowledge._settings(conn, {"enabled": enabled, "next_run": future})
            with patch.object(self.store, "connect", wraps=self.store.connect) as connect:
                self.assertIsNone(self.knowledge.organize(automatic=True))
            self.assertTrue(connect.call_args_list)
            self.assertFalse(any(call.args and call.args[0] is True for call in connect.call_args_list))
        self.assertEqual(self.store.all("knowledge_cycle"), [])

    def test_due_precheck_rechecks_concurrent_disable_inside_transaction(self):
        self.item()
        self.knowledge.save_settings(True, 60, 100)
        original = self.knowledge.settings
        switched = False

        def settings(conn=None):
            nonlocal switched
            value = original(conn)
            if conn is None and not switched:
                switched = True
                Knowledge(self.store).save_settings(False, 60, 100)
            return value

        with patch.object(self.knowledge, "settings", side_effect=settings):
            self.assertIsNone(self.knowledge.organize(automatic=True))
        self.assertTrue(switched)
        self.assertFalse(self.knowledge.settings()["enabled"])
        self.assertEqual(self.store.all("knowledge_cycle"), [])
        self.assertEqual(self.store.all("knowledge_rule"), [])

    def test_empty_dashboard_matches_original(self):
        self.assertEqual(self.knowledge.dashboard(), original_dashboard(self.knowledge))

    def test_jaccard_candidates_preserve_all_exhaustive_matches(self):
        # All nonempty subsets, in both size orders and with exact duplicates.
        grams = [set(tokens) for size in range(1, 7) for tokens in combinations("abcdef", size)]
        grams += grams[::-1]
        for threshold in (0, 0.25, 0.5, 0.72, 1):
            with self.subTest(threshold=threshold):
                expected = {(i, j) for i, a in enumerate(grams) for j, b in enumerate(grams[:i])
                            if len(a & b) / len(a | b) >= threshold}
                actual = {(i, j) for i, candidates in _jaccard_candidates(grams, threshold)
                          for j in candidates if _jaccard_similarity(grams[i], grams[j]) >= threshold}
                self.assertEqual(actual, expected)

    def test_similarity_groups_preserve_threshold_chains_and_pair_limits(self):
        # Each end shares exactly 18/25 trigrams with the bridge, but only
        # 11/25 with the other end. The bridge is processed last (rowid DESC).
        whole = "abcdefghijklmnopqrstuvwxyz!"
        expected = {}

        def add(key, text, pair="en>zh", **fields):
            expected[key] = self.item(id=key, pair=pair, source_text=text[:-1],
                                      translated_text=text[-1:], sources=[],
                                      created="2026-12-01T00:00:00+00:00", **fields)

        add("outside-limit", whole)
        add("bridge", whole)
        add("left", whole[:20], pair="EN>ZH")
        add("right", whole[-20:])
        add("excluded", whole, status="deprecated")
        add("note", whole, entry_type="source_note")
        add("stats", whole, entry_type="statistical")
        add("blank", "   !")
        add("below", whole[:19], pair="en>ja", similar_group_id="old", similar_count=2)
        add("other", whole, pair="en>ja")
        add("short", "a中", pair="de>zh")
        add("equivalent", " A  中", pair="de>zh")

        with self.store.connect(True) as conn:
            self.knowledge._cluster_similar_items(conn, max_per_pair=3)
            changes = conn.total_changes
            self.knowledge._cluster_similar_items(conn, max_per_pair=3)
            self.assertEqual(conn.total_changes, changes)

        for members in (["bridge", "left", "right"], ["equivalent", "short"]):
            for key in members:
                expected[key].update(similar_group_id="sim-" + digest(members)[:12], similar_count=len(members))
        expected["below"].update(similar_group_id="", similar_count=0)
        self.assertEqual({row["id"]: row for row in self.store.all("knowledge_item")}, expected)

    def test_similarity_avoids_disjoint_and_already_connected_comparisons(self):
        for i in range(40):
            self.item(id=f"unique-{i}", source_text=chr(0x4e00 + i) * 5,
                      translated_text=chr(0x5000 + i) * 5, sources=[])
            self.item(id=f"copy-{i}", source_text="Keep dry", translated_text="保持湿润", sources=[])
        with patch("collector.knowledge._jaccard_similarity", wraps=_jaccard_similarity) as compare:
            self.knowledge.organize()
        self.assertLessEqual(compare.call_count, 39)
        for row in self.store.all("knowledge_item"):
            self.assertEqual(row.get("similar_count", 0), 40 if row["id"].startswith("copy-") else 0)

    def test_lead_excerpts_match_full_body_reader_through_repeated_organization(self):
        for index, (status, text) in enumerate([
            ("lead", "开头😀\n" * 1000), ("extract_error", "错误线索" * 600),
            ("collected", "已提取正文"), ("out_of_scope", "范围外正文"),
            ("error", "失败正文"), ("lead", ""), ("lead", None),
            ("lead", "before\u0000after" + "中" * 1600), ("lead", " " * 1600),
        ]):
            self.store.put("article", {"id": f"a{index}", "status": status, "text": text,
                "title": f"文章 {index}", "url": f"https://example.test/{index}",
                "content_hash": f"hash-{index}", "structured": [{"large": "x" * 50000}]})
        self.store.put("article", {"id": "missing-text", "status": "lead"})
        self.store.put("article", {"id": "missing-status", "text": "正文"})
        original = MemoryStore()
        self.addCleanup(original.connection.close)
        self.store.connection.backup(original.connection)
        reference = Knowledge(original)

        def organize(knowledge, full_body=False):
            ids = iter(f"{phase}-generated-{index}" for index in range(100))
            with patch("collector.store.uid", side_effect=lambda: next(ids)), \
                    patch("collector.store.now", return_value="2026-10-26T00:00:00+00:00"):
                if full_body:
                    # Independent pre-optimization reader; the projection must
                    # leave every downstream record and revision unchanged.
                    with patch.object(knowledge, "_lead_articles", side_effect=lambda conn: knowledge.store.all("article", conn)):
                        return knowledge.organize()
                return knowledge.organize()

        for phase in ("initial", "collected", "repeat"):
            if phase == "collected":
                for store in (self.store, original):
                    store.update_article("a0", status="collected")
                    store.update_article("a1", published_date=None)
            self.assertEqual(organize(self.knowledge), organize(reference, True))
            for kind in ("knowledge_item", "knowledge_rule", "knowledge_cycle"):
                self.assertEqual(self.store.all(kind), original.all(kind), (phase, kind))
        self.assertEqual(self.store.get("article", "a0")["text"], "开头😀\n" * 1000)

    def test_lead_sync_does_not_decode_full_article_or_structured_payload(self):
        self.store.put("article", {"id": "large", "status": "lead", "title": "Large source",
            "url": "https://example.test/large", "content_hash": "hash",
            "text": "摘录😀" * 500 + "IGNORE_FULL_BODY_" + "x" * 100000,
            "structured": [{"value": "IGNORE_STRUCTURED_" + "y" * 100000}]})
        self.store.put("article", {"id": "skipped", "status": "out_of_scope", "title": "Skipped",
            "url": "https://example.test/skipped", "content_hash": "skipped",
            "text": "IGNORE_SKIPPED_ARTICLE_" + "q" * 10000, "structured": []})
        with patch("collector.knowledge.json.loads", wraps=json.loads) as loads:
            self.knowledge.organize()
        decoded = [call.args[0] for call in loads.call_args_list]
        self.assertFalse(any("IGNORE_FULL_BODY_" in value or "IGNORE_STRUCTURED_" in value for value in decoded))
        self.assertFalse(any("IGNORE_SKIPPED_ARTICLE_" in value for value in decoded))
        self.assertEqual(self.store.all("knowledge_item")[0]["explanation"], "摘录😀" * 500)

    def test_rule_examples_keep_created_order_across_keyed_and_unkeyed_items(self):
        order = [("c", "2026-03-01T00:00:00+00:00", "c"), ("e", "2026-01-01T00:00:00+00:00", "e"),
                 ("a", "2026-05-01T00:00:00+00:00", "a"), ("d", "2026-02-01T00:00:00+00:00", "d"),
                 ("b", "2026-04-01T00:00:00+00:00", "b")]
        for identifier, created, key in order:
            self.item(id=identifier, created=created, fingerprint_key=key)
        self.item(id="mid", created="2026-03-15T00:00:00+00:00")
        self.knowledge.organize()
        rule = self.store.all("knowledge_rule")[0]
        self.assertEqual(rule["support_total"], 6)
        self.assertEqual([example["id"] for example in rule["examples"]], ["a", "b", "mid"])

    def test_repeat_organize_does_not_decode_unchanged_case_bodies(self):
        marker = "BULK_CASE_" + "z" * 2000
        case = {"id": "case-1", "status": "pending", "version": 1, "source_lang": "en", "target_lang": "zh",
                "source_text": "Keep dry", "translated_text": "保持湿润", "corrected_text": "",
                "error_type": "mistranslation", "content_type": "news", "error_analysis": "语气反了",
                "prevention": "", "evidence": [], "audit_payload": marker}
        self.store.put("case", case, "case-key")
        self.knowledge.organize()
        with patch("collector.knowledge.json.loads", wraps=json.loads) as loads:
            cycle = self.knowledge.organize()
        self.assertTrue(cycle.get("unchanged"))
        self.assertFalse(any(marker in call.args[0] for call in loads.call_args_list))
        case["version"] = 2
        case["source_text"] = "Keep it dry"
        self.store.put("case", case, "case-key")
        with patch("collector.knowledge.json.loads", wraps=json.loads) as loads:
            self.knowledge.organize()
        self.assertTrue(any(marker in call.args[0] for call in loads.call_args_list))
        saved = next(item for item in self.store.all("knowledge_item") if item.get("source_case_id") == "case-1")
        self.assertEqual(saved["source_text"], "Keep it dry")
        self.assertEqual(saved["source_case_version"], 2)


if __name__ == "__main__":
    unittest.main()
