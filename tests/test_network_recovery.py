"""Regression coverage for actual HTTPS headers and source throttling."""
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import Mock, patch
from urllib.robotparser import RobotFileParser

from collector.extract import feed_entries
from collector.network import Cancelled, FetchError, Fetcher, PublicConnection, RateLimited


class NetworkRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(Fetcher, "cooldowns", {}))

    def test_https_and_http_emit_standard_host_header(self):
        for secure, port in ((True, 443), (False, 80)):
            with self.subTest(secure=secure):
                conn = PublicConnection("example.com", port, "93.184.215.14", secure)
                conn.sock = Mock()
                conn.request("GET", "/article", headers={"User-Agent": "TranslationErrorsCollector/1.0"})
                request = b"".join(call.args[0] for call in conn.sock.sendall.call_args_list)
                self.assertIn(b"Host: example.com\r\n", request)
                self.assertNotIn(b"Host: example.com:", request)
                conn.close()

    def test_https_still_pins_validated_address_and_verifies_hostname(self):
        sock, context = Mock(), Mock()
        with patch("collector.network.socket.create_connection", return_value=sock) as connect, patch("collector.network.ssl.create_default_context", return_value=context):
            conn = PublicConnection("example.com", 443, "93.184.215.14", True)
            conn.connect()
            connect.assert_called_once_with(("93.184.215.14", 443), 15)
            context.wrap_socket.assert_called_once_with(sock, server_hostname="example.com")

    def allowed_fetcher(self):
        f = Fetcher(0)
        policy = RobotFileParser()
        policy.parse(["User-agent: *", "Allow: /"])
        f.robots["https://example.com"] = policy
        return f

    def test_429_stops_requests_across_fetchers_until_retry_after(self):
        f = self.allowed_fetcher()
        f._request = Mock(return_value=(429, {"retry-after": "120"}, b""))
        with patch("collector.network.time.monotonic", return_value=100):
            with self.assertRaisesRegex(RateLimited, "120 秒"):
                f.get("https://example.com/first")
            g = Fetcher(0)
            g._request = Mock()
            with self.assertRaises(RateLimited):
                g.get("https://example.com/second")
            g._request.assert_not_called()
        with patch("collector.network.time.monotonic", return_value=221):
            f._request.return_value = (200, {"content-type": "text/plain"}, b"recovered")
            self.assertEqual(f.get("https://example.com/first").text, "recovered")
        self.assertEqual(f._request.call_count, 2)

    def test_retry_after_http_date_and_invalid_header(self):
        future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=180), usegmt=True)
        f = Fetcher(0)
        self.assertGreaterEqual(f._rate_limit("https://example.com/", {"retry-after": future}).seconds, 179)
        self.assertEqual(f._rate_limit("https://other.example/", {"retry-after": "invalid"}).seconds, 60)

    def test_robots_429_is_a_cooldown_not_permanent_policy_failure(self):
        f = Fetcher(0)
        f._request = Mock(return_value=(429, {"retry-after": "60"}, b""))
        with self.assertRaises(RateLimited):
            f.get("https://example.com/one")
        self.assertNotIn("https://example.com", f.robot_errors)
        with self.assertRaises(RateLimited):
            f.get("https://example.com/two")
        self.assertEqual(f._request.call_count, 1)

    def test_cancellation_wins_even_during_cooldown(self):
        f = Fetcher(0, cancelled=lambda: True)
        f._rate_limit("https://example.com/", {})
        with self.assertRaises(Cancelled):
            f.get("https://example.com/")

    def test_same_url_redirect_does_not_repeat_requests(self):
        f = self.allowed_fetcher()
        f._request = Mock(return_value=(301, {"location": "https://example.com/article"}, b""))
        with self.assertRaisesRegex(FetchError, "重定向循环"):
            f.get("https://example.com/article")
        self.assertEqual(f._request.call_count, 1)

    def test_html_is_explained_and_never_parsed_as_source_evidence(self):
        for value in ("<!DOCTYPE html><html><body>Regional page</body></html>", "\ufeff <html><body>Verify</body></html>"):
            with self.assertRaisesRegex(ValueError, "HTML 网页"):
                feed_entries(value, "https://example.com/feed")
        self.assertEqual(feed_entries("<rss><channel/></rss>", "https://example.com/feed"), [])


if __name__ == "__main__":
    unittest.main()
