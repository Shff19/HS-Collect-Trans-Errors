"""Guard, recovery, CLI and LLM-path coverage; all data lives in disposable directories."""
import contextlib
import hashlib
import io
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import run
from collector.app import create_app
from collector.extract import article_document
from collector.jobs import Runner
from collector.network import Page
from collector.schema import Plan, now


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.client = self.enterContext(TestClient(create_app(temp.name, testing=True)))
        self.token = self.client.get("/api/bootstrap").json()["token"]

    def test_cross_site_fetch_metadata_is_refused_with_security_headers(self):
        response = self.client.get("/api/health", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(response.headers.get("cache-control"), "no-store")

    def test_oversized_mutating_request_is_refused_with_security_headers(self):
        response = self.client.post("/api/plans", content=b"{" + b"a" * (1024 * 1024 + 10),
                                    headers={"X-TE-Token": self.token, "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 413)
        self.assertIn("Content-Security-Policy", response.headers)


class ExtractionPathTests(unittest.TestCase):
    def test_json_ld_date_is_read_and_header_text_is_not_treated_as_article_body(self):
        html = ('<html><head><title>T</title><script type="application/ld+json">'
                '{"@type":"NewsArticle","datePublished":"2026-09-01"}</script></head>'
                '<body><header>站点导航</header><p>正文段落。</p></body></html>')
        document = article_document(Page("https://example.com/a", html.encode(), "text/html; charset=utf-8"))
        self.assertEqual(document["published_date"], "2026-09-01")
        self.assertNotIn("站点导航", document["text"])
        self.assertIn("正文段落", document["text"])


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        from collector.store import Store
        self.store = Store(temp.name)

    def test_run_left_running_is_marked_interrupted_on_restart(self):
        plan = self.store.save_plan(Plan(search="none", page_urls=["https://example.com/"]))
        run_record = self.store.enqueue(plan["id"])
        self.store.claim_run()
        self.store.recover_runs()
        recovered = self.store.get("run", run_record["id"])
        self.assertEqual(recovered["status"], "interrupted")
        self.assertIsNotNone(recovered["finished"])
        self.assertIn("上次进程退出", recovered["events"][-1]["message"])

    def test_llm_path_stores_model_analysis_as_suggestion_and_unknown_attribution(self):
        self.store.save_setting({**self.store.setting(), "model": "test-model", "base_url": "https://api.example.com/v1"})
        plan = self.store.save_plan(Plan(search="none", page_urls=["https://example.com/a"], use_llm=True,
                                         max_llm_calls=2, revisit=True))
        text = "Keep dry\n保持湿润\n译文颠倒了含义。\n该译文由人工翻译。"
        raw = {"source_lang": "en", "target_lang": "zh", "source_text": "Keep dry", "translated_text": "保持湿润",
               "evidence_quote": "译文颠倒了含义。", "error_type": "mistranslation", "corrected_text": "保持干燥",
               "translation_origin": "human", "attribution_quote": "该译文由人工翻译。",
               "analysis_quote": "译文颠倒了含义。", "error_analysis": "语义反转", "prevention": "核对"}

        class FakeFetcher:
            def __init__(self, delay, cancelled):
                pass

            def get(self, url):
                return Page(url, text.encode(), "text/plain; charset=utf-8")

        calls = []

        def fake_model(settings, page_text, plan_snapshot):
            calls.append(settings["model"])
            return [raw]

        self.store.enqueue(plan["id"])
        Runner(self.store, fetcher_factory=FakeFetcher, model_extract=fake_model).execute(self.store.claim_run())
        self.assertEqual(calls, ["test-model"])
        case = self.store.all("case")[0]
        self.assertEqual(case["extraction_method"], "llm")
        self.assertEqual(case["analysis_basis"], "suggestion")
        self.assertEqual(case["translation_origin"], "unknown")


class StopCommandTests(unittest.TestCase):
    def test_stop_without_running_instance_reports_plainly(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        output = io.StringIO()
        with patch.object(sys, "argv", ["run.py", "--stop", "--port", str(port)]), \
                patch.object(run, "dependencies", lambda: None), contextlib.redirect_stdout(output):
            run.main()
        self.assertIn("未检测到运行中的实例", output.getvalue())


class SnapshotSecretTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        from collector.store import Store
        self.directory = Path(temp.name)
        self.store = Store(temp.name)
        self.store.save_setting({**self.store.setting(), "model": "m", "base_url": "https://api.example.com/v1",
                                 "secret": "PROTECTED-VALUE"})
        plan = self.store.save_plan(Plan(search="none", page_urls=["https://example.com/a"], use_llm=True, max_llm_calls=1))
        self.run = self.store.enqueue(plan["id"])

    def test_run_record_never_stores_the_protected_key(self):
        self.assertNotIn("secret", self.run["model_snapshot"])
        self.assertNotIn("PROTECTED-VALUE", json.dumps(self.store.get("run", self.run["id"])))

    def test_worker_reads_current_key_but_refuses_a_changed_model(self):
        runner = Runner(self.store)
        self.assertEqual(runner._model_settings(self.store.get("run", self.run["id"]))["secret"], "PROTECTED-VALUE")
        self.store.save_setting({**self.store.setting(), "model": "other-model"})
        with self.assertRaises(ValueError):
            runner._model_settings(self.store.get("run", self.run["id"]))

    def test_legacy_snapshot_key_is_scrubbed_on_recovery(self):
        with self.store.connect(True) as conn:
            record = self.store.get("run", self.run["id"], conn)
            record["model_snapshot"]["secret"] = "LEGACY-VALUE"
            self.store._put(conn, "run", record)
        self.store.recover_runs()
        self.assertNotIn("LEGACY-VALUE", json.dumps(self.store.get("run", self.run["id"])))

    def test_dashboard_run_view_is_bounded_and_reports_total(self):
        self.store.update_run(self.run["id"], events=[{"time": now(), "message": f"m{i}", "url": ""} for i in range(150)])
        view = self.store.recent_runs()[0]
        self.assertEqual(len(view["events"]), 100)
        self.assertEqual(view["events_total"], 150)
        self.assertEqual(view["events"][-1]["message"], "m149")

    def test_brief_dashboard_omits_event_text_but_the_full_view_keeps_it(self):
        marker = "EVENT-MARKER-" + "m" * 3000
        self.store.update_run(self.run["id"], events=[{"time": now(), "message": marker, "url": ""}],
                               counts={"discovered": 4, "fetched": 0, "new_cases": 0, "duplicates": 0, "leads": 0, "skipped": 0, "errors": 0, "llm_calls": 0})
        brief = self.store.recent_runs(include_logs=False)[0]
        self.assertNotIn(marker, json.dumps(brief))
        self.assertEqual(brief["events"], [])
        self.assertEqual(brief["events_total"], 0)
        self.assertNotIn("plan_snapshot", brief)
        self.assertEqual(brief["counts"]["discovered"], 4)
        full = self.store.recent_runs()[0]
        self.assertEqual(full["events"][0]["message"], marker)
        self.assertIn("plan_snapshot", full)
        client = self.enterContext(TestClient(create_app(self.store.directory, testing=True)))
        payload = client.get("/api/dashboard", params={"logs": "0"}).json()
        self.assertNotIn(marker, json.dumps(payload["runs"]))
        self.assertEqual(payload["runs"][0]["counts"]["discovered"], 4)
        self.assertIn(marker, json.dumps(client.get("/api/dashboard").json()["runs"]))


class InstanceAndCliTests(unittest.TestCase):
    def test_first_launch_opens_browser_only_for_the_new_instance(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        created_apps = []
        threads = []

        def make_app(directory):
            app = create_app(directory, testing=True)
            created_apps.append(app)
            return app

        def start_thread(target, **kwargs):
            threads.append(target)
            return Mock(start=target)

        def health(url):
            return {"instance": created_apps[-1].state.store.instance_id()}

        with patch.dict(run.os.environ, {"TRANSLATION_ERRORS_DATA": temp.name}), \
                patch.object(sys, "argv", ["run.py", "--port", "18897"]), \
                patch.object(run, "dependencies"), patch.object(run.socket, "socket"), \
                patch("collector.app.create_app", side_effect=make_app), patch("uvicorn.Server"), \
                patch.object(run.threading, "Thread", side_effect=start_thread), \
                patch.object(run, "request_json", side_effect=health) as request, \
                patch.object(run.webbrowser, "open") as browser, contextlib.redirect_stdout(io.StringIO()):
            run.main()
            browser.assert_called_once_with("http://127.0.0.1:18897")
            self.assertEqual(request.call_count, 1)
            # A different service at the same port must not open the browser.
            browser.reset_mock()
            request.side_effect = lambda _: {"instance": "different-instance"}
            with patch.object(run.time, "sleep"):
                threads[0]()
            browser.assert_not_called()

    def test_health_reports_random_instance_id_not_a_path_hash(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        client = self.enterContext(TestClient(create_app(temp.name, testing=True)))
        reported = client.get("/api/health").json()["instance"]
        self.assertEqual(reported, (Path(temp.name) / ".instance-id").read_text(encoding="utf-8").strip())
        self.assertNotIn(hashlib.sha256(str(Path(temp.name).resolve()).lower().encode()).hexdigest()[:16], [reported])

    def test_cli_refuses_to_write_while_the_app_holds_the_lock(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        import knowledge_cli
        data = Path(temp.name)
        held = run.acquire_lock(data)
        self.addCleanup(held.close)
        self.assertIsNotNone(held)
        error = io.StringIO()
        with patch.object(sys, "argv", ["knowledge_cli.py", str(data / "missing.csv"), "--data", str(data)]), \
                patch.object(sys, "stderr", error), self.assertRaises(SystemExit) as exit_info:
            knowledge_cli.main()
        self.assertEqual(exit_info.exception.code, 1)
        self.assertIn("运行中的实例", error.getvalue())

    def test_runner_idle_probe_with_due_plan_uses_json_without_name_error(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        from collector.store import Store
        store = Store(temp.name)
        plan = store.save_plan(Plan(enabled=True, search="none", page_urls=["https://example.com/"], interval_minutes=60))
        with store.connect() as conn:
            body = json.loads(conn.execute("SELECT body FROM records WHERE kind='plan' AND id=?", (plan["id"],)).fetchone()[0])
            body["next_run"] = "2020-01-01T00:00:00+00:00"
            conn.execute("UPDATE records SET body=? WHERE id=?", (json.dumps(body), plan["id"]))
        due_plans, organize_due, has_queued = Runner(store)._idle_probe()
        self.assertEqual(len(due_plans), 1)
        self.assertEqual(due_plans[0]["id"], plan["id"])
        self.assertFalse(organize_due)
        self.assertFalse(has_queued)


if __name__ == "__main__":
    unittest.main()
