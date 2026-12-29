"""Isolated SQLite round trips; providers and clocks are local fixtures."""
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.jobs import Runner
from collector.network import Page
from collector.store import Store


class QuickCollectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app(temp.name, testing=True)
        self.store = self.app.state.store
        self.client = self.enterContext(TestClient(self.app))
        boot = self.client.get("/api/bootstrap").json()
        self.assertEqual(boot["storage"], "sqlite")
        self.headers = {"X-TE-Token": boot["token"]}

    def submit(self, **data):
        return self.client.post("/api/quick-collect", json=data, headers=self.headers)

    def configure(self):
        self.store.save_setting({**self.store.setting(), "model": "test-model", "secret": "mock-private-key"})

    def test_no_unconfigured_or_unrequested_calls_and_no_persistent_plan(self):
        self.assertEqual(self.client.post("/api/quick-collect", json={}).status_code, 403)
        self.assertEqual(self.submit().status_code, 400)
        self.configure()
        for data in ({"max_cases": 0}, {"max_cases": True}, {"max_duration_seconds": 1801},
                     {"topic": "x" * 121}, {"stop_mode": "never"}, {"enabled": True}):
            self.assertEqual(self.submit(**data).status_code, 422)
        self.assertFalse(self.store.has_queued())
        run = self.submit(stop_mode="cases", max_cases=3, max_duration_seconds=15, topic="软件").json()
        self.assertEqual(run["plan_snapshot"]["max_duration_seconds"], 600)
        self.assertIn("软件", run["plan_snapshot"]["keywords"][0])
        self.assertNotIn("model_snapshot", run)
        self.assertNotIn("mock-private-key", json.dumps(self.store.all("run")))
        self.assertEqual(self.submit().status_code, 409)
        self.store.cancel_run(run["id"])
        other = self.submit(stop_mode="duration", max_cases=1, max_duration_seconds=60).json()
        self.assertEqual(other["plan_snapshot"]["max_cases"], 100)
        self.assertEqual(other["plan_snapshot"]["max_duration_seconds"], 60)
        self.assertEqual(self.store.all("plan"), [])

    def test_evidence_is_checked_before_persistence_and_survives_reopen(self):
        self.configure()
        run = self.submit(max_cases=1).json()
        url = "https://example.com/article"
        text = "Keep dry\n保持湿润\n译文颠倒了含义。"
        raw = dict(source_text="Keep dry", translated_text="保持湿润", evidence_quote="译文颠倒了含义。")
        def get(address):
            if address == url:
                return Page(url, text.encode(), "text/plain")
            rss = f"<rss><channel><item><link>{url}</link></item></channel></rss>"
            return Page(address, rss.encode(), "application/rss+xml")
        model = Mock(return_value=[{**raw, "source_text": "invented"}, raw])
        Runner(self.store, lambda *_: Mock(get=get), model).execute(self.store.claim_run())
        model.assert_called_once()
        reopened = Store(self.store.directory)
        persisted = reopened.get("run", run["id"])
        self.assertEqual(persisted["counts"]["new_cases"], 1)
        self.assertEqual([c["status"] for c in reopened.all("case")], ["pending"])
        self.assertEqual(reopened.all("article")[0]["text"], text)

    def test_time_limit_stops_dispatch_without_marking_manual_cancellation(self):
        self.configure()
        run = self.submit(max_duration_seconds=15).json()
        clock = [1.0]
        def get(address):
            clock[0] += 16
            return Page(address, b"<rss><channel/></rss>", "application/rss+xml")
        fetcher = Mock(get=Mock(side_effect=get))
        model = Mock()
        with patch("collector.jobs.time") as timer:
            timer.monotonic.side_effect = lambda: clock[0]
            Runner(self.store, lambda *_: fetcher, model).execute(self.store.claim_run())
        finished = self.store.get("run", run["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertIn("时限", finished["events"][-1]["message"])
        fetcher.get.assert_called_once()
        model.assert_not_called()
