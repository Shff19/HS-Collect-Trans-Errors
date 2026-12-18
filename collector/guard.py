"""Pure ASGI guard: loopback host, same-origin, session token, bounded bodies, security headers."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path
import re
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse


def _brand_style_csp_source() -> str:
    index_path = Path(__file__).resolve().parents[1] / "web" / "index.html"
    try:
        html = index_path.read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r'<style\s+id="hs-brand-style"[^>]*>(.*?)</style>', html, re.DOTALL)
    if not match:
        return ""
    digest = base64.b64encode(hashlib.sha256(match.group(1).encode("utf-8")).digest()).decode("ascii")
    return f" 'sha256-{digest}'"


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'"
        + _brand_style_csp_source()
        + "; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_LIMIT = 1024 * 1024
# Encoded request caps include Base64 expansion and JSON metadata. Decoded
# files still have their own limits in knowledge_import and media_extract.
UPLOAD_LIMITS = {
    "/api/knowledge/import/preview": (28 * 1024 * 1024, "导入请求最多 28 MB。"),
    "/api/media/extract-pdf": (17 * 1024 * 1024, "PDF 文件不能超过 12 MiB。"),
    "/api/media/ocr": (12 * 1024 * 1024, "图片大小不能超过 8 MiB。"),
}


class LocalGuard:
    """Applies to every HTTP response, including static files and refusals.

    Request bodies are read here under a byte limit and replayed to the
    application, so no framework-private attribute is needed.
    """

    def __init__(self, app, token, testing=False):
        self.app, self.token = app, token
        self.hosts = LOCAL_HOSTS + (("testserver",) if testing else ())

    def _valid_local_host(self, host: str) -> bool:
        if not host or any(c.isspace() or ord(c) < 32 or c in "@/\\?#" for c in host):
            return False
        try:
            parsed = urlsplit("http://" + host)
            _ = parsed.port
        except ValueError:
            return False
        return (
            parsed.hostname in self.hosts
            and not parsed.username
            and not parsed.password
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        origin = headers.get("origin")
        method = scope["method"]
        if not self._valid_local_host(host):
            return await self._refuse(scope, receive, send, "仅允许本机访问。", 403)
        if (origin and origin not in ("http://" + host, "https://" + host)) or headers.get("sec-fetch-site") == "cross-site":
            return await self._refuse(scope, receive, send, "不允许跨站请求。", 403)
        if method not in SAFE_METHODS and headers.get("x-te-token") != self.token:
            return await self._refuse(scope, receive, send, "页面会话已失效，请刷新。", 403)
        if method not in SAFE_METHODS:
            limit, message = DEFAULT_LIMIT, "请求最多 1 MB。"
            if method == "POST" and scope["path"] in UPLOAD_LIMITS:
                limit, message = UPLOAD_LIMITS[scope["path"]]
            body = await self._read_limited(receive, limit)
            if body is None:
                return await self._refuse(scope, receive, send, message, 413)
            receive = self._replay(body, receive)

        async def send_secured(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(SECURITY_HEADERS)
            await send(message)

        await self.app(scope, receive, send_secured)

    @staticmethod
    async def _read_limited(receive, limit):
        chunks, total = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    @staticmethod
    def _replay(body, receive):
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return replay

    @staticmethod
    async def _refuse(scope, receive, send, message, status):
        response = JSONResponse({"detail": message}, status_code=status, headers=SECURITY_HEADERS)
        await response(scope, receive, send)
