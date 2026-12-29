"""Real loopback entrypoint with isolated data and no external collection."""
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from collector.store import Store


ROOT = Path(__file__).resolve().parents[1]


class EntrypointTests(unittest.TestCase):
    def test_real_launcher_serves_cached_evidence_and_shuts_down_its_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            text = "Keep dry\n保持湿润\n译文颠倒了含义。\n" + "背景说明。" * 1000
            article = store.save_article({"url": "https://example.test/evidence", "title": "Offline sample",
                "plan_id": "offline", "run_id": "offline-run", "status": "lead", "text": text,
                "content_hash": hashlib.sha256(text.encode()).hexdigest(), "collected_at": "2026-10-27T00:00:00+00:00"})
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            process = subprocess.Popen([sys.executable, "run.py", "--no-browser", "--port", str(port)],
                cwd=ROOT, env={**os.environ, "TRANSLATION_ERRORS_DATA": directory},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            token = ""
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def request(path, body=None):
                data = None if body is None else json.dumps(body).encode()
                req = urllib.request.Request(base + path, data=data,
                    headers={"Content-Type": "application/json", "X-TE-Token": token})
                with opener.open(req, timeout=3) as response:
                    return response.read()

            try:
                deadline = time.monotonic() + 20
                while True:
                    try:
                        health = json.loads(request("/api/health"))
                        break
                    except (urllib.error.URLError, OSError):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            self.fail("Isolated entrypoint did not become ready")
                        time.sleep(.1)
                self.assertEqual(health["instance"], store.instance_id())
                token = json.loads(request("/api/bootstrap"))["token"]
                self.assertIn(b"Translation Errors", request("/"))
                for name in ("app.js", "knowledge.js", "common.js", "style.css"):
                    self.assertEqual(request("/assets/" + name), (ROOT / "web" / name).read_bytes())
                with self.assertRaises(urllib.error.HTTPError) as refused:
                    request("/assets/../collector/app.py")
                self.assertEqual(refused.exception.code, 404)
                request("/api/knowledge/organize", {})
                note = json.loads(request("/api/knowledge/items"))["items"][0]
                self.assertEqual(note["explanation"], text[:1500])
                cached = json.loads(request("/api/articles/" + article["id"]))
                self.assertEqual(cached["text"], text)
                saved = json.loads(request("/api/articles/" + article["id"] + "/cases", {
                    "source_lang": "en", "target_lang": "zh", "source_text": "Keep dry",
                    "translated_text": "保持湿润", "evidence_quote": "译文颠倒了含义。"}))
                self.assertTrue(saved["inserted"])
                exported = json.loads(request("/api/export/jsonl?run_id=offline-run"))
                self.assertEqual(exported["id"], saved["case"]["id"])
                self.assertEqual(exported["status"], "pending")
                self.assertEqual(json.loads(request("/api/articles?status=lead"))["total"], 0)
                request("/api/shutdown", {})
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
