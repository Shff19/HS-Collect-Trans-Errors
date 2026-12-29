"""Extraction compatibility and evidence guards; no live or paid requests."""
import json
import unittest
from unittest.mock import MagicMock, patch

import httpx

from collector.extract import (article_document, extraction_prompt, extraction_text,
                               grounded_case, labelled_cases, model_cases, parse_model_cases)
from collector.network import Page
from collector.schema import ModelSettings


URL = "https://example.com/errors"
RAW = {"source_text": "Keep dry", "translated_text": "保持湿润", "evidence_quote": "The meaning is reversed."}
TEXT = "Keep dry\n保持湿润\nThe meaning is reversed."


def document(html):
    return article_document(Page(URL, html.encode(), "text/html"))


def table(headers, rows):
    return "<table><tr>" + "".join(f"<th>{cell}</th>" for cell in headers) + "</tr>" + "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows) + "</table>"


class LocalCompatibilityTests(unittest.TestCase):
    def test_horizontal_table_yields_separate_grounded_cases(self):
        article = document(table(["Source", "Incorrect translation", "Error analysis"], [
            ["Keep <em>dry</em>", "保持湿润", "The meaning is reversed."],
            ["Do not enter", "请进入", "The negation is missing."],
        ]))
        cases = [grounded_case(row, article["text"], "structured") for row in article["structured"]]
        self.assertEqual([case["source_text"] for case in cases], ["Keep dry", "Do not enter"])
        self.assertTrue(all(case["status"] == "pending" and case["analysis_basis"] == "source" for case in cases))
        self.assertEqual(article["text"].count("The meaning is reversed."), 1)

    def test_table_attribution_labels_use_the_same_normalization_as_vertical_fields(self):
        article = document(table(["原文", "错译", "错误证据", "翻译归属", "出错模型", "归属证据"], [
            ["Keep dry", "保持湿润", "The meaning is reversed.", "AI / LLM", "ExampleModel", "ExampleModel produced this translation."],
        ]))
        case = grounded_case(article["structured"][0], article["text"], "structured")
        self.assertEqual(case["translation_origin"], "ai")
        self.assertEqual(case["model_name"], "ExampleModel")
        self.assertEqual(case["status"], "pending")

    def test_empty_table_cells_do_not_borrow_other_rows(self):
        for missing in range(3):
            cells = ["Keep dry", "保持湿润", "The meaning is reversed."]
            cells[missing] = ""
            with self.subTest(missing=missing):
                article = document(table(["Source", "Incorrect translation", "Analysis"], [
                    cells, ["Do not enter", "请进入", "The negation is missing."],
                ]))
                self.assertEqual([row["source_text"] for row in article["structured"]], ["Do not enter"])

    def test_generic_bilingual_table_is_not_an_error_case(self):
        article = document(table(["Source", "Translation", "Analysis"], [["Hello", "你好", "A standard greeting."]]))
        self.assertEqual(article["structured"], [])
        self.assertEqual(labelled_cases(article["text"]), [])

    def test_merged_cells_are_not_guessed(self):
        article = document('<table><tr><th>Source</th><th>Incorrect translation</th><th>Analysis</th></tr>'
                           '<tr><td rowspan="2">Keep dry</td><td>保持湿润</td><td>Wrong meaning.</td></tr>'
                           '<tr><td>保持湿润</td><td>Wrong meaning.</td></tr></table>')
        self.assertEqual(article["structured"], [])

    def test_table_headers_do_not_leak_between_tables(self):
        html = table(["Source", "Incorrect translation", "Analysis"], [])
        html += "<table><tr><td>Keep dry</td><td>保持湿润</td><td>Wrong meaning.</td></tr></table>"
        self.assertEqual(document(html)["structured"], [])

    def test_markdown_labels_and_aliases_keep_verbatim_values(self):
        for original, wrong, analysis in (("**Original:**", "**Wrong translation:**", "**Error analysis:**"),
                                           ("- **原文**：", "- **误译**：", "- **错误原因**："),
                                           ("1. Source:", "2. Mistranslation:", "3. Analysis:")):
            with self.subTest(original=original):
                text = f"{original} Keep dry\n{wrong} 保持湿润\n{analysis} The meaning is reversed."
                rows = labelled_cases(text)
                self.assertEqual(len(rows), 1)
                self.assertEqual(grounded_case(rows[0], text, "structured")["source_text"], "Keep dry")

    def test_malformed_json_ld_graph_does_not_discard_visible_body(self):
        for graph in (None, 3, "invalid", {}):
            article = document('<script type="application/ld+json">' + json.dumps({"@graph": graph}) + '</script><p>Keep dry</p>')
            self.assertEqual(article["text"], "Keep dry")


class ModelCompatibilityTests(unittest.TestCase):
    def test_json_presentation_variants(self):
        payload = json.dumps({"cases": [RAW]}, ensure_ascii=False)
        variants = [payload, "```JSON\n" + payload + "\n```", "提取结果如下：\n" + payload,
                    "以下是 JSON：\n```json\n" + payload + "\n```", json.dumps([RAW]),
                    [{"type": "text", "text": payload[:20]}, {"type": "text", "text": payload[20:]}]]
        for value in variants:
            with self.subTest(value=value):
                self.assertEqual(parse_model_cases(value), [RAW])

    def test_optional_empty_defaults_and_display_names_are_normalized(self):
        raw = {**RAW, "source_lang": "", "target_lang": None, "content_type": "新闻 / 公共传播",
               "translation_origin": "", "error_type": "误译", "context": None}
        parsed = parse_model_cases(json.dumps({"cases": [raw]}))[0]
        case = grounded_case(parsed, TEXT, "llm")
        self.assertEqual(case["source_lang"], "unknown")
        self.assertEqual(case["target_lang"], "unknown")
        self.assertEqual(case["content_type"], "news")
        self.assertEqual(case["error_type"], "mistranslation")
        self.assertEqual(case["context"], "")

    def test_required_fields_and_unlocatable_quotes_are_not_repaired(self):
        for raw in ({**RAW, "source_text": None}, {**RAW, "translated_text": "invented translation"},
                    {**RAW, "evidence_quote": ""}, {**RAW, "content_type": "made-up-type"}):
            with self.subTest(raw=raw):
                parsed = parse_model_cases(json.dumps({"cases": [raw]}))[0]
                with self.assertRaises(ValueError):
                    grounded_case(parsed, TEXT, "llm")

    def test_truncated_ambiguous_or_invalid_json_is_rejected(self):
        for value in ('{"cases": [', '{"cases": [{"source_text":"x"}',
                      'Result: {"cases": []} {"cases": []}', '{"cases": null}',
                      '[1,', json.dumps({"cases": [RAW] * 13}),
                      [{"type": "image", "url": "https://example.com/"}]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_model_cases(value)

    def test_long_document_includes_late_error_with_bounded_verbatim_context(self):
        intro = "Background material. " * 3500
        text = intro + "\nSource: Keep dry\nIncorrect translation: 保持湿润\nError analysis: The meaning is reversed.\n" + "Appendix. " * 1000
        selected = extraction_text(text)
        self.assertLessEqual(len(selected), 48000)
        self.assertIn("Source: Keep dry", selected)
        self.assertIn("The meaning is reversed.", selected)
        self.assertEqual(extraction_text(TEXT), TEXT)
        prompt = extraction_prompt(text, {})
        self.assertIn('"source_lang": "unknown"', prompt[0]["content"])
        self.assertIn('"error_type": "other"', prompt[0]["content"])
        self.assertIn("Keep dry", prompt[1]["content"])

    def test_long_document_without_late_error_signals_keeps_original_prefix_budget(self):
        text = "Background material. " * 3500
        self.assertEqual(extraction_text(text), text[:48000])

    def call_model(self, body, status=200):
        response = httpx.Response(status, json=body)
        client = MagicMock()
        client.stream.return_value.__enter__.return_value = response
        with patch("collector.extract.reveal", return_value=""), patch("collector.extract.httpx.Client") as factory:
            factory.return_value.__enter__.return_value = client
            try:
                return model_cases(ModelSettings(model="offline-test").model_dump(), TEXT, {})
            finally:
                self.assertEqual(client.stream.call_count, 1)

    def test_model_transport_accepts_text_blocks(self):
        self.assertEqual(self.call_model({"choices": [{"finish_reason": "stop", "message": {
            "content": [{"type": "text", "text": json.dumps({"cases": [RAW]})}]}}]}), [RAW])

    def test_malformed_envelopes_raise_controlled_errors(self):
        for payload in ([], None, {"choices": None}, {"choices": []}, {"choices": [None]},
                        {"choices": [{"message": []}]}, {"choices": [{"message": {"content": 3}}]}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.call_model(payload)

    def test_length_and_refusal_do_not_salvage_complete_looking_json(self):
        for reason, refusal in (("length", None), ("content_filter", None), ("stop", "refused")):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                self.call_model({"choices": [{"finish_reason": reason, "message": {
                    "content": json.dumps({"cases": [RAW]}), "refusal": refusal}}]})

    def test_http_error_has_actionable_hint_without_upstream_details(self):
        with self.assertRaisesRegex(ValueError, "HTTP 400.*JSON 模式") as caught:
            self.call_model({"error": "private upstream details"}, status=400)
        self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
