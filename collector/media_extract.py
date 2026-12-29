"""Controlled extraction for non-plaintext sources: bounded PDF papers and screenshot OCR.

Strictly enforces file magic headers, byte/page/decompression caps, safe subprocess
invocation without shell interpolation, and no auto-retry on vision API calls.
"""
from __future__ import annotations

import base64
import io
import os
import re
import shutil
import subprocess
import tempfile
import zlib

import httpx

from .schema import normalized
from .secrets import reveal
from .semantic_qa import validate_qe_url

MAX_PDF_BYTES = 12 * 1024 * 1024
MAX_PDF_PAGES = 25
MAX_PDF_EXPANDED_BYTES = 24 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024

_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.S)
_BT_ET_RE = re.compile(rb"BT\b(.*?)\bET", re.S)
_TJ_LITERAL_RE = re.compile(rb"\(((?:\\.|[^\\()])*)\)")
_TJ_HEX_RE = re.compile(rb"<([0-9A-Fa-f]{2,})>")


def _unescape_pdf_literal(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12, ord("("): 40, ord(")"): 41, ord("\\"): 92}
    while i < n:
        ch = raw[i]
        if ch == 92 and i + 1 < n:  # backslash
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if 48 <= nxt <= 55:  # octal
                oct_digits = raw[i + 1:i + 4]
                m = re.match(rb"[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", "replace")


def _stdlib_pdf_text(data: bytes, max_chars: int = 120000) -> dict:
    """Pure-stdlib bounded PDF stream text extractor (supports uncompressed & FlateDecode streams)."""
    page_count = max(1, len(re.findall(rb"/Type\s*/Page\b", data)))
    inflated_total = 0
    chunks = []
    for match in _STREAM_RE.finditer(data):
        raw_stream = match.group(1)
        decoded = None
        if raw_stream.startswith((b"\x78\x9c", b"\x78\x01", b"\x78\xda")):
            try:
                decomp = zlib.decompressobj()
                buf = decomp.decompress(raw_stream, MAX_PDF_EXPANDED_BYTES - inflated_total + 1)
                inflated_total += len(buf)
                if inflated_total > MAX_PDF_EXPANDED_BYTES:
                    raise ValueError("PDF 解压后内容超过 24 MiB 安全上限。")
                decoded = buf
            except zlib.error:
                decoded = None
        else:
            decoded = raw_stream
        if not decoded or b"BT" not in decoded:
            continue
        for bt in _BT_ET_RE.finditer(decoded):
            block = bt.group(1)
            line_parts = []
            for lit in _TJ_LITERAL_RE.finditer(block):
                piece = _unescape_pdf_literal(lit.group(1))
                if piece.strip():
                    line_parts.append(piece)
            if not line_parts:
                for hx in _TJ_HEX_RE.finditer(block):
                    hex_bytes = hx.group(1)
                    if len(hex_bytes) % 2 == 1:
                        hex_bytes += b"0"
                    try:
                        raw_b = bytes.fromhex(hex_bytes.decode("ascii"))
                        if raw_b.startswith(b"\xfe\xff"):
                            piece = raw_b[2:].decode("utf-16-be", "replace")
                        else:
                            piece = raw_b.decode("utf-8", "ignore") or raw_b.decode("latin-1", "ignore")
                        if piece.strip():
                            line_parts.append(piece)
                    except ValueError:
                        continue
            if line_parts:
                chunks.append(" ".join(line_parts))
                if sum(len(c) for c in chunks) >= max_chars:
                    break
        if sum(len(c) for c in chunks) >= max_chars:
            break
    text = "\n".join(normalized(c) for c in chunks if normalized(c))[:max_chars]
    return {
        "text": text,
        "page_count": page_count,
        "pages_extracted": min(page_count, MAX_PDF_PAGES),
        "tables_found": 0,
        "extractor": "stdlib-pdf",
        "truncated": len(text) >= max_chars,
    }


def _table_to_markdown(rows: list[list]) -> str:
    clean_rows = []
    for row in rows or []:
        if not row:
            continue
        cells = [normalized(str(c or "")).replace("|", "\\|") for c in row]
        if any(cells):
            clean_rows.append(cells)
    if len(clean_rows) < 2:
        return ""
    width = max(len(r) for r in clean_rows)
    padded = [r + [""] * (width - len(r)) for r in clean_rows]
    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def extract_pdf_text(
    data: bytes,
    *,
    max_pages: int = MAX_PDF_PAGES,
    max_chars: int = 120000,
    force_stdlib: bool = False,
) -> dict:
    """Safely extract text and Markdown-formatted tables from a PDF byte buffer."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("PDF 内容不能为空。")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("PDF 文件不能超过 12 MiB。")
    if not bytes(data[:1024]).lstrip().startswith(b"%PDF-"):
        raise ValueError("文件不是有效的 PDF（缺少 %PDF- 文件头）。")
    page_limit = max(1, min(int(max_pages or MAX_PDF_PAGES), MAX_PDF_PAGES))
    char_limit = max(1000, min(int(max_chars or 120000), 120000))

    if not force_stdlib:
        try:
            try:
                import pymupdf as fitz  # PyMuPDF >= 1.24 (optional)
            except ImportError:
                import fitz  # legacy PyMuPDF alias (optional)

            parts = []
            tables_found = 0
            with fitz.open(stream=bytes(data), filetype="pdf") as doc:
                total_pages = len(doc)
                extracted_pages = min(total_pages, page_limit)
                for pno in range(extracted_pages):
                    page = doc[pno]
                    page_text = (page.get_text("text") or "").strip()
                    if page_text:
                        parts.append(page_text)
                    if hasattr(page, "find_tables"):
                        try:
                            found = page.find_tables()
                            for tbl in (found.tables if found else []):
                                md = _table_to_markdown(tbl.extract())
                                if md:
                                    tables_found += 1
                                    parts.append(md)
                        except Exception:
                            pass
                    if sum(len(p) for p in parts) >= char_limit:
                        break
            text = "\n\n".join(parts)[:char_limit].strip()
            if text:
                return {
                    "text": text,
                    "page_count": total_pages,
                    "pages_extracted": extracted_pages,
                    "tables_found": tables_found,
                    "extractor": "pymupdf",
                    "truncated": total_pages > page_limit or len(text) >= char_limit,
                }
        except ImportError:
            pass
        except Exception as exc:
            raise ValueError(f"无法解析 PDF 文档：{exc}") from exc

        try:
            import pdfplumber  # optional fallback

            parts = []
            tables_found = 0
            with pdfplumber.open(io.BytesIO(bytes(data))) as pdf:
                total_pages = len(pdf.pages)
                extracted_pages = min(total_pages, page_limit)
                for pno in range(extracted_pages):
                    page = pdf.pages[pno]
                    page_text = (page.extract_text() or "").strip()
                    if page_text:
                        parts.append(page_text)
                    for tbl in page.extract_tables() or []:
                        md = _table_to_markdown(tbl)
                        if md:
                            tables_found += 1
                            parts.append(md)
                    if sum(len(p) for p in parts) >= char_limit:
                        break
            text = "\n\n".join(parts)[:char_limit].strip()
            if text:
                return {
                    "text": text,
                    "page_count": total_pages,
                    "pages_extracted": extracted_pages,
                    "tables_found": tables_found,
                    "extractor": "pdfplumber",
                    "truncated": total_pages > page_limit or len(text) >= char_limit,
                }
        except ImportError:
            pass
        except Exception as exc:
            raise ValueError(f"无法解析 PDF 文档：{exc}") from exc

    result = _stdlib_pdf_text(bytes(data), max_chars=char_limit)
    if not result["text"]:
        raise ValueError("PDF 未提取到可读文本（可能为纯扫描图片 PDF，请截图后使用 OCR 提取）。")
    return result


def detect_image_mime(data: bytes) -> str:
    """Validate image bytes by magic signature and return MIME type."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("图片内容不能为空。")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("图片大小不能超过 8 MiB。")
    head = bytes(data[:16])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    raise ValueError("仅支持 PNG、JPEG、WebP 或 BMP 格式图片。")


def _run_local_ocr(data: bytes, mime: str) -> tuple[str, str]:
    """Run local offline OCR via tesseract CLI or Windows built-in WinRT OcrEngine."""
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/bmp": ".bmp"}[mime]
    fd, tmp_path = tempfile.mkstemp(prefix="te-ocr-", suffix=ext)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        tesseract = shutil.which("tesseract")
        if tesseract:
            proc = subprocess.run(
                [tesseract, tmp_path, "stdout", "-l", "chi_sim+eng"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), "tesseract"
        if os.name == "nt":
            # Safe PowerShell WinRT OCR: image path is passed via env var, never interpolated.
            ps_script = (
                "$ErrorActionPreference='Stop';"
                "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
                "$null=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime];"
                "$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime];"
                "$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
                "$asTask=([System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0];"
                "function Await($op,$t){$m=$asTask.MakeGenericMethod($t);$task=$m.Invoke($null,@($op));$task.Wait();return $task.Result};"
                "$file=Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:TE_OCR_PATH)) ([Windows.Storage.StorageFile]);"
                "$stream=Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream]);"
                "$decoder=Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder]);"
                "$bmp=Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap]);"
                "$engine=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages();"
                "if(-not $engine){throw 'NO_WINRT_OCR'};"
                "$res=Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult]);"
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
                "Write-Output $res.Text"
            )
            env = {**os.environ, "TE_OCR_PATH": tmp_path}
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env=env, check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), "windows-winrt-ocr"
        raise ValueError("本机未检测到可用的离线 OCR 引擎（Tesseract 或 Windows WinRT OCR）；可改用 vision_llm 模式调用多模态模型提取。")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _run_vision_llm_ocr(data: bytes, mime: str, settings: dict) -> str:
    from . import hs_connect
    if not settings or not settings.get("model"):
        raise ValueError("vision_llm 模式须先在「提取模型」页面配置支持视觉输入的模型。")
    base_url = validate_qe_url(settings.get("base_url") or "")
    headers = {"Content-Type": "application/json"}
    key = reveal(settings)
    if key:
        headers["Authorization"] = "Bearer " + key
    b64 = base64.b64encode(data).decode("ascii")
    token_param = settings.get("token_parameter") or "max_tokens"
    payload = {
        "model": settings["model"],
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是翻译错误截图文字抄录器。请逐字准确抄录图片中的全部原文、错译文本和错误说明，不要编造看不清的文字。"
                    "如果图片中明显包含双语错译对比，请尽量按“原文：... / 错译：... / 错误原因：...”逐行输出。"
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请提取此截图中的文字内容："},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            },
        ],
        token_param: min(int(settings.get("max_output_tokens") or 1500), 1500),
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=False, trust_env=False) as client:
            endpoint, headers, payload = hs_connect.prepare(base_url, headers, payload)
            resp = client.post(endpoint, headers=headers, json=payload)
            if resp.status_code != 200:
                raise ValueError(f"视觉模型返回 HTTP {resp.status_code}（本工具不自动重试）。")
            body = hs_connect.as_chat(resp.json())
            choice = body["choices"][0]
            if choice.get("finish_reason") not in (None, "stop") or choice.get("message", {}).get("refusal"):
                raise ValueError("视觉模型拒绝或输出截断。")
            text = str(choice["message"].get("content") or "").strip()
            if not text:
                raise ValueError("视觉模型未识别到图片文字。")
            return text
    except httpx.HTTPError as exc:
        raise ValueError("视觉模型连接失败或超时（不自动重试）。") from exc
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("视觉模型响应格式无效。") from exc


def extract_image_ocr(
    data: bytes,
    filename: str = "screenshot.png",
    *,
    mode: str = "auto",
    settings: dict | None = None,
    local_ocr_fn=None,
    vision_fn=None,
) -> dict:
    """Extract text and candidate error pairs from a screenshot image via local OCR or Vision LLM."""
    from .extract import labelled_cases, markdown_table_cases

    mime = detect_image_mime(data)
    mode = str(mode or "auto").strip().lower()
    if mode not in ("auto", "local_ocr", "vision_llm"):
        raise ValueError("OCR 模式仅支持 auto / local_ocr / vision_llm。")

    text, engine = "", ""
    if mode in ("auto", "local_ocr"):
        try:
            if local_ocr_fn is not None:
                text, engine = local_ocr_fn(data, mime)
            else:
                text, engine = _run_local_ocr(data, mime)
        except ValueError:
            if mode == "local_ocr":
                raise
            if settings and settings.get("model"):
                text = (vision_fn or _run_vision_llm_ocr)(data, mime, settings)
                engine = "vision-llm:" + str(settings.get("model") or "")
            else:
                raise
    else:
        text = (vision_fn or _run_vision_llm_ocr)(data, mime, settings or {})
        engine = "vision-llm:" + str((settings or {}).get("model") or "")

    text = text.strip()[:60000]
    candidates = [*markdown_table_cases(text)[:30], *labelled_cases(text)[:30]]
    return {
        "filename": str(filename or "screenshot").replace("\\", "/").split("/")[-1][:200],
        "mime": mime,
        "extractor": engine,
        "text": text,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "honesty": "OCR / 视觉识别文本可能存在字符误识别，提取的候选片段须经人工核对原文截图后再录入知识库。",
    }
