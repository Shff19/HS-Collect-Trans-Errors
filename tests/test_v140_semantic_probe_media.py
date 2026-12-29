"""Offline regression tests for v1.4.0: Semantic QA track, Active Probing, and Controlled PDF/OCR Extraction."""
from __future__ import annotations

import base64
import json
import shutil
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from collector import VERSION
from collector.active_probe import compute_disagreement, run_active_probe, translate_once
from collector.app import create_app
from collector.extract import article_document
from collector.media_extract import detect_image_mime, extract_image_ocr, extract_pdf_text
from collector.network import Page
from collector.semantic_qa import (
    dual_track_evaluate, evaluate_gemba_mqm, evaluate_neural_qe,
    parse_gemba_response, validate_qe_url,
)


def _build_minimal_pdf(text_line: str, *, compress: bool = True) -> bytes:
    """Create a minimal valid single-page PDF with optional FlateDecode text stream."""
    escaped = text_line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
    stream_bytes = zlib.compress(content) if compress else content
    filter_entry = b"/Filter /FlateDecode " if compress else b""
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        b"4 0 obj << " + filter_entry + f"/Length {len(stream_bytes)} >> stream\n".encode("ascii") + stream_bytes + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


class V140SemanticProbeMediaTests(unittest.TestCase):
    def test_saved_native_connections_are_used_in_qa_probes_and_vision(self):
        import httpx
        from collector.schema import ModelSettings

        def provider(request):
            payload = json.loads(request.content)
            self.assertNotIn("authorization", request.headers)
            if request.url.path == "/v1/messages":
                self.assertEqual(request.headers["x-api-key"], "test-credential")
                self.assertIn("system", payload)
                return httpx.Response(200, json={"content": [{"type": "text", "text": '{"has_error":true}'}]})
            if request.url.path == "/openai/v1/responses":
                self.assertEqual(request.headers["api-key"], "test-credential")
                self.assertEqual(payload["input"][-1]["content"], "Keep dry")
                return httpx.Response(200, json={"output_text": "保持干燥。", "status": "completed"})
            self.assertEqual(request.url.path, "/v1beta/models/vision:generateContent")
            self.assertEqual(request.headers["x-goog-api-key"], "test-credential")
            image = payload["contents"][0]["parts"][1]["inlineData"]
            self.assertEqual(image["mimeType"], "image/png")
            self.assertEqual(base64.b64decode(image["data"]), _TINY_PNG)
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Keep dry"}]}}]})

        client = httpx.Client
        settings = {"model": "vision", "key_env": "HS_TEST_EXTRACT_KEY"}
        with patch.dict("os.environ", HS_TEST_EXTRACT_KEY="test-credential"), patch(
            "httpx.Client", lambda **kw: client(transport=httpx.MockTransport(provider), **kw)
        ):
            settings["base_url"] = "https://relay.example/v1/messages"
            qa = evaluate_gemba_mqm(settings, [{"source_text": "10 days", "translated_text": "12 天"}])
            self.assertEqual(qa["flagged"], 1, qa["errors"])
            settings = ModelSettings(**{**settings, "base_url": "https://demo.openai.azure.com/openai/v1/responses"}).model_dump()
            self.assertEqual(translate_once(settings, "Keep dry", "en", "zh"), "保持干燥。")
            settings["base_url"] = "https://relay.example/v1beta/models/vision:generateContent"
            result = extract_image_ocr(_TINY_PNG, mode="vision_llm", settings=settings)
            self.assertEqual(result["text"], "Keep dry")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v140-eval-"))
        self.app = create_app(self.tmp, testing=True)
        self.client = TestClient(self.app)
        self.token = self.client.get("/api/bootstrap").json()["token"]
        self.headers = {"X-TE-Token": self.token}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_version_is_140(self):
        self.assertEqual(VERSION, "1.4.0")
        self.assertEqual(self.client.get("/api/health").json()["version"], "1.4.0")

    def test_semantic_qa_gemba_neural_qe_and_dual_track(self):
        # URL validation: allows HTTPS & loopback HTTP, rejects remote plaintext HTTP
        self.assertEqual(validate_qe_url("http://127.0.0.1:8090/score"), "http://127.0.0.1:8090/score")
        self.assertEqual(validate_qe_url("https://qe.example.org/score/"), "https://qe.example.org/score")
        with self.assertRaises(ValueError):
            validate_qe_url("http://remote.example.org/score")

        # parse_gemba_response handles fenced JSON
        verdict = parse_gemba_response('```json\n{"has_error": true, "severity": "critical", "taxonomy_code": "accuracy.negation", "error_spans": ["可以"], "mqm_score": 25, "rationale": "漏译否定词"}\n```')
        self.assertTrue(verdict["has_error"])
        self.assertEqual(verdict["severity"], "critical")
        self.assertEqual(verdict["error_spans"], ["可以"])

        items = [
            {"id": "a", "pair": "en>zh", "source_text": "Do not restart the server.", "translated_text": "重启服务器。", "corrected_text": "请勿重启服务器。"},
            {"id": "b", "pair": "en>zh", "source_text": "Save 50% today", "translated_text": "今天节省 5%", "corrected_text": "今天节省 50%"},
        ]
        # Mock GEMBA-MQM catches both; deterministic number_mismatch catches only 'b' -> 'a' is semantic_only_catch!
        def fake_judge(_settings, messages):
            user_data = json.loads(messages[1]["content"])
            if "restart" in user_data["source_text"]:
                return json.dumps({"has_error": True, "severity": "critical", "taxonomy_code": "accuracy.negation", "error_spans": ["重启"], "mqm_score": 20, "rationale": "遗漏否定"})
            return json.dumps({"has_error": True, "severity": "major", "taxonomy_code": "accuracy.numbers", "error_spans": ["5%"], "mqm_score": 45, "rationale": "数字丢失零"})

        gemba = evaluate_gemba_mqm({"model": "judge-m", "base_url": "https://api.example.com/v1"}, items, max_calls=5, call_fn=fake_judge)
        self.assertEqual(gemba["evaluated"], 2)
        self.assertEqual(gemba["flagged"], 2)

        dual = dual_track_evaluate(items, detectors=[{"mode": "number_mismatch"}], semantic_results=gemba["results"])
        self.assertEqual(dual["deterministic_caught"], 1)
        self.assertEqual(dual["semantic_caught"], 2)
        self.assertEqual(dual["union_caught"], 2)
        self.assertEqual(dual["semantic_only_catches"], 1)
        self.assertEqual(dual["semantic_only_samples"][0]["id"], "a")

        # Neural QE bridge
        qe = evaluate_neural_qe(
            "http://127.0.0.1:8090/score",
            items,
            threshold=0.7,
            call_fn=lambda _url, payload: {"scores": [{"score": 0.35, "error_spans": ["重启"]}, {"score": 0.92}]},
        )
        self.assertEqual(qe["evaluated"], 2)
        self.assertEqual(qe["flagged"], 1)
        self.assertTrue(qe["results"][0]["flagged"])
        self.assertFalse(qe["results"][1]["flagged"])

    def test_active_probe_disagreement_mining_and_pending_observed_save(self):
        dis = compute_disagreement([
            {"model": "m1", "translation": "请勿在 30 天内共享 {user_id} 的密码。"},
            {"model": "m2", "translation": "请在 3 天内共享密码。"},
        ], source_text="Do not share {user_id} password within 30 days.")
        self.assertGreaterEqual(dis["disagreement_score"], 0.45)
        self.assertIn("数值/百分比分歧", dis["signals"])
        self.assertIn("占位符/标签分歧", dis["signals"])
        self.assertIn("否定极性分歧", dis["signals"])

        seeds = [{
            "seed_id": "s1", "mutation_type": "negation_flip", "pair": "en>zh",
            "domain": "security", "taxonomy_code": "accuracy.negation",
            "source_text": "Do not share {user_id} password within 30 days.",
            "reference_hint": "请勿在 30 天内共享 {user_id} 的密码。",
            "expected_trap": "否定词与占位符保留",
        }]
        targets = [{"model": "m1"}, {"model": "m2"}]
        settings = {"base_url": "https://api.example.com/v1", "model": "judge-m"}

        def fake_translate(target, _src, _sl, _tl):
            return "请勿在 30 天内共享 {user_id} 的密码。" if target["model"] == "m1" else "请在 3 天内共享密码。"

        # Preview mode does not save to DB
        preview = run_active_probe(
            self.app.state.knowledge, seeds=seeds, targets=targets, settings=settings,
            disagreement_threshold=0.45, save_observed=False, translate_fn=fake_translate,
        )
        self.assertEqual(preview["probed"], 1)
        self.assertEqual(preview["flagged"], 1)
        self.assertEqual(preview["saved_count"], 0)
        self.assertEqual(len(self.app.state.store.all("knowledge_item")), 0)

        # save_observed=True stores flagged outputs as pending observed items
        committed = run_active_probe(
            self.app.state.knowledge, seeds=seeds, targets=targets, settings=settings,
            disagreement_threshold=0.45, save_observed=True, translate_fn=fake_translate,
        )
        self.assertGreaterEqual(committed["saved_count"], 1)
        stored = self.app.state.store.all("knowledge_item")
        self.assertGreaterEqual(len(stored), 1)
        self.assertEqual(stored[0]["entry_type"], "observed")
        self.assertEqual(stored[0]["status"], "pending")

    def test_mutations_do_not_reuse_original_reference_but_custom_seeds_keep_theirs(self):
        knowledge = self.app.state.knowledge
        original = "请勿等待 30 天。"
        knowledge.add_observed({"pair": "en>zh", "source_text": "Do not wait 30 days.",
                                "translated_text": "等待 30 天。", "corrected_text": original})
        seeds = knowledge.generate_challenge_seeds()["items"]
        self.assertEqual({s["mutation_type"] for s in seeds},
                         {"number_magnitude", "negation_flip", "placeholder_boundary", "clause_modifier"})
        # A previously exported synthetic seed can still carry its base sentence's answer.
        legacy = dict(seeds[0], source_text="Do not wait 3000 days.", reference_hint=original)
        custom = {"source_text": "Wait 50 days.", "pair": "en>zh", "reference_hint": "等待 50 天。"}
        report = run_active_probe(knowledge, seeds=[*seeds, legacy, custom], max_probes=6,
                                  targets=[{"model": "test"}], settings={"base_url": "https://example.test/v1"},
                                  save_observed=True, translate_fn=lambda *_: "等待 1 天。")
        self.assertEqual(report["saved_count"], 6)
        saved = {row["source_text"]: row["corrected_text"] for row in self.app.state.store.all("knowledge_item")}
        self.assertEqual(saved[custom["source_text"]], custom["reference_hint"])
        self.assertEqual(saved["Do not wait 30 days."], original)
        for seed in [*seeds, legacy]:
            self.assertEqual(saved[seed["source_text"]], "")
        self.assertTrue(all(not seed["reference_hint"] for seed in seeds))

    def test_probe_validates_entire_budget_before_any_call_or_save(self):
        valid = {"pair": "en>zh", "source_text": "Wait 30 days."}
        for pair, size in [("unknown>unknown", 30), ("en>unknown", 30), ("", 30), ("en>zh", 4001), ("en>zh", 6000)]:
            with self.subTest(pair=pair, size=size), patch("collector.active_probe.translate_once", return_value="等待 1 天。") as send:
                response = self.client.post("/api/knowledge/active-probe", headers=self.headers, json={
                    "seeds": [valid, {"pair": pair, "source_text": "x" * size}], "save_observed": True,
                    "targets": [{"model": "test", "base_url": "https://example.test/v1"}],
                })
                self.assertEqual(response.status_code, 400)
                self.assertIn("4000" if size > 4000 else "语言对", response.json()["detail"])
                send.assert_not_called()
                self.assertEqual(self.app.state.store.all("knowledge_item"), [])

    def test_probe_valid_boundaries_send_and_store_identical_text(self):
        import httpx
        sent = []

        def provider(request):
            messages = json.loads(request.content)["messages"]
            self.assertIn("from en into zh-cn", messages[0]["content"])
            sent.append(messages[-1]["content"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "等待 1 天。"}}]})

        client = httpx.Client
        texts = ["x" * (size - 4) + " 30." for size in (3999, 4000)]
        with patch("httpx.Client", lambda **kw: client(transport=httpx.MockTransport(provider), **kw)):
            run_active_probe(self.app.state.knowledge, seeds=[{"pair": "en>zh-cn", "source_text": text} for text in texts],
                             targets=[{"model": "test"}], settings={"base_url": "https://example.test/v1"}, save_observed=True)
        self.assertEqual(sent, texts)
        self.assertCountEqual([item["source_text"] for item in self.app.state.store.all("knowledge_item")], texts)

    def test_dual_track_excludes_failed_rows_and_aligns_implicit_ids(self):
        rows = [{"source_text": "Empty"}, {"source_text": "Keep dry", "translated_text": "保持湿润"},
                {"source_text": "Keep cool", "translated_text": "保持凉爽"},
                {"source_text": "Wait 30 days", "translated_text": "等待 1 天"}]
        with patch("collector.semantic_qa._single_shot_chat", side_effect=[
            '{"has_error":true}', '{"has_error":false}', ValueError("超时")
        ]) as send:
            response = self.client.post("/api/knowledge/semantic-eval", headers=self.headers, json={"items": rows})
        self.assertEqual(send.call_count, 3)
        report = response.json()
        self.assertEqual((report["evaluated"], len(report["errors"])), (2, 1))
        dual = report["dual_track"]
        self.assertEqual((dual["evaluated"], dual["missed_both"], dual["union_recall"]), (2, 1, 0.5))
        self.assertEqual(dual["semantic_only_samples"][0]["source_text"], "Keep dry")
        empty = dual_track_evaluate(rows, detectors=[{"mode": "number_mismatch"}], semantic_results=[])
        self.assertEqual((empty["evaluated"], empty["missed_both"], empty["deterministic_only_catches"]), (0, 0, 0))
        self.assertIsNone(empty["union_recall"])

    def test_probe_judge_does_not_transfer_success_to_failed_same_name_target(self):
        with patch("collector.semantic_qa._single_shot_chat", side_effect=[ValueError("超时"), '{"has_error":true}']):
            report = run_active_probe(None, seeds=[{"source_text": "Wait 30 days", "pair": "en>zh"}],
                                      targets=[{"model": "same", "base_url": f"https://{site}.example.test/v1"}
                                               for site in ("a", "b")], settings={}, run_semantic_judge=True,
                                      translate_fn=lambda *_: "等待 1 天")
        first, second = report["results"][0]["outputs"]
        self.assertIsNone(first["semantic_verdict"])
        self.assertTrue(second["semantic_verdict"]["flagged"])
        self.assertEqual(len(report["errors"]), 1)

    def test_invalid_verdict_is_not_a_clean_translation(self):
        items = [{"source_text": "Keep dry", "translated_text": "保持湿润"}]
        result = evaluate_gemba_mqm({}, items, call_fn=lambda *_: '{}')
        self.assertEqual((result["evaluated"], len(result["errors"])), (0, 1))
        with self.assertRaises(ValueError):
            evaluate_neural_qe("http://127.0.0.1:8090/score", items, call_fn=lambda *_: {"scores": [{}]})

    def test_media_uploads_enforce_decoded_limits_without_relaxing_other_routes(self):
        mib = 1024 * 1024
        pdf = _build_minimal_pdf("Keep dry")
        for route, limit, sample in [("extract-pdf", 12, pdf), ("ocr", 8, _TINY_PNG)]:
            for size in (mib, 2 * mib, limit * mib, limit * mib + 1):
                with self.subTest(route=route, size=size), patch("collector.media_extract._run_local_ocr", return_value=("Keep dry", "mock")) as ocr:
                    padding = b" " * (size - len(sample))
                    data = sample.replace(b"startxref", padding + b"startxref") if route == "extract-pdf" else sample + padding
                    body = {"content_base64": base64.b64encode(data).decode("ascii")}
                    if route == "ocr":
                        body["mode"] = "local_ocr"
                    response = self.client.post("/api/media/" + route, headers=self.headers, json=body)
                    if size <= limit * mib:
                        self.assertEqual(response.status_code, 200, response.text[:160])
                        self.assertIn("Keep dry", response.json()["text"])
                    else:
                        self.assertEqual(response.status_code, 400)
                        self.assertIn(f"{limit} MiB", response.json()["detail"])
                        ocr.assert_not_called()
        for route in ("/api/knowledge/semantic-eval", "/api/media/ocr-extra"):
            self.assertEqual(self.client.post(route, headers=self.headers, content=b"x" * (mib + 1)).status_code, 413)
        self.assertEqual(self.client.post("/api/media/ocr", headers=self.headers, content=b"x" * (13 * mib)).status_code, 413)

    def test_controlled_pdf_and_screenshot_ocr_extraction_and_routes(self):
        # 1. Pure-stdlib FlateDecode PDF extraction & default extractor
        pdf_bytes = _build_minimal_pdf("Source: Keep dry | Mistranslation: Keep wet | Error analysis: Opposite meaning", compress=True)
        std_doc = extract_pdf_text(pdf_bytes, force_stdlib=True)
        self.assertEqual(std_doc["extractor"], "stdlib-pdf")
        self.assertIn("Keep dry", std_doc["text"])

        auto_doc = extract_pdf_text(pdf_bytes)
        self.assertIn("Keep dry", auto_doc["text"])
        self.assertIn(auto_doc["extractor"], ("pymupdf", "pdfplumber", "stdlib-pdf"))

        # article_document accepts application/pdf pages directly
        art = article_document(Page("https://arxiv.org/pdf/2612.00001.pdf", pdf_bytes, "application/pdf"))
        self.assertIn("Keep dry", art["text"])

        # Invalid PDF header rejected
        with self.assertRaises(ValueError):
            extract_pdf_text(b"not a pdf file")

        # 2. Image magic byte detection & OCR modes
        self.assertEqual(detect_image_mime(_TINY_PNG), "image/png")
        with self.assertRaises(ValueError):
            detect_image_mime(b"not an image")

        ocr_text = "原文：Keep dry\n错误译文：保持湿润\n错误原因：含义相反"
        ocr_local = extract_image_ocr(_TINY_PNG, "err.png", mode="local_ocr", local_ocr_fn=lambda _d, _m: (ocr_text, "mock-local"))
        self.assertEqual(ocr_local["extractor"], "mock-local")
        self.assertEqual(ocr_local["candidate_count"], 1)
        self.assertEqual(ocr_local["candidates"][0]["source_text"], "Keep dry")

        ocr_vis = extract_image_ocr(
            _TINY_PNG, "err.png", mode="vision_llm", settings={"model": "vision-m", "base_url": "https://api.example.com/v1"},
            vision_fn=lambda _d, _m, _s: ocr_text,
        )
        self.assertEqual(ocr_vis["extractor"], "vision-llm:vision-m")
        self.assertEqual(ocr_vis["candidate_count"], 1)

        # 3. HTTP routes: /api/media/extract-pdf, /api/media/ocr, /api/knowledge/semantic-eval, /api/knowledge/active-probe
        pdf_resp = self.client.post("/api/media/extract-pdf", headers=self.headers, json={
            "filename": "paper.pdf", "content_base64": base64.b64encode(pdf_bytes).decode("ascii"), "max_pages": 5,
        })
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertIn("Keep dry", pdf_resp.json()["text"])

        with patch("collector.media_extract._run_local_ocr", return_value=(ocr_text, "mock-winrt")):
            ocr_resp = self.client.post("/api/media/ocr", headers=self.headers, json={
                "filename": "shot.png", "content_base64": base64.b64encode(_TINY_PNG).decode("ascii"), "mode": "local_ocr",
            })
        self.assertEqual(ocr_resp.status_code, 200)
        self.assertEqual(ocr_resp.json()["candidate_count"], 1)

        with patch("collector.semantic_qa._single_shot_qe_post", return_value={"scores": [{"score": 0.2, "error_spans": ["湿润"]}]}):
            sem_resp = self.client.post("/api/knowledge/semantic-eval", headers=self.headers, json={
                "mode": "neural_qe", "qe_url": "http://127.0.0.1:8090/score", "qe_threshold": 0.7,
                "items": [{"id": "x1", "pair": "en>zh", "source_text": "Keep dry", "translated_text": "保持湿润"}],
            })
        self.assertEqual(sem_resp.status_code, 200)
        self.assertEqual(sem_resp.json()["flagged"], 1)
        self.assertEqual(sem_resp.json()["dual_track"]["semantic_only_catches"], 1)

        with patch("collector.active_probe.translate_once", side_effect=["保持干燥", "保持湿润 100%"]):
            probe_resp = self.client.post("/api/knowledge/active-probe", headers=self.headers, json={
                "seeds": [{"seed_id": "s1", "pair": "en>zh", "source_text": "Keep dry"}],
                "targets": [{"model": "m1", "base_url": "https://api.example.com/v1"}, {"model": "m2", "base_url": "https://api.example.com/v1"}],
                "disagreement_threshold": 0.3,
                "save_observed": False,
            })
        self.assertEqual(probe_resp.status_code, 200)
        self.assertEqual(probe_resp.json()["probed"], 1)
        self.assertEqual(probe_resp.json()["flagged"], 1)


if __name__ == "__main__":
    unittest.main()
