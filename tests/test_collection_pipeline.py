"""Collection recovery and HTML evidence extraction; no live or paid requests."""
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from collector.extract import article_document, grounded_case, labelled_cases
from collector.jobs import Runner
from collector.knowledge import Knowledge
from collector.network import Cancelled, Page
from collector.schema import Plan
from collector.store import Store


URL = "https://example.com/translation-errors"
RAW = {"source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
       "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。"}
TEXT = "Keep dry\n保持湿润\n译文颠倒了含义。"
LABELLED = "原文：Keep dry\n错误译文：保持湿润\n错误原因：译文颠倒了含义。"


class LabelledEvidenceTests(unittest.TestCase):
    def test_vertical_html_table_extracts_evidence_and_explicit_attribution(self):
        fields = [("源语言", "en"), ("目标语言", "zh"), ("原文", "Keep dry"),
                  ("错译", "保持湿润"), ("错误证据", "译文颠倒了含义。"),
                  ("翻译归属", "AI / LLM"), ("出错模型", "ExampleModel"),
                  ("归属证据", "这条错译由 ExampleModel 生成。")]
        html = "<table>" + "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in fields) + "</table>"
        article = article_document(Page(URL, html.encode(), "text/html"))
        rows = labelled_cases(article["text"])
        self.assertEqual(len(rows), 1)
        case = grounded_case(rows[0], article["text"], "structured")
        self.assertEqual(case["translation_origin"], "ai")
        self.assertEqual(case["model_name"], "ExampleModel")
        self.assertEqual(case["analysis_basis"], "suggestion")
        self.assertEqual(case["status"], "pending")

    def test_empty_label_does_not_consume_next_label(self):
        self.assertEqual(labelled_cases("原文：\n错误译文：保持湿润\n错误原因：译文颠倒了含义。"), [])

    def test_blank_line_does_not_bridge_an_unrelated_paragraph(self):
        self.assertEqual(labelled_cases("原文：\n\nunrelated paragraph\n错译：保持湿润\n错误原因：译文颠倒了含义。"), [])

    def test_separate_examples_do_not_share_missing_source_or_translation(self):
        text = LABELLED + "\n原文：\nSource text:\nDo not enter\n错误原因：另一条原因。"
        rows = labelled_cases(text)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_text"], "Keep dry")

    def test_parallel_translation_without_error_evidence_is_not_a_case(self):
        self.assertEqual(labelled_cases("原文：Keep dry\n译文：保持干燥\n正确译文：保持干燥"), [])

    def test_attribution_without_quote_remains_unknown(self):
        text = LABELLED + "\n翻译归属：AI\n出错模型：ExampleModel"
        case = grounded_case(labelled_cases(text)[0], text, "structured")
        self.assertEqual(case["translation_origin"], "unknown")
        self.assertEqual(case["model_name"], "")

    def test_repeated_language_headers_belong_to_their_own_example(self):
        text = "源语言：en\n目标语言：zh\n" + LABELLED + "\n源语言：en\n目标语言：fr\n原文：Do not enter\n错译：Entrez\n错误证据：The negation was lost."
        rows = labelled_cases(text)
        self.assertEqual([(r["source_lang"], r["target_lang"], r["source_text"]) for r in rows],
                         [("en", "zh", "Keep dry"), ("en", "fr", "Do not enter")])

    def test_empty_html_fields_never_borrow_a_following_note(self):
        fields = [("原文", "Keep dry"), ("错译", "保持湿润"), ("错误证据", "译文颠倒了含义。")]
        for missing in range(3):
            for layout in ("table", "definition"):
                with self.subTest(missing=missing, layout=layout):
                    rows = []
                    for index, (label, value) in enumerate(fields):
                        value = "" if index == missing else value
                        if layout == "table":
                            rows.append(f"<tr><th>{label}</th><td><span>{value}</span></td></tr>")
                            if index == missing:
                                rows.append("<tr><th>备注</th><td>不是该字段的值</td></tr>")
                        else:
                            rows.append(f"<dt>{label}</dt><dd><span>{value}</span></dd>")
                            if index == missing:
                                rows.append("<dt>备注</dt><dd>不是该字段的值</dd>")
                    html = ("<table>" + "\n ".join(rows) + "</table>" if layout == "table"
                            else "<dl>" + "\n ".join(rows) + "</dl>")
                    document = article_document(Page(URL, html.encode(), "text/html"))
                    self.assertEqual(labelled_cases(document["text"]), [])

    def test_adjacent_paragraph_labels_still_extract_without_blank_cells(self):
        html = "<p>原文：</p><p>Keep <span>dry</span></p><p>错译：</p><p>保持湿润</p><p>错误证据：</p><p>译文颠倒了含义。</p>"
        document = article_document(Page(URL, html.encode(), "text/html"))
        rows = labelled_cases(document["text"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(grounded_case(rows[0], document["text"], "structured")["source_text"], "Keep dry")


class CollectionPipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.store.update_setting(lambda setting: {**setting, "model": "offline-test"})

    def run_plan(self, plan, get, extract=None):
        saved = self.store.save_plan(plan)
        fetcher = Mock(get=Mock(side_effect=get))
        model = extract if extract is not None else Mock(side_effect=AssertionError("unexpected model call"))
        runner = Runner(self.store, fetcher_factory=lambda *_: fetcher, model_extract=model)
        return saved, runner, model

    def execute(self, saved, runner):
        run = self.store.enqueue(saved["id"])
        runner.execute(self.store.claim_run())
        return self.store.get("run", run["id"])

    def test_horizontal_error_table_is_collected_without_model_call(self):
        html = ('<table><tr><th>Source</th><th>Incorrect translation</th><th>Error analysis</th></tr>'
                '<tr><td>Keep dry</td><td>保持湿润</td><td>译文颠倒了含义。</td></tr></table>')
        saved, runner, model = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                            lambda _: Page(URL, html.encode(), "text/html"))
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(run["counts"]["errors"], 0)
        model.assert_not_called()
        self.assertEqual(self.store.all("case")[0]["source_text"], "Keep dry")

    def test_repeat_lead_explains_revisit_setting_without_calling_model(self):
        saved, runner, model = self.run_plan(Plan(search="none", page_urls=[URL]),
                                            lambda _: Page(URL, TEXT.encode(), "text/plain"))
        self.execute(saved, runner)
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["skipped"], 1)
        self.assertTrue(any("重新处理已访问网页" in event["message"] for event in run["events"]))
        model.assert_not_called()

    def test_empty_model_result_explains_missing_evidence(self):
        saved, runner, model = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                            lambda _: Page(URL, TEXT.encode(), "text/plain"), Mock(return_value=[]))
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["llm_calls"], 1)
        self.assertEqual(run["counts"]["errors"], 0)
        article = self.store.all("article")[0]
        self.assertEqual(article["status"], "lead")
        self.assertIn("模型未找到", article["note"])

    def test_invalid_model_candidates_report_fields_separately_from_evidence(self):
        candidates = [{**RAW, "content_type": "invalid"}, {**RAW, "source_text": "invented source"}, RAW]
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                        lambda _: Page(URL, TEXT.encode(), "text/plain"), Mock(return_value=candidates))
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["new_cases"], 1)
        diagnostic = next(event["message"] for event in run["events"] if "排除无效候选" in event["message"])
        self.assertIn("字段 / 分类格式不符合要求 1 条", diagnostic)
        self.assertIn("过短 1 条", diagnostic)
        self.assertNotIn("invented source", diagnostic)

    def test_invalid_structured_data_does_not_hide_labelled_body(self):
        html = '<script id="translation-errors" type="application/json">' + json.dumps({"translation_errors": [{"bad": "field"}]}) + '</script><p>' + LABELLED.replace("\n", "</p><p>") + "</p>"
        saved, runner, model = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                            lambda _: Page(URL, html.encode(), "text/html"))
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["new_cases"], 1)
        model.assert_not_called()
        self.assertEqual(self.store.all("case")[0]["source_text"], "Keep dry")

    def test_invalid_local_fields_do_not_suppress_optional_extraction(self):
        text = "Source language: English\n" + LABELLED
        model = Mock(return_value=[RAW, {**RAW, "source_text": "invented source"}])
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                        lambda _: Page(URL, text.encode(), "text/plain"), model)
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.store.all("case")[0]["status"], "pending")

    def test_out_of_scope_local_candidate_does_not_hide_in_scope_model_candidate(self):
        local = "源语言：ja\n目标语言：fr\n" + LABELLED
        model = Mock(return_value=[RAW])
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True,
                                            language_pairs=["en>zh"], include_unknown_scope=False),
                                        lambda _: Page(URL, local.encode(), "text/plain"), model)
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(model.call_count, 1)

    def test_budget_exhausted_page_is_available_next_run_without_revisit(self):
        saved, runner, model = self.run_plan(Plan(search="none", page_urls=[URL, URL + "2"],
                                                use_llm=True, max_llm_calls=1),
                                            lambda url: Page(url, TEXT.encode(), "text/plain"), Mock(return_value=[RAW]))
        first = self.execute(saved, runner)
        self.assertEqual(first["counts"]["llm_calls"], 1)
        self.assertNotIn(URL + "2", self.store.seen_urls(saved["id"]))
        second = self.execute(saved, runner)
        self.assertEqual(second["counts"]["llm_calls"], 1)
        self.assertEqual(second["counts"]["duplicates"], 1)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(len(self.store.all("case")[0]["evidence"]), 2)
        self.assertEqual(len(self.store.all("case")), 1)
        self.assertEqual(sum(item["entry_type"] == "reported" for item in self.store.all("knowledge_item")), 1)
        self.assertTrue(Knowledge(self.store).organize()["unchanged"])

    def test_cancelled_extraction_keeps_body_retryable(self):
        model = Mock(side_effect=Cancelled())
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                        lambda _: Page(URL, TEXT.encode(), "text/plain"), model)
        first = self.execute(saved, runner)
        self.assertEqual(first["status"], "cancelled")
        self.assertEqual(self.store.all("article")[0]["text"], TEXT)
        self.assertNotIn(URL, self.store.seen_urls(saved["id"]))
        model.side_effect = None
        model.return_value = [RAW]
        second = self.execute(saved, runner)
        self.assertEqual(second["counts"]["new_cases"], 1)
        self.assertEqual(model.call_count, 2)

    def test_structured_and_labelled_duplicates_count_once(self):
        raw = {"source_text": "Keep dry", "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。"}
        html = '<script id="translation-errors" type="application/json">' + json.dumps({"translation_errors": [raw]}) + '</script><p>' + LABELLED.replace("\n", "</p><p>") + "</p>"
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL]),
                                        lambda _: Page(URL, html.encode(), "text/html"))
        run = self.execute(saved, runner)
        self.assertEqual(run["counts"]["new_cases"], 1)
        self.assertEqual(run["counts"]["duplicates"], 0)

    def test_model_duplicates_do_not_consume_the_unique_case_budget(self):
        other = {**RAW, "source_text": "Do not enter", "translated_text": "请进入"}
        duplicate = {**RAW, "source_lang": "EN", "source_text": "Keep  dry"}
        text = TEXT + "\nDo not enter\n请进入"
        model = Mock(return_value=[RAW, duplicate, other, other])
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True, max_cases=2),
                                        lambda _: Page(URL, text.encode(), "text/plain"), model)
        first = self.execute(saved, runner)
        self.assertEqual(first["counts"]["new_cases"], 2)
        self.assertEqual(first["counts"]["duplicates"], 0)
        self.assertIn(URL, self.store.seen_urls(saved["id"]))
        self.assertEqual(self.execute(saved, runner)["counts"]["llm_calls"], 0)
        self.assertEqual(model.call_count, 1)

        # A later visit still records each distinct existing case once.
        self.store.save_plan(Plan(search="none", page_urls=[URL], use_llm=True, max_cases=2, revisit=True), saved["id"])
        repeated = self.execute(saved, runner)
        self.assertEqual(repeated["counts"]["duplicates"], 2)
        self.assertEqual(self.store.query_cases({"run_id": repeated["id"]})["total"], 2)

    def test_case_limit_continues_the_same_article_across_three_runs(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}", "translated_text": f"保持湿润 {i}"} for i in range(3)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        saved, runner, model = self.run_plan(Plan(search="none", page_urls=[URL], max_cases=1), lambda _: page)
        for total in (1, 2, 3):
            run = self.execute(saved, runner)
            self.assertEqual(run["counts"]["new_cases"], 1)
            self.assertEqual(run["counts"]["duplicates"], 0)
            self.assertEqual(len(self.store.all("case")), total)
            self.assertEqual(URL in self.store.seen_urls(saved["id"]), total == 3)
            self.assertEqual(self.store.query_cases({"run_id": run["id"]})["total"], 1)
        self.assertEqual(self.execute(saved, runner)["counts"]["skipped"], 1)
        self.assertTrue(all(case["version"] == 1 for case in self.store.all("case")))
        model.assert_not_called()

    def test_a_completed_second_plan_does_not_hide_the_first_plans_partial_article(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}", "translated_text": f"保持湿润 {i}"} for i in range(3)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        first, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], max_cases=1), lambda _: page)
        self.execute(first, runner)
        second = self.store.save_plan(Plan(search="none", page_urls=[URL], max_cases=10))
        self.execute(second, runner)
        self.assertNotIn(URL, self.store.seen_urls(first["id"]))
        for _ in range(2):
            run = self.execute(first, runner)
            self.assertEqual(run["counts"]["duplicates"], 1)
        self.assertIn(URL, self.store.seen_urls(first["id"]))
        self.assertEqual(len(self.store.all("case")), 3)

    def test_shared_snapshot_uses_each_plans_own_completion_and_requested_url(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}"} for i in range(2)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        alias_a, alias_b = URL + "?via=first", URL + "?via=second"
        first, runner, _ = self.run_plan(Plan(search="none", page_urls=[alias_a]), lambda _: page)
        second = self.store.save_plan(Plan(search="none", page_urls=[alias_b], max_cases=1))
        self.assertEqual(self.execute(first, runner)["counts"]["new_cases"], 2)
        self.assertEqual(self.execute(second, runner)["counts"]["duplicates"], 1)
        self.assertEqual(self.store.seen_urls(first["id"]), {alias_a, URL})
        self.assertEqual(self.store.seen_urls(second["id"]), set())
        self.assertEqual(self.execute(first, runner)["counts"]["fetched"], 0)
        self.assertEqual(self.execute(second, runner)["counts"]["duplicates"], 1)
        self.assertEqual(self.store.seen_urls(second["id"]), {alias_b, URL})

    def test_redirect_aliases_do_not_alternate_paid_calls_across_runs(self):
        aliases = [URL + "?a", URL + "?b"]
        page = Page(URL, TEXT.encode(), "text/plain")
        plan = Plan(search="none", page_urls=aliases, use_llm=True)
        saved, runner, model = self.run_plan(plan, lambda _: page, Mock(return_value=[RAW]))
        first = self.execute(saved, runner)
        self.assertEqual(first["counts"]["fetched"], 2)
        self.assertEqual(self.store.seen_urls(saved["id"]), {URL, *aliases})
        for _ in range(3):
            self.assertEqual(self.execute(saved, runner)["counts"]["fetched"], 0)
        self.assertEqual(model.call_count, 1)
        # A new alias needs one fetch to establish the snapshot, not another extraction.
        self.store.save_plan(plan.model_copy(update={"page_urls": [*aliases, URL + "?c"]}), saved["id"])
        discovered = self.execute(saved, runner)
        self.assertEqual(discovered["counts"]["fetched"], 1)
        self.assertEqual(discovered["counts"]["duplicates"], 0)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.execute(saved, runner)["counts"]["fetched"], 0)
        # A different snapshot at the same destination still needs extraction.
        page = Page(URL, (TEXT + "\nUpdated").encode(), "text/plain")
        self.store.save_plan(plan.model_copy(update={"page_urls": [URL + "?d"]}), saved["id"])
        self.assertEqual(self.execute(saved, runner)["counts"]["duplicates"], 1)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(len(self.store.all("case")[0]["evidence"]), 2)

    def test_resume_only_skips_pairs_received_on_this_plan_and_snapshot(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}"} for i in range(2)]
        def get(url):
            data = rows if url == URL else rows[1:]
            return Page(url, json.dumps({"translation_errors": data}).encode(), "application/json")
        first, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL + "2", URL], max_cases=1), get)
        self.execute(first, runner)  # second pair, other article
        self.execute(first, runner)  # first pair, partial article
        other = self.store.save_plan(Plan(search="none", page_urls=[URL]))
        self.execute(other, runner)  # both pairs now have both the plan and the article, separately
        resumed = self.execute(first, runner)
        self.assertEqual(resumed["counts"]["duplicates"], 1)
        cases = self.store.query_cases({"run_id": resumed["id"]})["items"]
        self.assertEqual([c["source_text"] for c in cases], [rows[1]["source_text"]])
        self.assertIn(URL, self.store.seen_urls(first["id"]))

    def test_failed_case_write_does_not_advance_the_resumption_point(self):
        page = Page(URL, json.dumps({"translation_errors": [RAW]}).encode(), "application/json")
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL]), lambda _: page)
        original = self.store._put
        def fail_case(conn, kind, *args):
            if kind == "case":
                raise RuntimeError("interrupted")
            return original(conn, kind, *args)
        with patch.object(self.store, "_put", side_effect=fail_case), self.assertLogs("translation_errors.collector", level="ERROR"):
            self.assertEqual(self.execute(saved, runner)["status"], "failed")
        self.assertEqual(self.store.all("case"), [])
        self.assertNotIn(URL, self.store.seen_urls(saved["id"]))
        self.assertEqual(self.execute(saved, runner)["counts"]["new_cases"], 1)

    def test_old_partial_progress_can_resume_after_upgrade(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}"} for i in range(2)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], max_cases=1), lambda _: page)
        self.execute(saved, runner)
        progress = self.store.all("article_progress")[0]
        self.store.put("article_progress", {k: progress[k] for k in ("id", "created", "plan_id", "article_id", "incomplete")})
        resumed = self.execute(saved, runner)
        self.assertEqual(resumed["counts"]["new_cases"], 1)
        self.assertEqual(resumed["counts"]["duplicates"], 0)
        self.assertIn(URL, self.store.seen_urls(saved["id"]))

    def test_latest_partial_snapshot_overrides_older_success_until_completed(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}"} for i in range(3)]
        current = rows[:1]
        def get(url):
            return Page(url, json.dumps({"translation_errors": current}).encode(), "application/json")
        plan = Plan(search="none", page_urls=[URL], max_cases=1)
        saved, runner, _ = self.run_plan(plan, get)
        self.assertEqual(self.execute(saved, runner)["counts"]["new_cases"], 1)
        current = rows[1:]
        self.store.save_plan(plan.model_copy(update={"revisit": True}), saved["id"])
        self.assertEqual(self.execute(saved, runner)["counts"]["new_cases"], 1)
        self.store.save_plan(plan, saved["id"])
        self.assertNotIn(URL, self.store.seen_urls(saved["id"]))
        self.assertEqual(self.execute(saved, runner)["counts"]["new_cases"], 1)
        self.assertEqual(self.execute(saved, runner)["counts"]["fetched"], 0)

    def test_setup_failure_releases_plan_and_does_not_expose_private_details(self):
        plan = self.store.save_plan(Plan(search="none", page_urls=[URL]))
        runner = Runner(self.store, fetcher_factory=Mock(side_effect=RuntimeError("private context")))
        with self.assertLogs("translation_errors.collector", level="ERROR"):
            failed = self.execute(plan, runner)
        self.assertEqual(failed["status"], "failed")
        self.assertIsNotNone(failed["finished"])
        self.assertEqual(failed["counts"]["errors"], 1)
        self.assertNotIn("private context", json.dumps(failed))
        self.assertEqual(self.store.enqueue(plan["id"])["status"], "queued")

    def test_changed_model_settings_never_count_as_a_paid_call(self):
        plan, runner, model = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                           lambda _: Page(URL, TEXT.encode(), "text/plain"))
        run = self.store.enqueue(plan["id"])
        self.store.update_setting(lambda settings: {**settings, "key_env": "NEW_KEY_ENV"})
        runner.execute(self.store.claim_run())
        saved = self.store.get("run", run["id"])
        self.assertEqual(saved["counts"]["llm_calls"], 0)
        self.assertEqual(saved["counts"]["errors"], 1)
        self.assertIn("模型设置", saved["errors"][0]["message"])
        self.assertNotIn(URL, self.store.seen_urls(plan["id"]))
        model.assert_not_called()

    def test_cancel_during_last_empty_model_result_keeps_snapshot_retryable(self):
        model = Mock()
        plan, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], use_llm=True),
                                       lambda _: Page(URL, TEXT.encode(), "text/plain"), model)
        run = self.store.enqueue(plan["id"])
        def finish(*_):
            runner.request_cancel(run["id"])
            return []
        model.side_effect = finish
        runner.execute(self.store.claim_run())
        self.assertEqual(self.store.get("run", run["id"])["status"], "cancelled")
        self.assertNotIn(URL, self.store.seen_urls(plan["id"]))
        self.assertEqual(model.call_count, 1)

    def test_in_scope_variant_survives_an_earlier_out_of_scope_duplicate(self):
        human = {**RAW, "translation_origin": "human", "attribution_quote": "该译文由人工译者完成。"}
        ai = {**RAW, "translation_origin": "ai", "attribution_quote": "该译文由 AI 完成。"}
        for variants in ([human, ai], [ai, human]):
            with self.subTest(order=variants[0]["translation_origin"]):
                page = Page(URL, json.dumps({"translation_errors": variants}).encode(), "application/json")
                saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], origins=["ai"],
                                                     include_unknown_scope=False), lambda _: page)
                run = self.execute(saved, runner)
                self.assertEqual(run["counts"]["new_cases"] + run["counts"]["duplicates"], 1)
                self.assertEqual(self.store.all("case")[0]["translation_origin"], "ai")

    def test_full_revisits_still_count_duplicates_after_resuming_is_finished(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}", "translated_text": f"保持湿润 {i}"} for i in range(2)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], max_cases=1, revisit=True), lambda _: page)
        self.assertEqual(self.execute(saved, runner)["counts"]["new_cases"], 1)
        self.assertEqual(self.execute(saved, runner)["counts"]["new_cases"], 1)
        third = self.execute(saved, runner)
        self.assertEqual(third["counts"]["duplicates"], 1)
        self.assertEqual(len(self.store.all("case")), 2)

    def test_cancel_after_first_insert_resumes_without_recounting_it(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}", "translated_text": f"保持湿润 {i}"} for i in range(2)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], max_cases=1), lambda _: page)
        first = self.store.enqueue(saved["id"])
        original = self.store.ingest_case
        def cancel_after_insert(*args, **kwargs):
            result = original(*args, **kwargs)
            runner.request_cancel(first["id"])
            return result
        with patch.object(self.store, "ingest_case", side_effect=cancel_after_insert):
            runner.execute(self.store.claim_run())
        self.assertEqual(self.store.get("run", first["id"])["status"], "cancelled")
        second = self.execute(saved, runner)
        self.assertEqual(second["counts"]["new_cases"], 1)
        self.assertEqual(second["counts"]["duplicates"], 0)
        self.assertEqual(len(self.store.all("case")), 2)

    def test_changed_exclusions_finish_a_previously_partial_article(self):
        rows = [{**RAW, "source_text": f"Keep dry {i}", "translated_text": f"保持湿润 {i}"} for i in range(2)]
        page = Page(URL, json.dumps({"translation_errors": rows}).encode(), "application/json")
        saved, runner, _ = self.run_plan(Plan(search="none", page_urls=[URL], max_cases=1), lambda _: page)
        self.execute(saved, runner)
        self.store.save_plan(Plan(search="none", page_urls=[URL], exclude_keywords=["Keep dry"]), saved["id"])
        self.assertEqual(self.execute(saved, runner)["counts"]["fetched"], 1)
        self.assertIn(URL, self.store.seen_urls(saved["id"]))
        self.assertEqual(self.execute(saved, runner)["counts"]["fetched"], 0)


if __name__ == "__main__":
    unittest.main()
