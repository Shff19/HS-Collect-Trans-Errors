"""Local extraction quality regressions; no files, network, or model calls."""
import json
import unittest

from collector.extract import article_document, grounded_case, labelled_cases
from collector.network import Page


URL = "https://example.com/errors"


def document(text, content_type="text/html"):
    return article_document(Page(URL, text.encode("utf-8"), content_type))


class ExtractQualityTests(unittest.TestCase):
    def test_html_source_wrapping_does_not_truncate_fields_or_evidence(self):
        article = document("<p>Source: Keep\n dry</p>"
                           "<p>Incorrect translation: 保持湿润</p>"
                           "<p>Analysis: The translation\n reverses the meaning.</p>")
        rows = labelled_cases(article["text"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_text"], "Keep dry")
        self.assertEqual(rows[0]["evidence_quote"], "The translation reverses the meaning.")
        case = grounded_case(rows[0], article["text"], "structured")
        self.assertEqual(case["translation_origin"], "unknown")
        self.assertEqual(case["analysis_basis"], "source")

    def test_inline_wrapping_keeps_all_source_words(self):
        article = document("<p>原文：Keep <em>very\n dry</em> now</p>"
                           "<p>错译：保持湿润</p><p>错误原因：译文颠倒了含义。</p>")
        self.assertEqual(labelled_cases(article["text"])[0]["source_text"], "Keep very dry now")

    def test_preformatted_labelled_text_keeps_line_boundaries(self):
        text = "原文：Keep dry\n错译：保持湿润\n错误原因：译文颠倒了含义。"
        article = document("<pre>" + text + "</pre>")
        self.assertEqual(article["text"], text)
        self.assertEqual(len(labelled_cases(article["text"])), 1)

    def test_plain_text_labelled_lines_are_unchanged(self):
        text = "原文：Keep dry\n错译：保持湿润\n错误原因：译文颠倒了含义。"
        self.assertEqual(len(labelled_cases(document(text, "text/plain")["text"])), 1)

    def test_unclosed_html_final_text_is_flushed(self):
        article = document("<p>原文：Salt &amp; pepper</p>"
                           "<p>错译：糖和胡椒</p><p>错误证据：Salt was mistranslated &")
        self.assertTrue(article["text"].endswith("Salt was mistranslated &"))
        rows = labelled_cases(article["text"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_text"], "Salt & pepper")

    def test_generic_bilingual_commentary_is_not_error_evidence(self):
        for text in (
            "Source: Hello\nTranslation: 你好\nAnalysis: A standard greeting.",
            "原文：Hello\n译文：你好\n原因分析：采用常用问候表达。",
            "Source: Hello\nTranslation: 你好\nEvidence: A dictionary example.",
        ):
            with self.subTest(text=text):
                self.assertEqual(labelled_cases(text), [])

    def test_explicit_english_error_labels_are_supported(self):
        for evidence in ("Error analysis", "Error evidence"):
            text = f"Source: Keep dry\nTranslation: 保持湿润\n{evidence}: The meaning is reversed."
            with self.subTest(evidence=evidence):
                rows = labelled_cases(text)
                self.assertEqual(len(rows), 1)
                grounded_case(rows[0], text, "structured")

    def test_error_signal_does_not_leak_to_later_bilingual_example(self):
        text = ("Source: Keep dry\nIncorrect translation: 保持湿润\nAnalysis: Meaning is reversed.\n"
                "Source: Hello\nTranslation: 你好\nAnalysis: A standard greeting.")
        rows = labelled_cases(text)
        self.assertEqual([row["source_text"] for row in rows], ["Keep dry"])

    def test_empty_error_label_does_not_certify_generic_commentary(self):
        text = ("Source: Hello\nTranslation: 你好\nError analysis:\n\n"
                "Analysis: A standard greeting.")
        self.assertEqual(labelled_cases(text), [])

    def test_split_explicit_error_labels_keep_error_signal(self):
        text = "Source\nKeep dry\nIncorrect translation\n保持湿润\nAnalysis\nMeaning is reversed."
        self.assertEqual(len(labelled_cases(text)), 1)

    def test_structured_source_keeps_evidence_and_unknown_attribution(self):
        raw = {"source_text": "Keep dry", "translated_text": "保持湿润",
               "evidence_quote": "译文颠倒了含义。", "translation_origin": "ai",
               "model_name": "UnsubstantiatedModel"}
        for content_type, body in (
            ("application/json", json.dumps({"translation_errors": [raw]})),
            ("text/html", '<script id="translation-errors" type="application/json">'
             + json.dumps({"translation_errors": [raw]}) + "</script>"),
        ):
            with self.subTest(content_type=content_type):
                article = document(body, content_type)
                case = grounded_case(article["structured"][0], article["text"], "structured")
                self.assertEqual(case["translation_origin"], "unknown")
                self.assertEqual(case["model_name"], "")
                self.assertEqual(case["status"], "pending")


if __name__ == "__main__":
    unittest.main()
