"""HS API Connect. Standard library only; copied into each standalone build."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
from urllib import error, parse, request


LOCAL = {"127.0.0.1", "localhost", "::1"}
LIMIT = 4 * 1024 * 1024
_SUFFIX = re.compile(r"/(chat/completions|responses|messages|models(?:/[^/]+:generateContent)?|api/(?:tags|chat|generate))$", re.I)
_PATH = {"chat": "/chat/completions", "responses": "/responses", "anthropic": "/messages",
         "ollama": "/api/chat", "azure": "/chat/completions"}


def routes(address, protocol="auto", model=""):
    """Return (protocol, generation URL, catalog URL). Never guess a different origin."""
    raw = str(address or "").strip()
    exact = raw.endswith("#")
    if exact:
        raw = raw[:-1]
    if not raw or len(raw) > 4096 or re.search(r"[\s\\#\x00-\x1f\x7f]", raw):
        raise ValueError("请填写有效的 API 地址")
    u = parse.urlsplit(raw)
    host = u.hostname or ""
    if not host or u.username is not None or u.password is not None or u.port == 0:
        raise ValueError("地址不能包含账号或密码")
    if u.scheme != "https" and not (u.scheme == "http" and host in LOCAL):
        raise ValueError("远程 API 需要 HTTPS，HTTP 仅限本机")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if host.rstrip(".") in {"metadata", "metadata.google.internal", "metadata.azure.internal", "100.100.100.200"} or (
            ip and (ip.is_link_local or ip.is_unspecified or ip.is_multicast)):
        raise ValueError("不支持该服务地址")
    if u.query and not re.fullmatch(r"api-version=[\w.-]{1,80}", u.query, re.ASCII | re.I):
        raise ValueError("请将密钥填入 Key 框，地址仅允许 api-version 查询参数")
    path = u.path.rstrip("/")
    match = _SUFFIX.search(path)
    suffix = match.group(1).lower() if match else ""
    root = path[:match.start()] if match else path
    if protocol == "auto":
        if suffix == "responses":
            protocol = "responses"
        elif "/deployments/" in path.lower() or host.endswith(".openai.azure.com") or u.query:
            protocol = "azure"
        elif suffix == "messages" or (suffix in {"", "models"} and host == "api.anthropic.com"):
            protocol = "anthropic"
        elif suffix.startswith("api/") or (path in {"", "/api"} and host in LOCAL and u.port == 11434):
            protocol = "ollama"
        elif suffix.startswith("models/") or (suffix in {"", "models"} and host == "generativelanguage.googleapis.com" and "/openai" not in path):
            protocol = "gemini"
        else:
            protocol = "chat"
    if protocol not in {*_PATH, "gemini"}:
        raise ValueError("不支持的模型协议")
    if not root and not match:
        root = {"gemini": "/v1beta", "ollama": "", "azure": "/openai/v1"}.get(protocol, "/v1")
        if protocol == "responses" and host.endswith(".openai.azure.com"):
            root = "/openai/v1"
    if protocol == "ollama" and root.endswith("/api"):
        root = root[:-4]
    if protocol == "gemini":
        if model.startswith("models/"):
            model = model[7:]
        if model in (".", ".."):
            raise ValueError("模型 ID 无效")
        tail = "/models/" + parse.quote(model or "{model}", safe="-._") + ":generateContent"
    else:
        tail = _PATH[protocol]
    generation = root + tail
    if exact:
        generation = u.path or "/"
    elif protocol == "gemini" and not model and suffix.startswith("models/"):
        generation = path
    catalog = root + ("/api/tags" if protocol == "ollama" else "/models")
    if "/deployments/" in root:
        catalog = root.split("/deployments/")[0] + "/models"
    def url(p):
        return u._replace(path=p).geturl()
    return protocol, url(generation), url(catalog)


def headers_for(kind, key, endpoint=""):
    headers = {"Content-Type": "application/json"}
    if kind == "responses" and endpoint:
        u = parse.urlsplit(endpoint)
        if (u.hostname or "").endswith(".openai.azure.com") or u.query:
            kind = "azure"
    if kind == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    if key:
        if len(key) > 8192 or not re.fullmatch(r"[!-~]+", key):
            raise ValueError("密钥格式无效，请去掉换行和多余字符")
        field = {"anthropic": "x-api-key", "gemini": "x-goog-api-key", "azure": "api-key"}.get(kind)
        headers[field or "Authorization"] = key if field else "Bearer " + key
    return headers


def _adapt_turn(turn, kind):
    """Convert structured Chat parts without fetching remote image URLs."""
    content = turn["content"]
    if not isinstance(content, list):
        return turn
    parts, images = [], []
    for part in content:
        if part.get("type") == "text":
            if kind == "responses":
                parts.append({"type": "output_text" if turn["role"] == "assistant" else "input_text", "text": part["text"]})
            elif kind == "anthropic":
                parts.append(part)
            else:
                parts.append({"text": part["text"]})
            continue
        if part.get("type") != "image_url":
            raise ValueError("不支持的模型输入类型")
        image = part["image_url"]
        if kind == "responses":
            parts.append({"type": "input_image", "image_url": image["url"],
                          **({"detail": image["detail"]} if "detail" in image else {})})
            continue
        meta, sep, data = image["url"].partition(",")
        if not sep or not re.fullmatch(r"data:image/[\w.+-]+;base64", meta):
            raise ValueError("当前协议只接受内嵌图片")
        mime = meta[5:-7]
        if kind == "anthropic":
            parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
        elif kind == "gemini":
            parts.append({"inlineData": {"mimeType": mime, "data": data}})
        else:
            images.append(data)
    if kind == "ollama":
        return {**turn, "content": "\n".join(p["text"] for p in parts), "images": images}
    return {**turn, "content": parts}


def prepare(address, headers, body, protocol="auto"):
    """Adapt a Chat payload; preserve existing native clients and extra headers."""
    kind, url, _ = routes(address, protocol, body.get("model", ""))
    if "messages" not in body:
        return url, headers, body
    body = dict(body)
    if kind not in {"chat", "azure"}:
        body["messages"] = [_adapt_turn(turn, kind) for turn in body["messages"]]
    if re.match(r"^(?:o[134](?:-|$)|gpt-[5-9](?!-chat)|deepseek-reasoner|deepseek-r1)", body.get("model", ""), re.I):
        body.pop("temperature", None)
        if "max_tokens" in body and kind in {"chat", "azure"}:
            body["max_completion_tokens"] = body.pop("max_tokens")
    if kind in {"gemini", "anthropic", "azure", "responses"}:
        headers = dict(headers)
        bearer = headers.get("Authorization", "")
        if bearer.startswith("Bearer "):
            headers.pop("Authorization")
        headers.update(headers_for(kind, bearer[7:] if bearer.startswith("Bearer ") else "", url))
    if kind == "responses":
        body.setdefault("store", False)
        body["input"] = body.pop("messages")
        if "reasoning_effort" in body:
            body["reasoning"] = {"effort": body.pop("reasoning_effort")}
        for name in ("max_tokens", "max_completion_tokens"):
            if name in body:
                body["max_output_tokens"] = body.pop(name)
        fmt = body.pop("response_format", None)
        if fmt:
            body["text"] = {"format": {"type": fmt["type"], **fmt.get("json_schema", {})}}
    elif kind in {"anthropic", "gemini"}:
        system = "\n".join(m["content"] for m in body["messages"] if m["role"] == "system") or body.get("system", "")
        turns = [m for m in body["messages"] if m["role"] != "system"]
        if kind == "anthropic":
            body = {"model": body["model"], "messages": turns, "system": system,
                    "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens") or 8192}
        else:
            result: dict = {"contents": [{"role": "model" if m["role"] == "assistant" else "user",
                                    "parts": m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}]} for m in turns]}
            if system:
                result["systemInstruction"] = {"parts": [{"text": system}]}
            config = {}
            if body.get("response_format"):
                config["responseMimeType"] = "application/json"
            if body.get("max_tokens") or body.get("max_completion_tokens"):
                config["maxOutputTokens"] = body.get("max_tokens") or body.get("max_completion_tokens")
            if config:
                result["generationConfig"] = config
            body = result
    elif kind == "ollama":
        body["stream"] = False
        fmt = body.pop("response_format", None)
        if fmt:
            body["format"] = fmt.get("json_schema", {}).get("schema", "json")
        opts = {}
        for k, name in [("temperature", "temperature"), ("max_tokens", "num_predict"), ("max_completion_tokens", "num_predict")]:
            if k in body:
                opts[name] = body.pop(k)
        if opts:
            body["options"] = opts
    return url, headers, body


def as_chat(data):
    if not isinstance(data, dict):
        return data
    if data.get("status") in {"incomplete", "failed", "cancelled"} or data.get("error"):
        raise ValueError("模型没有生成完整结果")
    if "choices" in data:
        choice = (data.get("choices") or [None])[0]
        if isinstance(choice, dict):
            if choice.get("finish_reason") == "length":
                raise ValueError("模型输出被截断，请提高最大输出 Token")
            message = choice.get("message")
            if choice.get("finish_reason") not in (None, "stop") or (isinstance(message, dict) and message.get("refusal")):
                raise ValueError("模型拒绝或未正常完成")
        return data
    if (data.get("stop_reason") not in {None, "end_turn", "stop_sequence"} or
            data.get("done_reason") not in {None, "stop"} or data.get("done") is False):
        raise ValueError("模型输出未完整结束")
    blocks = data.get("content") or []
    if data.get("candidates"):
        if data["candidates"][0].get("finishReason") not in {None, "STOP"}:
            raise ValueError("模型输出未完整结束")
        blocks = data["candidates"][0].get("content", {}).get("parts", [])
    if data.get("output"):
        blocks = [b for item in data["output"] if item.get("type") == "message" for b in item.get("content", [])]
    text = (data.get("message") or {}).get("content") or data.get("output_text") or data.get("response")
    if not text:
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and not b.get("thought"))
    if not text:
        return data
    usage = data.get("usage") or {}
    meta = data.get("usageMetadata") or {}
    return {**data, "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": usage.get("input_tokens", meta.get("promptTokenCount", data.get("prompt_eval_count", 0))),
                      "completion_tokens": usage.get("output_tokens", meta.get("candidatesTokenCount", data.get("eval_count", 0))), **usage}}


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def send(url, headers, body=None, timeout=15):
    routes(url)  # Validate even when invoked directly; preserve the exact catalog or generation path.
    handlers: list[request.BaseHandler] = [_NoRedirect()]
    if parse.urlsplit(url).hostname in LOCAL:
        handlers.append(request.ProxyHandler({}))
    payload = None if body is None else json.dumps(body).encode()
    req = request.Request(url, headers=headers, data=payload)  # noqa: S310 - HTTPS or loopback HTTP only
    with request.build_opener(*handlers).open(req, timeout=timeout) as response:
        raw = response.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("服务响应过大")
    return json.loads(raw)


def model_ids(data):
    rows = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
    result = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get("supportedGenerationMethods"), list) and "generateContent" not in row["supportedGenerationMethods"]:
            continue
        item = row.get("id") or row.get("name") or row.get("model") if isinstance(row, dict) else row
        if isinstance(item, str):
            if item.startswith("models/"):
                item = item[7:]
            if item not in {".", ".."} and re.fullmatch(r"[^\s\x00-\x1f\x7f]{1,256}", item):
                result[item] = True
        if len(result) == 2000:
            break
    return sorted(result)


def diagnostic(code):
    hint = {400: "检查模型参数与协议", 401: "检查密钥和认证方式",
        403: "检查模型权限与访问策略", 404: "检查接口路径或模型 ID", 429: "请检查限流或余额"
    }.get(code, "服务暂不可用，请检查地址或稍后重试")
    return f"HTTP {code} · {hint}"


_profiles = {}
_lock = threading.RLock()


def _dpapi(raw, decrypt=False):
    if sys.platform != "win32":
        raise OSError("DPAPI 仅适用于 Windows")

    import ctypes as c
    from ctypes import wintypes as w

    class Blob(c.Structure):
        _fields_ = [("size", w.DWORD), ("data", c.c_void_p)]

    buf = c.create_string_buffer(raw)
    source, dest = Blob(len(raw), c.addressof(buf)), Blob()
    lib = c.windll.crypt32
    op = lib.CryptUnprotectData if decrypt else lib.CryptProtectData
    if not op(c.byref(source), None, None, None, None, 1, c.byref(dest)):
        raise OSError("Windows 凭据不可用")
    try:
        return c.string_at(dest.data, dest.size)
    finally:
        c.windll.kernel32.LocalFree(c.c_void_p(dest.data))


def read_profile(path):
    """Optional Windows per-user storage, otherwise session only. Never migrate legacy files."""
    with _lock:
        if os.name != "nt":
            return _profiles.get(path)
        if path.is_file():
            return json.loads(_dpapi(path.read_bytes(), True))


def save_profile(path, config):
    with _lock:
        if os.name != "nt":
            _profiles[path] = config
            return
        raw = _dpapi(json.dumps(config).encode())
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(raw)
        try:
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


def connection(config):
    return dict(config, provider="custom", auth_style="bearer" if config["api_key"] else "none")


def connect(data, probe=None, save=None, task="translation", validate=None):
    """Handle only explicit user actions. Never return a secret, prompt or upstream body."""
    try:
        if not isinstance(data, dict) or data.get("action") not in {"models", "test", "save"}:
            raise ValueError("无效操作")
        key, model = str(data.get("key") or "").strip(), str(data.get("model") or "").strip()
        kind, url, catalog = routes(data.get("url"), data.get("protocol", "auto"), model)
        if validate:
            validate(url)
            validate(catalog)
        host = parse.urlsplit(url).hostname
        headers = headers_for(kind, key, url)
        if data["action"] == "models":
            ids = model_ids(send(catalog, headers))
            return {"ok": True, "models": [v for v in ids if not key or key not in v]}
        if not re.fullmatch(r"[^\s\x00-\x1f\x7f]{1,256}", model) or model in {".", ".."}:
            raise ValueError("请选择或手填模型 ID")
        if not key and host not in LOCAL:
            raise ValueError("请填写服务商的 API Key")
        if data.get("url", "").strip().endswith("#"):
            url += "#"
        if routes(url, "auto", model)[0] != kind:
            return {"ok": False, "message": "协议与最终路径不匹配，请使用该协议的标准端点"}
        config = {"base_url": url, "api_key": key, "model": model}
        if data["action"] == "save":
            if save is None:
                raise ValueError("请使用本工具保存")
            save(config)
            return {"ok": True}
        prompt, field, expected = {
            "qa": ('Check "10 days" → "12 天". Return only JSON {"wrong_number":12} with the wrong number.', "wrong_number", 12),
            "pm": ('Extract quantity from "Translate 42 words". Return only JSON with numeric field words.', "words", 42),
            "analysis": ('Classify "abc" as text or number. Return only JSON with field type.', "type", "text"),
        }.get(task, ('Translate "Hello {name}" to Chinese. Keep the placeholder. Return only JSON with field translation.', "translation", None))
        if probe:
            text = probe(config, prompt)
        else:
            endpoint, hdr, payload = prepare(url, headers_for("chat", key), {"model": model,
                "messages": [{"role": "user", "content": prompt}]})
            choice = as_chat(send(endpoint, hdr, payload, 60))["choices"][0]
            text = choice["message"]["content"]
        try:
            value = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))[field]
            ok = value == expected if expected is not None else isinstance(value, str) and "{name}" in value and re.search("[一-鿿]", value)
        except (TypeError, KeyError, ValueError, AttributeError):
            ok = False
        if not ok:
            return {"ok": False, "message": "模型已响应，但模拟任务的 JSON 或内容校验未通过"}
        return {"ok": True, "message": "生成及模拟任务校验通过"}
    except error.HTTPError as exc:
        msg = diagnostic(exc.code)
    except error.URLError:
        msg = "无法连接服务，请检查域名、端口、TLS 证书及代理设置"
    except TimeoutError:
        msg = "模型请求超时，请检查网络或换用响应更快的模型"
    except OSError:
        msg = "连接超时或网络不可用，请检查服务地址及本机代理"
    except json.JSONDecodeError:
        msg = "服务未返回 JSON，请检查是否填写了网页地址"
    except ValueError as exc:
        msg = str(exc) if str(exc).startswith(("模型拒绝", "模型没有生成", "模型输出", "请填写服务商",
                      "请选择或手填", "密钥格式无效", "服务响应过大")) else "请检查服务地址、模型 ID 及返回格式"
    except Exception as exc:
        code = re.search(r"HTTP\s*(\d{3})", str(exc))
        msg = diagnostic(int(code[1])) if code else "请检查地址、密钥、协议及模型 ID"
    return {"ok": False, "message": msg}
