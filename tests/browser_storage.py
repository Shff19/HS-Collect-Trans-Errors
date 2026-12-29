"""Optional end-to-end check. Uses a temporary SQLite store and a separate demo."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def serve(directory, demo=False):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    # Run in the node process itself so teardown also closes the listener.
    command = (["node", "--import", "tsx", "server.ts"] if demo else
               [sys.executable, "run.py", "--no-browser", "--port", str(port)])
    env = dict(os.environ, PORT=str(port), TRANSLATION_ERRORS_DATA=directory)
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "API_KEY"):
        env.pop(key, None)
    process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                with opener.open(base + "/api/bootstrap", timeout=2) as response:
                    boot = json.load(response)
                break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Test server did not start")
                time.sleep(.1)
        assert boot["storage"] == ("memory" if demo else "sqlite")
        yield base, boot["token"]
        if not demo:
            req = urllib.request.Request(base + "/api/shutdown", data=b"{}",
                                         headers={"X-TE-Token": boot["token"], "Content-Type": "application/json"})
            with opener.open(req, timeout=5):
                pass
            assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


def main():
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw:
        browser = pw.chromium.launch(channel=os.environ.get("TE_BROWSER", "chrome"))
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        for step in ("save", "demo", "reopen"):
            demo = step == "demo"
            with serve(directory, demo) as (base, token):
                page.set_viewport_size({"width": 390 if step != "save" else 1350, "height": 844})
                page.goto(base)
                expect(page.locator("#version")).to_contain_text("重启清空" if demo else "SQLite")
                if demo:
                    expect(page.locator("#demo-warning")).to_be_visible()
                else:
                    expect(page.locator("#demo-warning")).to_be_hidden()
                    page.locator('[data-action="source-outcomes"]').click()
                    expect(page.locator("#source-outcomes")).to_contain_text("尚未读取")
                page.locator('[data-action="quick-collect"]').first.click()
                expect(page.locator('#quick-collect-form button[type="submit"]')).to_be_disabled()
                page.locator('#quick-collect-form [data-close]').click()
                if step == "save":
                    response = page.request.post(base + "/api/plans", headers={"X-TE-Token": token},
                                                 data={"name": "SQLite restart test", "enabled": False})
                    assert response.ok, response.status
                page.locator('[data-view="plans"]').click()
                expect(page.locator(".collection-actions")).to_be_visible()
                expect(page.get_by_text("SQLite restart test", exact=True)).to_have_count(0 if demo else 1)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                page.goto("about:blank")
        browser.close()
        assert not errors, errors
        print("PASS: SQLite restart, demo isolation, quick collect readiness, source summary and narrow layouts")


if __name__ == "__main__":
    main()
