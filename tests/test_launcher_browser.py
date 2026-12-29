"""Launcher readiness and browser feedback; never open the user's browser."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import run


URL = "http://127.0.0.1:18897"


class LauncherBrowserTests(unittest.TestCase):
    def ready(self, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            run.announce_when_ready(URL, "expected", **kwargs)
        return output.getvalue()

    def test_local_health_requests_do_not_use_system_proxies(self):
        response = io.BytesIO(json.dumps({"ok": True}).encode())
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch.object(run.urllib.request, "ProxyHandler", wraps=run.urllib.request.ProxyHandler) as proxy, \
                patch.object(run.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(run.request_json(URL + "/api/health"), {"ok": True})
        proxy.assert_called_once_with({})

    def test_browser_opens_only_after_matching_instance_is_ready(self):
        responses = [OSError("not ready"), {"instance": "other"}, {"instance": "expected"}]
        with patch.object(run, "request_json", side_effect=responses), \
                patch.object(run.time, "sleep"), patch.object(run.webbrowser, "open", return_value=True) as browser:
            output = self.ready()
        browser.assert_called_once_with(URL)
        self.assertIn("服务已就绪", output)
        self.assertIn(URL, output)

    def test_false_browser_result_prints_manual_fallback(self):
        with patch.object(run, "request_json", return_value={"instance": "expected"}), \
                patch.object(run.webbrowser, "open", return_value=False) as browser:
            output = self.ready()
        browser.assert_called_once()
        self.assertIn("未能自动打开浏览器", output)
        self.assertIn(URL, output)

    def test_browser_exception_does_not_retry_or_hide_ready_service(self):
        with patch.object(run, "request_json", return_value={"instance": "expected"}), \
                patch.object(run.webbrowser, "open", side_effect=OSError("private details")) as browser:
            output = self.ready()
        browser.assert_called_once()
        self.assertIn("服务已就绪", output)
        self.assertIn("未能自动打开浏览器", output)
        self.assertNotIn("private details", output)

    def test_no_browser_mode_is_explicit_and_never_opens_browser(self):
        with patch.object(run, "request_json", return_value={"instance": "expected"}), \
                patch.object(run.webbrowser, "open") as browser:
            output = self.ready(open_browser=False)
        browser.assert_not_called()
        self.assertIn("--no-browser", output)
        self.assertIn(URL, output)

    def test_second_launch_reopens_existing_workbench_without_starting_server(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".instance-id").write_bytes(b"expected\n")
            for no_browser in (False, True):
                with self.subTest(no_browser=no_browser), \
                        patch.dict(run.os.environ, {"TRANSLATION_ERRORS_DATA": directory}), \
                        patch.object(run.sys, "argv", ["run.py", "--port", "18897"] + (["--no-browser"] if no_browser else [])), \
                        patch.object(run, "dependencies"), patch.object(run, "acquire_lock", return_value=None), \
                        patch.object(run, "announce_when_ready") as announce, \
                        patch.object(run.socket, "socket") as socket, contextlib.redirect_stdout(io.StringIO()):
                    run.main()
                    announce.assert_called_once_with(URL, "expected", open_browser=not no_browser)
                    socket.assert_not_called()

    def test_unexpected_health_json_is_not_treated_as_ready(self):
        with patch.object(run, "request_json", return_value=[]), \
                patch.object(run.time, "sleep"), patch.object(run.webbrowser, "open") as browser:
            output = self.ready()
        browser.assert_not_called()
        self.assertIn("未能确认服务就绪", output)

    def test_readiness_timeout_is_visible_and_never_opens_wrong_instance(self):
        with patch.object(run, "request_json", return_value={"instance": "other"}), \
                patch.object(run.time, "sleep"), patch.object(run.webbrowser, "open") as browser:
            output = self.ready()
        browser.assert_not_called()
        self.assertIn("未能确认服务就绪", output)
        self.assertNotIn("服务已就绪：", output)


if __name__ == "__main__":
    unittest.main()
