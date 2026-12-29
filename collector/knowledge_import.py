"""Read research workbooks as unverified knowledge, without opening source paths.

The two supported tables have different evidence meanings. In particular,
constructed challenge examples and language patterns are not model observations.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from datetime import date, datetime

from .schema import normalize_severity, public_url


MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_EXPANDED_BYTES = 80 * 1024 * 1024
MAX_ROWS = 20000
MAX_COLUMNS = 64
MAX_ARCHIVE_ENTRIES = 2000
MAX_CELL_CHARS = 32768

LIVE_HEADERS = (
    "案例编号", "源语言", "目标语言", "语种对", "错误类型（一级）", "错误类型（二级）",
    "行业领域", "原文（Source）", "错误译文（MT输出）", "正确译法/建议（Reference）",
    "错误说明（含机制与影响）", "涉及模型名称与版本", "参考来源（标题+年份）",
    "参考链接（URL）", "记录日期", "出现频率", "严重程度", "引用性质",
)
DETAIL_HEADERS = (
    "编号", "日期", "语对", "行业 / 场景", "模型 / 系统", "错误类型（一级）",
    "错误类型（二级）", "严重程度", "原文", "错误译文", "正确译文 / 期望",
    "问题说明", "来源类型", "来源标题", "来源链接",
)

_LANGUAGES = {
    "中": "zh", "中文": "zh", "汉语": "zh", "英": "en", "英语": "en",
    "日": "ja", "日语": "ja", "韩": "ko", "韩语": "ko", "德": "de", "德语": "de",
    "法": "fr", "法语": "fr", "西": "es", "西班牙语": "es", "俄": "ru", "俄语": "ru",
    "意": "it", "意大利语": "it", "阿": "ar", "阿拉伯语": "ar", "土": "tr", "土耳其语": "tr",
    "葡": "pt", "葡萄牙语": "pt", "泰": "th", "泰语": "th", "越": "vi", "越南语": "vi",
    "斯": "sw", "斯瓦希里语": "sw", "瑞典语": "sv", "波兰语": "pl", "印地语": "hi",
    "孟加拉语": "bn", "印度尼西亚语": "id", "印尼语": "id", "马拉地语": "mr",
    "卡纳达语": "kn", "拉丁语": "la", "普什图语": "ps", "南非荷兰语": "af",
    "希伯来语": "he", "波斯语": "fa", "毛利语": "mi", "威尔士语": "cy",
    "荷兰语": "nl", "挪威语": "no", "丹麦语": "da", "芬兰语": "fi", "捷克语": "cs",
    "乌克兰语": "uk", "希腊语": "el", "罗马尼亚语": "ro", "匈牙利语": "hu",
    "泰米尔语": "ta", "泰卢固语": "te", "乌尔都语": "ur", "马来语": "ms",
    "菲律宾语": "fil", "他加禄语": "tl", "缅甸语": "my", "高棉语": "km", "老挝语": "lo",
}
_CODE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")


def _filename(filename):
    name = str(filename).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or len(name) > 250 or _CONTROL.search(name):
        raise ValueError("文件名无效。")
    return name


def _content(content, filename):
    if not isinstance(content, bytes):
        raise ValueError("导入内容必须是文件字节。")
    if not content or len(content) > MAX_FILE_BYTES:
        raise ValueError("文件不能为空，且不能超过 20 MiB。")
    return _filename(filename), hashlib.sha256(content).hexdigest()


def _text(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        raise ValueError("数据列不能使用布尔值。")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    value = str(value).strip()
    if len(value) > MAX_CELL_CHARS or _CONTROL.search(value):
        raise ValueError("单元格过长或含无效控制字符。")
    if value.startswith("="):
        raise ValueError("数据行含公式；请提供原始文本值。")
    return value


def _header(value):
    return re.sub(r"\s+", "", str(value or "")).replace("(", "（").replace(")", "）")


def _detect_header(values):
    names = [_header(value) for value in values]
    for kind, headers in (("live", LIVE_HEADERS), ("detail", DETAIL_HEADERS)):
        required = [_header(value) for value in headers]
        if all(value in names for value in required):
            if len(set(names) - {""}) != len([value for value in names if value]):
                raise ValueError("表头含重复列名。")
            indices = {name: index for index, name in enumerate(names) if name}
            labels = (*headers, "入库版本", "状态")
            return kind, {label: indices[_header(label)] for label in labels if _header(label) in indices}
    return None


def _language(value):
    # Parenthetic scope describes the original language label; it is preserved.
    label = re.sub(r"[（(].*?[）)]", "", value).strip()
    if label in _LANGUAGES:
        return _LANGUAGES[label]
    return label.lower() if _CODE.fullmatch(label) else "unknown"


def _pair(original, source="", target=""):
    parts = re.split(r"→|->|>", original)
    if len(parts) == 2 and not any(char in original for char in ("/", "⇄", "↔", "双向")):
        source_original = source or parts[0].strip()
        target_original = target or parts[1].strip()
        source_code, target_code = _language(source_original), _language(target_original)
        if source_code != "unknown" and target_code != "unknown":
            return source_code, target_code, source_code + ">" + target_code, source_original, target_original
        return "unknown", "unknown", original, source_original, target_original
    return "unknown", "unknown", original, source, target


def _entry_type(kind, citation, model, source_text):
    if kind == "live":
        if "重构" in citation:
            return "reconstructed"
        if "统计" in citation:
            return "statistical"
        if any(word in citation for word in ("模式", "分类")):
            return "pattern"
        if "逐字引用" in citation:
            return "reported"
        raise ValueError("引用性质须明确逐字引用、类型重构、统计结论或模式/分类。")
    if "模式" in citation:
        return "pattern"
    if any(word in citation for word in ("统计", "重构")):
        return "statistical" if "统计" in citation else "reconstructed"
    if "通用示例" in model or "示例" in citation:
        return "reconstructed"
    if re.fullmatch(r"(?:总体|整体|平均|综合)?(?:准确率|错误率|通过率|BLEU|COMET|TER)(?:统计)?", source_text, re.I):
        return "statistical"
    # A source's category is a citation claim, not proof of a model observation.
    return "reported"


def _item(kind, columns, values, filename, sheet, row, digest):
    # Validate auxiliary columns as well, without normalizing each value twice.
    values = [_text(value) for value in values]

    def get(label, optional=False):
        index = columns.get(label)
        value = values[index] if index is not None and index < len(values) else ""
        if not optional and not value:
            raise ValueError("缺少必填值：" + label)
        return value

    if kind == "live":
        labels = {
            "external_id": "案例编号", "original_pair": "语种对", "source_text": "原文（Source）",
            "translated_text": "错误译文（MT输出）", "corrected_text": "正确译法/建议（Reference）",
            "explanation": "错误说明（含机制与影响）", "error_l1": "错误类型（一级）",
            "error_l2": "错误类型（二级）", "domain": "行业领域", "source_title": "参考来源（标题+年份）",
            "source_url": "参考链接（URL）", "record_date": "记录日期", "frequency": "出现频率",
            "severity_original": "严重程度", "citation_kind": "引用性质",
        }
        model = get("涉及模型名称与版本", optional=True)
        source, target = get("源语言"), get("目标语言")
        version, source_status = get("入库版本", optional=True), get("状态", optional=True)
    else:
        labels = {
            "external_id": "编号", "original_pair": "语对", "source_text": "原文",
            "translated_text": "错误译文", "corrected_text": "正确译文 / 期望", "explanation": "问题说明",
            "error_l1": "错误类型（一级）", "error_l2": "错误类型（二级）", "domain": "行业 / 场景",
            "source_title": "来源标题", "source_url": "来源链接", "record_date": "日期",
            "severity_original": "严重程度", "citation_kind": "来源类型",
        }
        model = get("模型 / 系统", optional=True)
        source, target, version, source_status = "", "", "", ""
    result = {key: get(label) for key, label in labels.items()}
    result["source_url"] = public_url(result["source_url"])
    source_code, target_code, pair, source_original, target_original = _pair(result["original_pair"], source, target)
    result.update({
        "source_lang": source_code, "target_lang": target_code, "pair": pair,
        "source_language_original": source_original, "target_language_original": target_original,
        "entry_type": _entry_type(kind, result["citation_kind"], model, result["source_text"]),
        "model_reported": model or "未知", "prevention": "", "frequency": result.get("frequency", ""),
        "intake_version": version, "source_status": source_status, "status": "pending",
        "provenance": {"file": filename, "sheet": sheet, "row": row, "file_sha256": digest},
    })
    return result


def _result(items, errors, sheets, ignored, scanned, filename, digest):
    return {
        "items": items, "errors": errors,
        "summary": {
            "file": filename, "file_sha256": digest, "rows": scanned, "accepted": len(items),
            "rejected": len(errors), "sheets": sheets, "ignored_sheets": ignored,
            "entry_types": dict(Counter(item["entry_type"] for item in items)),
            "pairs": dict(Counter(item["pair"] for item in items)),
            "source_statuses": dict(Counter(item["source_status"] or "未声明" for item in items)),
        },
    }


def _check_archive(content):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ARCHIVE_ENTRIES or len({entry.filename for entry in entries}) != len(entries):
                raise ValueError("工作簿压缩包文件项过多或重名。")
            # Declared sizes are attacker-controlled; count the bytes actually inflated.
            if sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
                raise ValueError("工作簿展开内容不能超过 80 MiB。")
            expanded = 0
            for entry in entries:
                if entry.flag_bits & 1:
                    raise ValueError("不支持加密工作簿。")
                is_xml = entry.filename.lower().endswith(".xml")
                with archive.open(entry) as stream:
                    carry = b""
                    while chunk := stream.read(65536):
                        expanded += len(chunk)
                        if expanded > MAX_EXPANDED_BYTES:
                            raise ValueError("工作簿展开内容不能超过 80 MiB。")
                        if not is_xml:
                            continue
                        data = (carry + chunk).upper()
                        if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
                            raise ValueError("工作簿 XML 含不支持的实体声明。")
                        carry = data[-32:]
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        raise ValueError("无法读取工作簿压缩包。") from exc


def parse_workbook(content: bytes, filename: str) -> dict:
    """Parse only recognizable case tables; exclude templates and summaries."""
    filename, digest = _content(content, filename)
    _check_archive(content)
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
    except ImportError as exc:
        raise ValueError("Excel 导入需要安装 openpyxl。") from exc
    except Exception as exc:
        raise ValueError("无法读取 XLSX 工作簿。") from exc
    items, errors, sheets, ignored, scanned = [], [], [], [], 0
    try:
        for sheet in workbook.worksheets:
            if "模板" in sheet.title:
                ignored.append(sheet.title)
                continue
            found = None
            for row_number, cells in enumerate(sheet.iter_rows(max_row=10, max_col=MAX_COLUMNS), 1):
                found = _detect_header([cell.value for cell in cells])
                if found:
                    header_row = row_number
                    break
            if not found:
                ignored.append(sheet.title)
                continue
            if (sheet.max_column or 0) > MAX_COLUMNS or (sheet.max_row or 0) > MAX_ROWS + header_row:
                raise ValueError("明细工作表最多 20,000 条、64 列。")
            kind, columns = found
            sheets.append(sheet.title)
            for row_number, cells in enumerate(sheet.iter_rows(min_row=header_row + 1, max_col=MAX_COLUMNS,
                                                              max_row=MAX_ROWS + header_row + 1), header_row + 1):
                values = [cell.value for cell in cells]
                if not any(value not in (None, "") for value in values):
                    continue
                scanned += 1
                if scanned > MAX_ROWS:
                    raise ValueError("单次导入最多 20,000 条。")
                try:
                    if any(cell.data_type == "f" for cell in cells):
                        raise ValueError("数据行含公式；请提供原始文本值。")
                    items.append(_item(kind, columns, values, filename, sheet.title, row_number, digest))
                except ValueError as exc:
                    errors.append({"sheet": sheet.title, "row": row_number, "message": str(exc)})
        if not sheets:
            raise ValueError("没有识别到案例表；支持活库 18/20 列或错误明细 15 列表头。")
    finally:
        workbook.close()
    return _result(items, errors, sheets, ignored, scanned, filename, digest)


def parse_csv(content: bytes, filename: str) -> dict:
    """Read UTF-8 CSV using either of the same original table headers."""
    filename, digest = _content(content, filename)
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV 必须使用 UTF-8 编码。") from exc
    if _CONTROL.search(text):
        raise ValueError("CSV 含无效控制字符。")
    reader = csv.reader(io.StringIO(text), strict=True)
    items, errors, scanned, found = [], [], 0, None
    try:
        for row_number, values in enumerate(reader, 1):
            if len(values) > MAX_COLUMNS:
                raise ValueError("CSV 最多 64 列。")
            if not found:
                found = _detect_header(values)
                if not found:
                    if row_number >= 10:
                        break
                    continue
                kind, columns = found
                continue
            if not any(value.strip() for value in values):
                continue
            scanned += 1
            if scanned > MAX_ROWS:
                raise ValueError("单次导入最多 20,000 条。")
            try:
                items.append(_item(kind, columns, values, filename, "CSV", row_number, digest))
            except ValueError as exc:
                errors.append({"sheet": "CSV", "row": row_number, "message": str(exc)})
    except csv.Error as exc:
        raise ValueError("CSV 结构无效。") from exc
    if not found:
        raise ValueError("没有识别到 CSV 表头；支持活库 18/20 列或错误明细 15 列。")
    return _result(items, errors, ["CSV"], [], scanned, filename, digest)


def _jsonl_str(obj: dict, *keys: str) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, (list, dict)):
            raise ValueError(f"字段 {key} 需要单个文本值，不能使用数组或对象。")
        text = _text(val)
        if text:
            return text
    return ""


def _parse_spans(value) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        items = [_text(v) for v in value]
    elif isinstance(value, str):
        items = [_text(v) for v in re.split(r"[\r\n|;；]+", value)]
    else:
        raise ValueError("error_spans 须为文本或字符串列表。")
    cleaned = [item[:500] for item in items if item]
    return list(dict.fromkeys(cleaned))[:20]


_TSV_ALIASES = {
    "source_text": ("source", "src", "source_text", "source_seg", "source_segment", "原文", "原文（source）"),
    "translated_text": ("target", "hypothesis", "hyp", "translation", "mt", "output", "translated_text", "bad_translation", "错误译文", "错误译文（mt输出）"),
    "corrected_text": ("reference", "ref", "corrected", "corrected_text", "good_translation", "post_edit", "pe", "正确译文", "正确译法/建议（reference）"),
    "error_spans": ("error_span", "error_spans", "span", "spans", "错误片段"),
    "severity": ("severity", "severity_original", "error_severity", "严重程度", "严重度"),
    "error_l1": ("category", "error_type", "error_l1", "dimension", "mqm_category", "错误类型（一级）"),
    "error_l2": ("subcategory", "subtype", "error_l2", "taxonomy_code", "mqm_subcategory", "错误类型（二级）"),
    "model_reported": ("system", "model", "model_name", "model_reported", "mt_system", "模型", "模型/系统"),
    "pair": ("pair", "language_pair", "lp", "lang_pair", "语种对", "语对"),
    "source_lang": ("source_lang", "src_lang", "sl", "源语言"),
    "target_lang": ("target_lang", "tgt_lang", "tl", "目标语言"),
    "domain": ("domain", "content_type", "genre", "行业领域"),
    "context": ("context", "prompt", "prompt_context", "语境"),
    "prev_context": ("prev_context", "prev_source", "previous_context", "上文"),
    "next_context": ("next_context", "next_source", "following_context", "下文"),
    "explanation": ("note", "explanation", "reason", "comment", "error_analysis", "错误说明", "问题说明"),
    "prevention": ("prevention", "mitigation", "预防建议"),
    "source_url": ("source_url", "url", "参考链接"),
    "source_title": ("source_title", "title", "dataset", "来源标题"),
    "license": ("license", "licence", "许可"),
    "record_date": ("date", "record_date", "记录日期"),
    "external_id": ("id", "doc_id", "seg_id", "segment_id", "external_id", "case_id", "编号"),
    "entry_type": ("entry_type",),
}


def parse_tsv(content: bytes, filename: str) -> dict:
    """Read UTF-8 MQM / ESA TSV evaluation tables as unverified knowledge items."""
    filename, digest = _content(content, filename)
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("TSV 必须使用 UTF-8 编码。") from exc
    if _CONTROL.search(text):
        raise ValueError("TSV 含无效控制字符。")
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    items, errors, scanned, col_map = [], [], 0, None
    alias_lookup = {
        alias.casefold(): canonical
        for canonical, aliases in _TSV_ALIASES.items()
        for alias in aliases
    }
    try:
        for row_number, values in enumerate(reader, 1):
            if len(values) > MAX_COLUMNS:
                raise ValueError("TSV 最多 64 列。")
            if col_map is None:
                if not any(v.strip() for v in values):
                    continue
                detected = {}
                for idx, raw_name in enumerate(values):
                    norm = re.sub(r"\s+", "_", raw_name.strip()).casefold()
                    raw_cf = raw_name.strip().casefold()
                    canonical = alias_lookup.get(raw_cf) or alias_lookup.get(norm)
                    if canonical and canonical not in detected:
                        detected[canonical] = idx
                if "source_text" in detected and "translated_text" in detected:
                    col_map = detected
                    continue
                if row_number >= 5:
                    break
                continue
            if not any(v.strip() for v in values):
                continue
            scanned += 1
            if scanned > MAX_ROWS:
                raise ValueError("单次导入最多 20,000 条。")
            try:
                def cell(key):
                    idx = col_map.get(key)
                    return _text(values[idx]) if idx is not None and idx < len(values) else ""

                source_text = cell("source_text")
                translated_text = cell("translated_text")
                if not source_text or not translated_text:
                    raise ValueError("缺少必填原文（source）或错误译文（target / hypothesis）。")
                raw_pair = cell("pair")
                raw_src_lang = cell("source_lang")
                raw_tgt_lang = cell("target_lang")
                if raw_pair:
                    norm_pair = re.sub(r"(?i)^([a-z]{2,3}(?:-[a-z0-9]{2,8})*)-([a-z]{2,3}(?:-[a-z0-9]{2,8})*)$", r"\1>\2", raw_pair)
                    src_lang, tgt_lang, pair, src_orig, tgt_orig = _pair(norm_pair, raw_src_lang, raw_tgt_lang)
                    pair_orig = raw_pair
                elif raw_src_lang and raw_tgt_lang:
                    raw_combined = f"{raw_src_lang}>{raw_tgt_lang}"
                    src_lang, tgt_lang, pair, src_orig, tgt_orig = _pair(raw_combined, raw_src_lang, raw_tgt_lang)
                    pair_orig = raw_combined
                else:
                    src_lang, tgt_lang, pair, src_orig, tgt_orig, pair_orig = "unknown", "unknown", "unknown>unknown", "", "", ""
                raw_url = cell("source_url")
                url = public_url(raw_url) if raw_url else ""
                entry_type = cell("entry_type").lower() or "reported"
                if entry_type not in ("observed", "reported", "reconstructed", "pattern", "statistical", "source_note"):
                    raise ValueError("无法识别记录性质 entry_type。")
                sev_raw = cell("severity") or "未知"
                license_note = cell("license")
                spans = _parse_spans(cell("error_spans"))
                items.append({
                    "entry_type": entry_type,
                    "source_lang": src_lang,
                    "target_lang": tgt_lang,
                    "pair": pair,
                    "source_lang_original": src_orig,
                    "target_lang_original": tgt_orig,
                    "pair_original": pair_orig,
                    "error_l1": cell("error_l1"),
                    "error_l2": cell("error_l2"),
                    "domain": cell("domain"),
                    "source_text": source_text,
                    "translated_text": translated_text,
                    "corrected_text": cell("corrected_text"),
                    "explanation": cell("explanation"),
                    "prevention": cell("prevention"),
                    "context": cell("context"),
                    "prev_context": cell("prev_context")[:2000],
                    "next_context": cell("next_context")[:2000],
                    "error_spans": spans,
                    "severity": normalize_severity(sev_raw),
                    "severity_original": sev_raw,
                    "model_reported": cell("model_reported"),
                    "source_title": cell("source_title") or f"MQM/ESA TSV 导入：{filename}",
                    "source_url": url,
                    "license": license_note,
                    "record_date": cell("record_date"),
                    "frequency": "未知",
                    "citation_kind": f"MQM/ESA 基准导入（{license_note}）" if license_note else "MQM/ESA 基准导入",
                    "source_status": "",
                    "status_original": "",
                    "intake_version": "mqm-tsv-v1",
                    "external_id": cell("external_id"),
                    "provenance": {
                        "file": filename,
                        "file_sha256": digest,
                        "sheet": "TSV",
                        "row": row_number,
                        "external_id": cell("external_id"),
                    },
                })
            except ValueError as exc:
                errors.append({"sheet": "TSV", "row": row_number, "message": str(exc)})
    except csv.Error as exc:
        raise ValueError("TSV 结构无效。") from exc
    if col_map is None:
        raise ValueError("没有识别到 MQM/ESA TSV 表头；须至少包含 source（原文）与 target/hypothesis（译文）列。")
    if not scanned:
        raise ValueError("TSV 文件无数据行。")
    return _result(items, errors, ["TSV"], [], scanned, filename, digest)


def parse_jsonl(content: bytes, filename: str) -> dict:
    """Read UTF-8 JSONL LLM translation evaluation logs as unverified knowledge items."""
    filename, digest = _content(content, filename)
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("JSONL 必须使用 UTF-8 编码。") from exc
    if _CONTROL.search(text):
        raise ValueError("JSONL 含无效控制字符。")
    items, errors, scanned = [], [], 0
    # U+2028/U+2029 may occur inside a JSON string; only physical lines delimit records.
    for row_number, raw_line in enumerate(io.StringIO(text, newline=None), 1):
        line = raw_line.strip()
        if not line:
            continue
        scanned += 1
        if scanned > MAX_ROWS:
            raise ValueError("单次导入最多 20,000 条。")
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("每行必须是 JSON 对象。")
            if _jsonl_str(obj, "instance_kind").casefold() == "production":
                raise ValueError("生产实例须通过脱敏预览录入，不能作为评测记录导入。")
            source_text = _jsonl_str(obj, "source_text", "source", "src", "原文")
            translated_text = _jsonl_str(obj, "translated_text", "bad_translation", "hypothesis", "translation", "output", "mt", "错误译文")
            if not source_text or not translated_text:
                raise ValueError("缺少必填原文（source_text / source）或错误译文（translated_text / hypothesis / bad_translation）。")
            corrected_text = _jsonl_str(obj, "corrected_text", "good_translation", "reference", "ref", "corrected", "target", "正确译文")
            raw_pair = _jsonl_str(obj, "pair", "language_pair", "语种对", "语对")
            raw_src_lang = _jsonl_str(obj, "source_lang", "src_lang", "源语言")
            raw_tgt_lang = _jsonl_str(obj, "target_lang", "tgt_lang", "目标语言")
            if raw_pair:
                src_lang, tgt_lang, pair, src_orig, tgt_orig = _pair(raw_pair, raw_src_lang, raw_tgt_lang)
                pair_orig = raw_pair
            elif raw_src_lang and raw_tgt_lang:
                raw_combined = f"{raw_src_lang}>{raw_tgt_lang}"
                src_lang, tgt_lang, pair, src_orig, tgt_orig = _pair(raw_combined, raw_src_lang, raw_tgt_lang)
                pair_orig = raw_combined
            else:
                src_lang, tgt_lang, pair, src_orig, tgt_orig, pair_orig = "unknown", "unknown", "unknown>unknown", "", "", ""
            raw_url = _jsonl_str(obj, "source_url", "url", "参考链接")
            url = public_url(raw_url) if raw_url else ""
            entry_type = _jsonl_str(obj, "entry_type").lower() or "observed"
            if entry_type not in ("observed", "reported", "reconstructed", "pattern", "statistical", "source_note"):
                raise ValueError("无法识别记录性质 entry_type，请明确后重新导入。")
            l1 = _jsonl_str(obj, "error_l1", "error_type", "dimension", "category", "错误类型（一级）")
            l2 = _jsonl_str(obj, "error_l2", "taxonomy_code", "subtype", "subcategory", "错误类型（二级）")
            sev_raw = _jsonl_str(obj, "severity_original", "severity", "严重程度") or "未知"
            raw_spans = obj.get("error_spans") if "error_spans" in obj else obj.get("error_span")
            spans = _parse_spans(raw_spans)
            license_note = _jsonl_str(obj, "license", "licence", "许可")
            items.append({
                "entry_type": entry_type,
                "source_lang": src_lang,
                "target_lang": tgt_lang,
                "pair": pair,
                "source_lang_original": src_orig,
                "target_lang_original": tgt_orig,
                "pair_original": pair_orig,
                "error_l1": l1,
                "error_l2": l2,
                "domain": _jsonl_str(obj, "domain", "content_type", "category", "行业领域"),
                "source_text": source_text,
                "translated_text": translated_text,
                "corrected_text": corrected_text,
                "explanation": _jsonl_str(obj, "explanation", "error_analysis", "reason", "note", "错误说明"),
                "prevention": _jsonl_str(obj, "prevention", "mitigation", "预防建议"),
                "context": _jsonl_str(obj, "context", "prompt_context", "prompt", "语境"),
                "prev_context": _jsonl_str(obj, "prev_context", "prev_source", "上文")[:2000],
                "next_context": _jsonl_str(obj, "next_context", "next_source", "下文")[:2000],
                "error_spans": spans,
                "severity": normalize_severity(sev_raw),
                "model_reported": _jsonl_str(obj, "model_reported", "model", "model_name", "system", "模型"),
                "source_title": _jsonl_str(obj, "source_title", "title", "来源标题") or f"JSONL 评测导入：{filename}",
                "source_url": url,
                "license": license_note,
                "record_date": _jsonl_str(obj, "record_date", "date", "记录日期"),
                "frequency": _jsonl_str(obj, "frequency", "出现频率") or "未知",
                "severity_original": sev_raw,
                "citation_kind": _jsonl_str(obj, "citation_kind") or ("实测 LLM 评测导入" if entry_type == "observed" else "JSONL 资料导入"),
                "source_status": "",
                "status_original": "",
                "intake_version": "jsonl-eval-v1",
                "external_id": _jsonl_str(obj, "id", "external_id", "case_id"),
                "provenance": {
                    "file": filename,
                    "file_sha256": digest,
                    "sheet": "JSONL",
                    "row": row_number,
                    "external_id": _jsonl_str(obj, "id", "external_id", "case_id"),
                },
            })
        except RecursionError:
            errors.append({"sheet": "JSONL", "row": row_number, "message": "JSON 嵌套层级过多。"})
        except ValueError as exc:
            errors.append({"sheet": "JSONL", "row": row_number, "message": str(exc)})
    if not scanned:
        raise ValueError("JSONL 文件为空。")
    return _result(items, errors, ["JSONL"], [], scanned, filename, digest)
