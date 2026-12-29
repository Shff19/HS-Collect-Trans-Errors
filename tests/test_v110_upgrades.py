"""Regression and feature coverage for Translation Errors v1.1.0 upgrades."""
from __future__ import annotations

import base64
import csv
import email
import gzip
import hashlib
import io
import json
import tempfile
import unittest
import zlib
from unittest.mock import patch
from urllib.robotparser import RobotFileParser

from fastapi.testclient import TestClient

from collector import VERSION
from collector.app import create_app
from collector.datasets import csv_export, safe_csv_cell
from collector.extract import feed_entries, grounded_case, markdown_table_cases
from collector.jobs import Runner
from collector.knowledge import Knowledge
from collector.knowledge_import import LIVE_HEADERS
from collector.network import FetchError, Fetcher, Page
from collector.production import strip_preview
from collector.schema import Plan, now
from collector.store import Store


def _make_knowledge_csv(rows):
    headers = [*LIVE_HEADERS, "入库版本", "状态"]
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return stream.getvalue().encode("utf-8")


class FakeHTTPResponse:
    def __init__(self, status: int, headers: dict[str, str], payload: bytes, chunk_size: int = 4096):
        self.status = status
        self._headers = list(headers.items())
        raw_hdrs = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.headers = email.message_from_string(raw_hdrs)
        self._stream = io.BytesIO(payload)
        self._chunk_size = chunk_size

    def getheaders(self):
        return self._headers

    def read1(self, limit: int = 65536) -> bytes:
        return self._stream.read(min(limit, self._chunk_size))


class V110BackendUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp_dir = temp.name
        self.store = Store(temp.name)
        self.knowledge = Knowledge(self.store)
        self.enterContext(patch.object(Fetcher, "cooldowns", {}))

    def test_health_reports_application_version(self):
        with TestClient(create_app(self.temp_dir, testing=True)) as client:
            self.assertEqual(client.get("/api/health").json()["version"], VERSION)

    def test_lead_articles_preserve_suffix_past_nul_bytes(self):
        nul = chr(0)
        suffix = "TAIL_MARKER_AFTER_NUL_" + ("x" * 200)
        full_text = "Prefix before nul" + nul + suffix
        self.store.save_article({
            "url": "https://example.com/nul-lead",
            "title": "Lead with NUL",
            "published_date": "2026-10-01",
            "collected_at": now(),
            "content_hash": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
            "text": full_text,
            "structured": [{"ignored": "payload"}],
            "plan_id": "p1",
            "status": "lead",
            "note": "待补充线索",
        })
        self.knowledge.organize()
        leads = [item for item in self.store.all("knowledge_item") if item["entry_type"] == "source_note"]
        self.assertEqual(len(leads), 1)
        self.assertIn("TAIL_MARKER_AFTER_NUL_", leads[0]["explanation"])

    def test_knowledge_query_isolates_json_keys_and_searches_source_variants(self):
        csv_bytes = _make_knowledge_csv([
            ["K1", "英语", "中文", "英→中", "准确性", "误译", "医疗临床", "Keep dry", "保持湿润", "保持干燥",
             "主记录说明", "未实测", "研究A", "https://example.com/a", "2026-10-01", "高", "严重", "类型重构", "v1", "现行"],
            ["K2", "英语", "中文", "英→中", "准确性", "漏译", "医疗临床", "Keep dry", "留湿", "保持干燥",
             "合并变体特异词_VARIANT_ONLY", "未实测", "研究B", "https://example.com/b", "2026-10-02", "高", "严重", "类型重构", "v1", "现行"],
        ])
        preview = self.knowledge.preview(csv_bytes, "merged.csv")
        self.assertEqual(preview["summary"]["invalid"], 0)
        self.knowledge.commit(preview["preview_id"])

        # JSON property names / boolean literals inside body must NEVER trigger false matches.
        for json_noise in ("status", "false", "require_second_review", "taxonomy_code", "entry_type"):
            with self.subTest(json_noise=json_noise):
                self.assertEqual(self.knowledge.query({"q": json_noise})["total"], 0)

        # Real text inside merged sources[*] is still searchable.
        variant_hit = self.knowledge.query({"q": "VARIANT_ONLY"})
        self.assertEqual(variant_hit["total"], 1)
        self.assertEqual(variant_hit["items"][0]["source_text"], "Keep dry")

        # Case-insensitive pair and substring domain matching.
        self.assertEqual(self.knowledge.query({"pair": "EN>ZH", "domain": "医疗"})["total"], 1)
        self.assertEqual(self.knowledge.query({"pair": "ja>zh"})["total"], 0)

    def test_case_language_filter_uses_bcp47_prefix_semantics(self):
        body_text = "Source: Press Cancel to abort. Wrong: 按确认取消。 Error: 按钮反义误译。 Alt: File saved. AltWrong: 文件丢失。 AltErr: 状态相反。"
        article = self.store.save_article({
            "url": "https://example.com/lang",
            "title": "Lang article",
            "published_date": "2026-10-10",
            "collected_at": now(),
            "content_hash": hashlib.sha256(body_text.encode("utf-8")).hexdigest(),
            "text": body_text,
            "structured": [],
            "plan_id": "p1",
            "status": "collected",
        })
        c_us = grounded_case(
            {
                "source_lang": "en-US",
                "target_lang": "zh-Hans",
                "source_text": "Press Cancel to abort.",
                "translated_text": "按确认取消。",
                "evidence_quote": "按钮反义误译。",
                "error_type": "mistranslation",
            },
            article["text"],
            "structured",
        )
        c_gb = grounded_case(
            {
                "source_lang": "en-GB",
                "target_lang": "zh-Hant",
                "source_text": "File saved.",
                "translated_text": "文件丢失。",
                "evidence_quote": "状态相反。",
                "error_type": "mistranslation",
            },
            article["text"],
            "structured",
        )
        self.store.ingest_case(c_us, article, "p1")
        self.store.ingest_case(c_gb, article, "p1")

        self.assertEqual(self.store.query_cases({"source_lang": "en", "target_lang": "zh"})["total"], 2)
        only_us = self.store.query_cases({"source_lang": "en-US"})
        self.assertEqual(only_us["total"], 1)
        self.assertEqual(only_us["items"][0]["source_lang"], "en-US")
        # Must not treat "e" as matching "en-US" (must match exact or "-" subtag boundary).
        self.assertEqual(self.store.query_cases({"source_lang": "e"})["total"], 0)

    def test_safe_csv_cell_neutralizes_leading_whitespace_pipes_and_control_chars(self):
        for dangerous in ("=SUM(A1:A2)", "  +CMD|' /C calc'!A0", "|pipe-inject", "\t=1+1", "\n-2+3", " @mention"):
            escaped = safe_csv_cell(dangerous)
            self.assertTrue(escaped.startswith("'"), f"Expected leading quote for {dangerous!r}, got {escaped!r}")
        self.assertEqual(safe_csv_cell("普通双语文本 100%"), "普通双语文本 100%")

        exported = csv_export([{
            "id": "c1",
            "status": "pending",
            "source_text": " |cmd",
            "translated_text": "\t=HYPERLINK(\"http://evil\")",
            "evidence": [],
        }]).decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(exported)))
        self.assertEqual(rows[0]["原文"], "' |cmd")
        self.assertTrue(rows[0]["错误译文"].startswith("'\t="))

    def test_bounded_gzip_and_deflate_decompression_and_bomb_protection(self):
        fetcher = Fetcher(0)
        policy = RobotFileParser()
        policy.parse(["User-agent: *", "Allow: /"])
        fetcher.robots["https://example.com"] = policy

        body_bytes = "原文：Do not freeze\n错译：请勿解冻\n错误原因：冷冻与解冻反义。".encode("utf-8")
        gz_payload = gzip.compress(body_bytes)
        zlib_payload = zlib.compress(body_bytes)
        raw_deflate_obj = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS)
        raw_deflate_payload = raw_deflate_obj.compress(body_bytes) + raw_deflate_obj.flush()

        for encoding, payload in (
            ("gzip", gz_payload),
            ("deflate", zlib_payload),
            ("deflate", raw_deflate_payload),
        ):
            with self.subTest(encoding=encoding, size=len(payload)):
                fake_resp = FakeHTTPResponse(200, {"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": encoding}, payload, chunk_size=7)
                with patch("collector.network.public_addresses", return_value=["93.184.215.14"]), \
                     patch("collector.network.PublicConnection.request"), \
                     patch("collector.network.PublicConnection.getresponse", return_value=fake_resp), \
                     patch("collector.network.PublicConnection.close"):
                    page = fetcher.get("https://example.com/compressed.txt")
                    self.assertEqual(page.text, body_bytes.decode("utf-8"))

        # Decompression bomb (> 64 KiB custom limit when wire payload is tiny) must abort immediately.
        bomb = gzip.compress(b"A" * (128 * 1024))
        self.assertLess(len(bomb), 1024)
        bomb_resp = FakeHTTPResponse(200, {"Content-Type": "text/plain", "Content-Encoding": "gzip"}, bomb)
        with patch("collector.network.public_addresses", return_value=["93.184.215.14"]), \
             patch("collector.network.PublicConnection.request"), \
             patch("collector.network.PublicConnection.getresponse", return_value=bomb_resp), \
             patch("collector.network.PublicConnection.close"):
            with self.assertRaisesRegex(FetchError, "大小上限"):
                fetcher._request("https://example.com/bomb", maximum=64 * 1024, delay=0)

        # Corrupted gzip and unsupported br encoding fail cleanly with readable messages.
        bad_resp = FakeHTTPResponse(200, {"Content-Type": "text/plain", "Content-Encoding": "gzip"}, b"not-a-gzip-stream")
        with patch("collector.network.public_addresses", return_value=["93.184.215.14"]), \
             patch("collector.network.PublicConnection.request"), \
             patch("collector.network.PublicConnection.getresponse", return_value=bad_resp), \
             patch("collector.network.PublicConnection.close"):
            with self.assertRaisesRegex(FetchError, "压缩数据损坏"):
                fetcher.get("https://example.com/corrupt")

        br_resp = FakeHTTPResponse(200, {"Content-Type": "text/plain", "Content-Encoding": "br"}, b"xxx")
        with patch("collector.network.public_addresses", return_value=["93.184.215.14"]), \
             patch("collector.network.PublicConnection.request"), \
             patch("collector.network.PublicConnection.getresponse", return_value=br_resp), \
             patch("collector.network.PublicConnection.close"):
            with self.assertRaisesRegex(FetchError, "不支持的压缩"):
                fetcher.get("https://example.com/brotli")

    def test_atom_alternate_link_priority_and_rss_guid_fallback(self):
        atom_xml = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Atom Post</title>
            <link rel="self" href="https://example.com/api/entry/1.xml"/>
            <link href="https://example.com/untyped-first"/>
            <link rel="alternate" type="text/html" href="https://example.com/articles/real-post"/>
            <updated>2026-10-12T08:00:00Z</updated>
          </entry>
        </feed>"""
        atom_items = feed_entries(atom_xml, "https://example.com/atom.xml")
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(atom_items[0]["url"], "https://example.com/articles/real-post")

        rss_guid_xml = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0"><channel><item>
          <title>Permalink Only</title>
          <guid isPermaLink="true">https://example.com/posts/guid-42</guid>
          <pubDate>Mon, 12 Oct 2026 10:00:00 GMT</pubDate>
        </item><item>
          <title>Non Permalink</title>
          <guid isPermaLink="false">https://example.com/not-a-link</guid>
        </item></channel></rss>"""
        rss_items = feed_entries(rss_guid_xml, "https://example.com/rss.xml")
        self.assertEqual([item["url"] for item in rss_items], ["https://example.com/posts/guid-42"])

    def test_markdown_pipe_tables_extract_grounded_cases_and_reject_plain_glossaries(self):
        md_post = """# AI 错译复盘

| 原文 | 错误译文 | 正确译文 | 错误原因 | 翻译归属 | 归属证据 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Bank of the river | 河岸银行 | 河岸 | 将多义词 bank 误译为金融机构 | AI 翻译 | 由大模型生成初稿 |
| Out of sight, out of mind | 眼瞎心疯 | 眼不见，心不烦 | 习语字面臆测幻觉 | 机器翻译 | 引擎直译输出 |

普通术语表（无错误列，不应入库）：

| 原文 | 译文 | 备注 |
| --- | --- | --- |
| Localization | 本地化 | 标准术语 |
"""
        extracted = markdown_table_cases(md_post)
        self.assertEqual(len(extracted), 2)
        self.assertEqual(extracted[0]["source_text"], "Bank of the river")
        self.assertEqual(extracted[0]["translation_origin"], "ai")
        self.assertEqual(extracted[1]["translation_origin"], "mt")

        # Verify end-to-end zero-LLM Runner pipeline ingestion on plain text / Markdown article.
        plan = self.store.save_plan(Plan(
            name="MD 免模型测试",
            search="none",
            page_urls=["https://example.com/md-review.txt"],
            use_llm=False,
            origins=["ai", "mt", "unknown"],
        ))
        run_record = self.store.enqueue(plan["id"])
        runner = Runner(self.store)
        with patch.object(Fetcher, "get", return_value=Page("https://example.com/md-review.txt", md_post.encode("utf-8"), "text/plain; charset=utf-8")):
            runner.execute(run_record)
        cases = self.store.all("case")
        self.assertEqual(len(cases), 2)
        self.assertTrue(all(c["status"] == "pending" and c["extraction_method"] == "structured" for c in cases))

    def test_production_redaction_review_and_api_endpoints(self):
        raw = (
            "客户 acme corp 与 ACME 子公司反馈：文件 C:\\Users\\harold\\Desktop\\client_drop.xlsx "
            "及 \\\\nas01\\l10n\\secret.tmx 报错，Token 为 sk-AbCdEfGhIjKlMnOpQrSt123456，"
            "联系 pm@acme.example.com 核对剂量单位。"
        )
        preview = strip_preview(raw, ["Acme", "Acme Corp"])
        self.assertNotIn("acme", preview["text"].lower())
        self.assertNotIn("harold", preview["text"].lower())
        self.assertNotIn("nas01", preview["text"].lower())
        self.assertNotIn("sk-AbCdEfGhIjKlMnOpQrSt123456", preview["text"])
        self.assertNotIn("pm@acme.example.com", preview["text"])
        # Longest-first prevents "[客户名] corp" partial residue.
        self.assertNotIn("corp", preview["text"].lower())

        with TestClient(create_app(self.temp_dir, testing=True)) as client:
            boot = client.get("/api/bootstrap").json()
            headers = {"X-TE-Token": boot["token"]}

            # Tampered preview text sent directly to commit is re-sanitized on the server.
            tampered_commit = client.post(
                "/api/production/commit",
                headers=headers,
                json={
                    "preview": {"text": "未脱敏偷渡 a@b.co 与 D:\\secret\\doc.docx 及 Acme Corp"},
                    "confirmed": True,
                    "languagePair": "EN -> ZH",
                    "names": ["Acme Corp"],
                },
            )
            self.assertEqual(tampered_commit.status_code, 200)
            saved = tampered_commit.json()
            self.assertEqual(saved["language_pair"], "en>zh")
            self.assertNotIn("a@b.co", saved["text"])
            self.assertNotIn("secret", saved["text"])
            self.assertNotIn("Acme", saved["text"])

            # Duplicate fingerprint is idempotent.
            dup = client.post(
                "/api/production/commit",
                headers=headers,
                json={
                    "preview": {"text": saved["text"]},
                    "confirmed": True,
                    "languagePair": "en>zh",
                    "names": [],
                },
            )
            self.assertEqual(dup.status_code, 200)
            self.assertEqual(dup.json()["id"], saved["id"])

            listing = client.get("/api/production").json()
            self.assertEqual(listing["counts"]["total"], 1)
            self.assertEqual(listing["counts"]["pending"], 1)

            # Optimistic review -> approved, then checklist only_approved filter.
            before_approved = client.get("/api/production/checklist?only_approved=true").json()
            self.assertEqual(before_approved["sets"][0]["rules"], [])

            reviewed = client.put(
                f"/api/production/{saved['id']}",
                headers=headers,
                json={
                    "version": 1,
                    "approval": "approved",
                    "reviewer": "Harold",
                    "review_note": "脱敏与检查口径已确认",
                    "language_pair": "en>zh",
                },
            )
            self.assertEqual(reviewed.status_code, 200)
            self.assertEqual(reviewed.json()["approval"], "approved")

            # Stale version conflict returns 409.
            stale = client.put(
                f"/api/production/{saved['id']}",
                headers=headers,
                json={"version": 1, "approval": "archived", "reviewer": "Harold", "review_note": "过期提交"},
            )
            self.assertEqual(stale.status_code, 409)

            approved_pack = client.get("/api/production/checklist?only_approved=true&language_pair=en%3Ezh").json()
            self.assertEqual(len(approved_pack["sets"][0]["rules"]), 1)
            self.assertEqual(approved_pack["sets"][0]["rules"][0]["languagePair"], "en>zh")
            self.assertFalse(approved_pack["sets"][0]["rules"][0]["enabled"])

            # Archiving excludes from checklist without deleting history.
            archived = client.put(
                f"/api/production/{saved['id']}",
                headers=headers,
                json={"version": 2, "approval": "archived", "reviewer": "Harold", "review_note": "项目结项归档"},
            )
            self.assertEqual(archived.status_code, 200)
            after_archive = client.get("/api/production/checklist").json()
            self.assertEqual(after_archive["sets"][0]["rules"], [])

    def test_knowledge_rules_exports_settings_probe_and_health_verify(self):
        csv_bytes = _make_knowledge_csv([
            ["R1", "英语", "中文", "英→中", "准确性", "数字错误", "工程技术", "Max 10 V", "最大 100 伏", "最大 10 伏",
             "数量级放大十倍", "未实测", "研究", "https://example.com/r1", "2026-10-05", "高", "严重", "类型重构", "v1", "现行"],
        ])
        with TestClient(create_app(self.temp_dir, testing=True)) as client:
            boot = client.get("/api/bootstrap").json()
            headers = {"X-TE-Token": boot["token"]}

            prev = client.post(
                "/api/knowledge/import/preview",
                headers=headers,
                json={"filename": "r1.csv", "content_base64": base64.b64encode(csv_bytes).decode("ascii")},
            ).json()
            self.assertEqual(prev["summary"]["invalid"], 0)
            client.post(f"/api/knowledge/import/{prev['preview_id']}/commit", headers=headers)

            checklist_resp = client.get("/api/knowledge/rules/export.checklist?pair=en%3Ezh")
            self.assertEqual(checklist_resp.status_code, 200)
            checklist = checklist_resp.json()
            self.assertEqual(checklist["format"], "lm-linguistic-rules")
            self.assertEqual(checklist["purpose"], "人工清单")
            self.assertFalse(checklist["sets"][0]["enabled"])
            self.assertEqual(len(checklist["sets"][0]["rules"]), 1)
            rule_entry = checklist["sets"][0]["rules"][0]
            self.assertFalse(rule_entry["enabled"])
            self.assertFalse(rule_entry["useInQA"])
            self.assertEqual(rule_entry["status"], "candidate")

            csv_resp = client.get("/api/knowledge/rules/export.csv")
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("taxonomy_code", csv_resp.content.decode("utf-8-sig"))

            jsonl_resp = client.get("/api/knowledge/rules/export.jsonl")
            self.assertEqual(jsonl_resp.status_code, 200)
            self.assertEqual(len(jsonl_resp.text.strip().splitlines()), 1)

            # Synthetic model settings probe: single call, capped tokens, zero DB mutation, no secret leak.
            captured = {}
            def fake_model(cfg, text, plan):
                captured["max_output_tokens"] = cfg["max_output_tokens"]
                return [{
                    "source_lang": "en",
                    "target_lang": "zh",
                    "source_text": "Keep dry",
                    "translated_text": "保持湿润",
                    "evidence_quote": "译文颠倒了含义。",
                    "error_type": "mistranslation",
                }]

            client.app.state.runner.model_extract = fake_model
            with patch.dict("os.environ", {"TE_PROBE_KEY": "sk-SuperSecretProbeKey123456"}):
                probe_resp = client.post(
                    "/api/settings/test",
                    headers=headers,
                    json={
                        "base_url": "https://api.openai.com/v1",
                        "model": "gpt-4.1-mini",
                        "key_env": "TE_PROBE_KEY",
                        "api_key": "",
                        "max_output_tokens": 4000,
                        "token_parameter": "max_completion_tokens",
                        "json_mode": True,
                        "clear_key": False,
                    },
                )
            self.assertEqual(probe_resp.status_code, 200)
            probe_data = probe_resp.json()
            self.assertTrue(probe_data["ok"])
            self.assertEqual(captured["max_output_tokens"], 800)
            self.assertEqual(probe_data["grounded"], 1)
            self.assertNotIn("sk-SuperSecretProbeKey123456", json.dumps(probe_data))
            self.assertEqual(client.app.state.store.all("case"), [])

            # Health verification passes on clean DB, and detects injected contract violations.
            clean_health = client.get("/api/health/verify").json()
            self.assertTrue(clean_health["ok"])
            self.assertEqual(clean_health["sqlite_integrity"], "ok")
            self.assertEqual(clean_health["anomalies"], [])

            with client.app.state.store.connect(True) as conn:
                conn.execute(
                    "INSERT INTO records(id, kind, fingerprint, created, updated, body) VALUES (?, 'case', NULL, '2026-10-01', '2026-10-01', ?)",
                    ["bad-prod-case", json.dumps({"id": "bad-prod-case", "instance_kind": "production", "evidence": []})],
                )
            flagged_health = client.get("/api/health/verify").json()
            self.assertFalse(flagged_health["ok"])
            self.assertTrue(any("生产实例混入案例表" in msg for msg in flagged_health["anomalies"]))


if __name__ == "__main__":
    unittest.main()
