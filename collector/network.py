"""Bounded, robots-aware public web requests with DNS-pinned connections."""
from __future__ import annotations

import http.client
import http.cookiejar
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urljoin, urlsplit
from urllib.request import Request
from urllib.robotparser import RobotFileParser

from .schema import public_url

AGENT = "TranslationErrorsCollector/1.0"
MAX_BYTES = 3 * 1024 * 1024


class FetchError(ValueError):
    pass


class RateLimited(FetchError):
    def __init__(self, seconds):
        self.seconds = max(1, math.ceil(seconds))
        super().__init__(f"来源限流（HTTP 429）；该域名暂停请求至少 {self.seconds} 秒，本轮不自动重试。可稍后重试或改用指定正文 / RSS。")


class Cancelled(Exception):
    pass


@dataclass
class Page:
    url: str
    data: bytes
    content_type: str

    @property
    def text(self):
        encoding = re.search(r"charset\s*=\s*[\"']?([\w-]+)", self.content_type, re.I)
        if not encoding:
            encoding = re.search(r"charset\s*=\s*[\"']?([\w-]+)", self.data[:4096].decode("ascii", "ignore"), re.I)
        name = encoding.group(1) if encoding else "utf-8-sig"
        try:
            return self.data.decode(name, "replace")
        except LookupError:
            return self.data.decode("utf-8-sig", "replace")


DNS_TIMEOUT = 10


def _resolve(host, port):
    # getaddrinfo cannot be cancelled or time-limited; bound the wait instead.
    outcome = {}
    def lookup():
        try:
            outcome["items"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError, OSError) as exc:
            outcome["error"] = exc
    worker = threading.Thread(target=lookup, name="dns-lookup", daemon=True)
    worker.start()
    worker.join(DNS_TIMEOUT)
    if worker.is_alive():
        raise FetchError("来源域名解析超时。")
    if "error" in outcome:
        raise FetchError("来源域名无法解析。") from outcome["error"]
    return outcome["items"]


def public_addresses(host, port):
    addresses = list(dict.fromkeys(item[4][0] for item in _resolve(host, port)))
    if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise FetchError("采集地址必须解析到公共互联网，不能访问本机、内网或保留地址。")
    return addresses


def _decompressor(encoding):
    kind = (encoding or "identity").strip().lower()
    if kind in ("", "identity"):
        return None
    if kind in ("gzip", "x-gzip"):
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if kind == "deflate":
        return zlib.decompressobj(zlib.MAX_WBITS)
    raise FetchError("来源返回了不支持的压缩响应。")


class PublicConnection(http.client.HTTPConnection):
    def __init__(self, host, port, addresses, secure):
        # HTTPConnection otherwise emits Host: example.com:443 for HTTPS.
        # Several canonical-URL handlers redirect that back to the same URL.
        self.default_port = 443 if secure else 80
        super().__init__(host, port=port, timeout=15)
        self.addresses = [addresses] if isinstance(addresses, str) else list(addresses)
        self.secure = secure

    def connect(self):
        # Try each checked public IP in order, but preserve the hostname for Host/SNI/TLS.
        last_error = None
        for address in self.addresses:
            try:
                sock = socket.create_connection((address, self.port), self.timeout)
            except OSError as exc:
                last_error = exc
                continue
            self.sock = sock
            if self.secure:
                self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)
            return
        raise last_error or OSError("no public address reachable")


class Fetcher:
    # The app has one worker. Share cooldowns between runs so the next queued
    # plan cannot immediately hit a domain that just requested a pause.
    cooldowns = {}

    def __init__(self, delay=2, cancelled=lambda: False):
        self.delay, self.cancelled = delay, cancelled
        self.last_request = 0.0
        self.robots = {}
        self.robot_errors = {}
        self.cookies = http.cookiejar.CookieJar()

    def checkpoint(self):
        if self.cancelled():
            raise Cancelled()

    def _check_cooldown(self, url):
        host = urlsplit(url).hostname
        remaining = self.cooldowns.get(host, 0) - time.monotonic()
        if remaining > 0:
            raise RateLimited(remaining)
        self.cooldowns.pop(host, None)

    def _rate_limit(self, url, headers):
        value = headers.get("retry-after", "").strip()
        seconds = 60
        if value.isdigit():
            seconds = max(seconds, int(value))
        elif value:
            try:
                target = parsedate_to_datetime(value)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                seconds = max(seconds, math.ceil((target - datetime.now(timezone.utc)).total_seconds()))
            except (ValueError, TypeError, OverflowError):
                pass
        host = urlsplit(url).hostname
        self.cooldowns[host] = max(self.cooldowns.get(host, 0), time.monotonic() + seconds)
        return RateLimited(seconds)

    def _wait(self, seconds):
        deadline = self.last_request + seconds
        while True:
            self.checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))

    def _request(self, url, maximum=MAX_BYTES, delay=None):
        url = public_url(url)
        self.checkpoint()
        self._check_cooldown(url)
        parts = urlsplit(url)
        host = parts.hostname.encode("idna").decode()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = public_addresses(host, port)
        self._wait(self.delay if delay is None else delay)
        self.last_request = time.monotonic()
        conn = PublicConnection(host, port, addresses, parts.scheme == "https")
        try:
            path = parts.path + (("?" + parts.query) if parts.query else "")
            # Non-ASCII paths are normal in Chinese/Japanese URLs.
            from urllib.parse import quote
            path = quote(path, safe="/%?=&:+,;@!$'()*[]~-")
            request = Request(url, headers={"User-Agent": AGENT, "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/atom+xml,application/json,text/plain;q=0.8", "Accept-Encoding": "gzip, deflate"})
            self.cookies.add_cookie_header(request)
            conn.request("GET", path, headers=dict(request.header_items()))
            response = conn.getresponse()
            class CookieResponse:
                def info(self):
                    return response.headers
            self.cookies.extract_cookies(CookieResponse(), request)
            headers = {k.lower(): v for k, v in response.getheaders()}
            if response.status != 200:
                return response.status, headers, b""
            content_encoding = headers.get("content-encoding", "identity")
            decoder = _decompressor(content_encoding)
            length = headers.get("content-length", "")
            if length.isdigit() and int(length) > maximum:
                raise FetchError("网页超过读取大小上限。")
            chunks, wire_size, out_size, started = [], 0, 0, time.monotonic()
            raw_deflate_tried = False
            while True:
                self.checkpoint()
                if time.monotonic() - started > 45:
                    raise FetchError("网页读取超时。")
                chunk = response.read1(min(65536, maximum + 1 - wire_size))
                if not chunk:
                    break
                wire_size += len(chunk)
                if wire_size > maximum:
                    raise FetchError("网页超过读取大小上限。")
                if decoder is None:
                    out_size += len(chunk)
                    chunks.append(chunk)
                else:
                    try:
                        decoded = decoder.decompress(chunk, maximum + 1 - out_size)
                    except zlib.error as exc:
                        if content_encoding.strip().lower() == "deflate" and not raw_deflate_tried and out_size == 0:
                            raw_deflate_tried = True
                            decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                            try:
                                decoded = decoder.decompress(chunk, maximum + 1 - out_size)
                            except zlib.error as inner_exc:
                                raise FetchError("来源压缩数据损坏，无法解码。") from inner_exc
                        else:
                            raise FetchError("来源压缩数据损坏，无法解码。") from exc
                    out_size += len(decoded)
                    if out_size > maximum or decoder.unconsumed_tail:
                        raise FetchError("网页超过读取大小上限。")
                    if decoded:
                        chunks.append(decoded)
            if decoder is not None:
                try:
                    tail = decoder.flush()
                except zlib.error as exc:
                    raise FetchError("来源压缩数据损坏，无法解码。") from exc
                out_size += len(tail)
                if out_size > maximum:
                    raise FetchError("网页超过读取大小上限。")
                if tail:
                    chunks.append(tail)
            return response.status, headers, b"".join(chunks)
        except (OSError, http.client.HTTPException, UnicodeError) as exc:
            raise FetchError("网页连接失败或超时。") from exc
        finally:
            conn.close()

    def _robot_policy(self, url):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in self.robots:
            return self.robots[origin]
        if origin in self.robot_errors:
            raise FetchError(self.robot_errors[origin])
        try:
            robot = self._load_robot_policy(origin)
        except RateLimited:
            raise
        except FetchError as exc:
            # One failed policy lookup per origin per run, not per keyword/page.
            self.robot_errors[origin] = str(exc)
            raise
        self.robots[origin] = robot
        return robot

    def _load_robot_policy(self, origin):
        robot_url = origin + "/robots.txt"
        seen = set()
        for _ in range(6):
            parts = urlsplit(robot_url)
            # Some regional redirects append the same mkt parameter each time.
            # Normalize only the loop key; never rewrite the requested URL.
            key = (parts.scheme, parts.netloc, parts.path, tuple(sorted(set(parse_qsl(parts.query, keep_blank_values=True)))))
            if key in seen:
                raise FetchError("robots.txt 出现重定向循环，无法确认抓取许可；请更换搜索入口或填写其他公开 RSS / 网页。")
            seen.add(key)
            status, headers, data = self._request(robot_url, 256 * 1024)
            if status == 429:
                raise self._rate_limit(robot_url, headers)
            if status in (301, 302, 303, 307, 308):
                location = headers.get("location")
                if not location:
                    raise FetchError("robots.txt 重定向缺少目标。")
                robot_url = public_url(urljoin(robot_url, location))
                continue
            robot = RobotFileParser(origin + "/robots.txt")
            if status in (404, 410):
                robot.parse(["User-agent: *", "Allow: /"])
            elif status in (401, 403):
                robot.parse(["User-agent: *", "Disallow: /"])
            elif status == 200:
                robot.parse(data.decode("utf-8", "replace").splitlines())
            else:
                raise FetchError(f"robots.txt 暂不可用（HTTP {status}），本轮跳过。")
            return robot
        raise FetchError("robots.txt 重定向次数过多，无法确认抓取许可；请更换搜索入口或填写其他公开 RSS / 网页。")

    def get(self, url):
        current = public_url(url)
        seen = set()
        for _ in range(6):
            self.checkpoint()
            self._check_cooldown(current)
            if current in seen:
                raise FetchError("网页出现重定向循环，本轮停止读取；请检查网址或改用其他来源。")
            seen.add(current)
            policy = self._robot_policy(current)
            if not policy.can_fetch(AGENT, current):
                raise FetchError("来源 robots.txt 不允许采集此网页；请更换搜索入口或填写允许抓取的公开 RSS / 网页。开启模型 API 无法解除此限制。")
            delay = max(self.delay, policy.crawl_delay(AGENT) or 0)
            if (urlsplit(current).hostname or "").lower() == "api.gdeltproject.org":
                delay = max(delay, 5)
            rate = policy.request_rate(AGENT)
            if rate and rate.requests:
                delay = max(delay, rate.seconds / rate.requests)
            if delay > 60:
                raise FetchError("来源要求的抓取间隔超过 60 秒，本轮跳过。")
            status, headers, data = self._request(current, delay=delay)
            if status == 429:
                raise self._rate_limit(current, headers)
            if status in (301, 302, 303, 307, 308):
                if not headers.get("location"):
                    raise FetchError("网页重定向缺少目标。")
                current = public_url(urljoin(current, headers["location"]))
                continue
            if status != 200:
                raise FetchError(f"来源返回 HTTP {status}。")
            content_type = headers.get("content-type", "text/html")
            media = content_type.split(";", 1)[0].strip().lower()
            if media not in ("text/html", "application/xhtml+xml", "text/plain", "application/json", "text/xml", "application/xml", "application/rss+xml", "application/atom+xml", "application/pdf"):
                raise FetchError("仅支持 HTML、纯文本、RSS/Atom、JSON 和受控 PDF；此来源不是可读取文本。")
            return Page(current, data, content_type)
        raise FetchError("网页重定向次数过多。")
