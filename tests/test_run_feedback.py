"""Run feedback, run-to-case linkage and batch export scope; mirrors the model hub's collection UX contracts."""
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.extract import grounded_case
from collector.jobs import ERROR_LIMIT, RunContext, Runner
from collector.schema import Plan, now
from collector.store import Store

RAW = {"source_text": "Keep dry", "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。",
       "corrected_text": "保持干燥", "error_analysis": "反转否定含义", "prevention": "复核语气", "context": "包装防潮说明"}
TEXT = "Keep dry\n保持湿润\n译文颠倒了含义。"


def put_case(store, key, **fields):
    body = {"id": key, "status": "pending", "source_lang": "en", "target_lang": "zh",
            "source_text": f"src-{key}", "translated_text": "译文", "corrected_text": "",
            "error_type": "other", "region": "unknown", "content_type": "unknown",
            "translation_origin": "unknown", "tool_name": "", "model_name": "",
            "evidence_quote": "证据", "attribution_quote": "", "analysis_quote": "",
            "error_analysis": "", "prevention": "", "context": "", "reviewer": "", "review_note": "",
            "holdout": False, "evidence": [], "plan_ids": [], "version": 1,
            "analysis_basis": "suggestion", "extraction_method": "llm", "published_date": "",
            "created": now(), "collected_at": now()}
    body.update(fields)
    return store.put("case", body, key=key)


class RunErrorListTests(unittest.TestCase):
    def test_failures_are_counted_and_listed_bounded(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(temp.name)
        plan = store.save_plan(Plan(name="t", search="none",
                                    page_urls=[f"https://example.com/p{i}" for i in range(ERROR_LIMIT + 5)],
                                    max_pages=200))
        store.enqueue(plan["id"])
        run = store.claim_run()
        fetcher = Mock(get=Mock(side_effect=ValueError("来源不可读")))
        Runner(store, fetcher_factory=lambda *_: fetcher, model_extract=Mock()).execute(run)
        saved = store.get("run", run["id"])
        self.assertEqual(saved["counts"]["errors"], ERROR_LIMIT + 5)
        # The bounded list keeps the most recent failures, like the event log.
        self.assertEqual(len(saved["errors"]), ERROR_LIMIT)
        self.assertEqual(saved["errors"][0]["message"], "来源不可读")
        self.assertEqual(saved["errors"][0]["url"], f"https://example.com/p{5}")
        self.assertEqual(saved["errors"][-1]["url"], f"https://example.com/p{ERROR_LIMIT + 4}")


class RunLinkageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app(temporary.name, testing=True)
        self.client = self.enterContext(TestClient(self.app))
        self.store = self.app.state.store

    def article(self, url, run_id, text=TEXT):
        return self.store.save_article({
            "url": url, "title": "报道", "plan_id": "plan-a", "run_id": run_id,
            "collected_at": now(), "content_hash": url, "text": text, "status": "collected", "note": "",
            "structured": [], "requested_url": url, "published_date": "", "date_basis": "unknown"})

    def test_run_filter_returns_new_and_merged_cases_for_that_run(self):
        first = self.article("https://example.com/a", "run-1")
        case1, inserted = self.store.ingest_case(grounded_case(RAW, first["text"], "manual"), first, "plan-a")
        self.assertTrue(inserted)
        # Same case merged from a later run's article keeps it visible in both runs.
        second = self.article("https://example.com/b", "run-2")
        merged, inserted = self.store.ingest_case(grounded_case(RAW, second["text"], "manual"), second, "plan-a")
        self.assertFalse(inserted)
        self.assertEqual(merged["id"], case1["id"])
        other_raw = {**RAW, "source_text": "Handle with care", "translated_text": "小心轻放", "evidence_quote": "后续独有证据。"}
        other = self.article("https://example.com/c", "run-2", text="Handle with care\n小心轻放\n后续独有证据。")
        case2, inserted = self.store.ingest_case(grounded_case(other_raw, other["text"], "manual"), other, "plan-a")
        self.assertTrue(inserted)

        run1 = self.client.get("/api/cases", params={"run_id": "run-1"}).json()
        self.assertEqual([row["id"] for row in run1["items"]], [case1["id"]])
        run2 = self.client.get("/api/cases", params={"run_id": "run-2"}).json()
        self.assertEqual(sorted(row["id"] for row in run2["items"]), sorted([case1["id"], case2["id"]]))
        self.assertEqual(self.client.get("/api/cases", params={"run_id": "missing"}).json()["total"], 0)

        articles = self.client.get("/api/articles", params={"run_id": "run-2"}).json()
        self.assertEqual(sorted(item["url"] for item in articles["items"]),
                         ["https://example.com/b", "https://example.com/c"])

    def test_revisiting_the_same_snapshot_preserves_exact_run_membership(self):
        first = self.article("https://example.com/same", "run-1")
        first_case, _ = self.store.ingest_case(grounded_case(RAW, first["text"], "manual"), first, "plan-a")
        second = self.article("https://example.com/same", "run-2")
        duplicate, inserted = self.store.ingest_case(grounded_case(RAW, second["text"], "manual"), second, "plan-a")
        self.assertFalse(inserted)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(duplicate["version"], first_case["version"])
        # A case first processed in run 2 must not leak into run 1 merely
        # because the source snapshot was already present in run 1.
        later_raw = {**RAW, "source_text": "保持湿润", "translated_text": "Keep dry"}
        later_case, _ = self.store.ingest_case(grounded_case(later_raw, second["text"], "manual"), second, "plan-a")
        for run_id, expected in (("run-1", [first_case["id"]]), ("run-2", [first_case["id"], later_case["id"]])):
            listed = self.client.get("/api/cases", params={"run_id": run_id}).json()
            self.assertEqual(sorted(row["id"] for row in listed["items"]), sorted(expected))
            articles = self.client.get("/api/articles", params={"run_id": run_id}).json()
            self.assertEqual([row["id"] for row in articles["items"]], [first["id"]])
            exported = self.client.get("/api/export/jsonl", params={"run_id": run_id}).text.splitlines()
            self.assertEqual(sorted(json.loads(row)["id"] for row in exported), sorted(expected))

    def test_legacy_last_known_membership_is_preserved_before_pointer_changes(self):
        first = self.article("https://example.com/legacy-a", "legacy-run")
        first_case, _ = self.store.ingest_case(grounded_case(RAW, first["text"], "manual"), first, "plan-a")
        second = self.article("https://example.com/legacy-b", "legacy-run")
        other_raw = {**RAW, "source_text": "保持湿润", "translated_text": "Keep dry"}
        second_case, _ = self.store.ingest_case(grounded_case(other_raw, second["text"], "manual"), second, "plan-a")
        # Represent the previous release's data without new internal metadata.
        with self.store.connect(True) as conn:
            conn.execute("UPDATE records SET kind='legacy_test_only' WHERE kind='run_result'")
        before = self.client.get("/api/cases", params={"run_id": "legacy-run"}).json()
        self.assertEqual(before["total"], 2)
        self.article(first["url"], "new-run")
        after = self.client.get("/api/cases", params={"run_id": "legacy-run"}).json()
        self.assertEqual(sorted(row["id"] for row in after["items"]), sorted([first_case["id"], second_case["id"]]))
        self.assertEqual(self.client.get("/api/articles", params={"run_id": "legacy-run"}).json()["total"], 2)
        self.assertEqual(self.client.get("/api/cases", params={"run_id": "new-run"}).json()["total"], 0)


class CaseScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app(temporary.name, testing=True)
        self.client = self.enterContext(TestClient(self.app))
        self.store = self.app.state.store
        put_case(self.store, "case1", created="2026-10-01T00:00:00+00:00", published_date="2026-01-01",
                 analysis_basis="manual", extraction_method="structured")
        put_case(self.store, "case2", created="2026-10-02T00:00:00+00:00", published_date="2026-03-01",
                 analysis_basis="suggestion", extraction_method="llm")
        put_case(self.store, "case3", created="2026-10-03T00:00:00+00:00", extraction_method="manual")

    def ids(self, **params):
        return [row["id"] for row in self.client.get("/api/cases", params=params).json()["items"]]

    def test_analysis_basis_and_extraction_method_filter(self):
        self.assertEqual(self.ids(analysis_basis="manual"), ["case1"])
        self.assertEqual(self.ids(extraction_method="llm"), ["case2"])
        self.assertEqual(self.ids(analysis_basis="manual", extraction_method="llm"), [])

    def test_sort_orders_the_list_but_not_the_export(self):
        self.assertEqual(self.ids(), ["case3", "case2", "case1"])
        self.assertEqual(self.ids(sort="published_desc"), ["case2", "case1", "case3"])
        self.assertEqual(self.ids(sort="published_asc"), ["case1", "case2", "case3"])
        exported = self.client.get("/api/export/jsonl").text.splitlines()
        self.assertEqual([json.loads(line)["id"] for line in exported], ["case3", "case2", "case1"])

    def test_case_ids_scopes_batch_export_without_changing_format(self):
        self.assertEqual(sorted(self.ids(case_ids="case1,case3")), ["case1", "case3"])
        self.assertEqual(self.client.get("/api/cases", params={"case_ids": ",,,"}).json()["total"], 0)
        rows = [json.loads(line) for line in self.client.get("/api/export/jsonl", params={"case_ids": "case2"}).text.splitlines()]
        self.assertEqual([row["id"] for row in rows], ["case2"])
        self.assertIn("source_text", rows[0])


class LogBatchTests(unittest.TestCase):
    def test_full_event_window_still_batches_routine_logs_and_flushes_errors(self):
        store = Mock()
        run = {"id": "r", "plan_id": "p", "plan_snapshot": {"revisit": True}, "counts": {"errors": 0}, "events": []}
        ctx = RunContext(store, run, None, lambda: False)
        with patch("collector.jobs.EVENT_LIMIT", 4), patch("collector.jobs.time.monotonic", return_value=1):
            for i in range(10):
                ctx.log(str(i))
            self.assertEqual(store.update_run.call_count, 3)
            ctx.fail("source unavailable")
        last = store.update_run.call_args.kwargs
        self.assertEqual([e["message"] for e in last["events"]], ["7", "8", "9", "source unavailable"])
        self.assertEqual(last["counts"]["errors"], 1)

    def test_routine_logs_flush_in_batches_and_failures_stay_visible(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(temp.name)
        plan = store.save_plan(Plan(search="none", page_urls=["https://example.com/a"]))
        run = store.enqueue(plan["id"])
        ctx = RunContext(store, run, None, lambda: False)
        with patch.object(store, "update_run", wraps=store.update_run) as update:
            for index in range(6):
                ctx.log(f"step {index}")
            self.assertLess(update.call_count, 6)
            ctx.flush_log()
        saved = store.get("run", run["id"])
        self.assertEqual([event["message"] for event in saved["events"]], [f"step {index}" for index in range(6)])
        ctx.fail("来源不可读", "https://example.com/a")
        failed = store.get("run", run["id"])
        self.assertEqual(failed["counts"]["errors"], 1)
        self.assertEqual(failed["errors"][-1]["message"], "来源不可读")
        self.assertEqual(failed["errors"][-1]["url"], "https://example.com/a")
