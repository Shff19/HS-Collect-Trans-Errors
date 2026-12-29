"""Research exports and provenance-connected, reviewed translation datasets."""
import csv
import hashlib
import io
import json
import re
import zipfile

from .schema import CONTENT_TYPES, ERROR_TYPES, ORIGINS, STATUSES, normalized, now


def safe_csv_cell(value) -> str:
    """Keep spreadsheet formulas and DDE pipes inert; JSONL preserves exact text."""
    text = str(value if value is not None else "")
    return "'" + text if re.match(r"^[\s]*[=+@|-]", text) or text.startswith(("\t", "\r", "\n")) else text


def _encoded_lines(rows):
    for row in rows:
        yield (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")


def json_lines(rows):
    return b"".join(_encoded_lines(rows))


def research_jsonl(cases):
    return json_lines({"schema_version": 1, **case} for case in cases)


def csv_export(cases):
    columns = {
        "id": "案例 ID", "source_lang": "源语言", "target_lang": "目标语言", "region": "地区",
        "source_title": "来源标题", "source_url": "来源网址", "published_date": "来源发布日期",
        "collected_at": "采集时间 UTC", "content_type": "内容类型", "translation_origin": "翻译归属",
        "tool_name": "出错工具", "model_name": "出错模型", "source_text": "原文", "translated_text": "错误译文",
        "corrected_text": "正确译文（需复核）", "error_type": "错误类型", "error_analysis": "错误原因分析",
        "prevention": "如何避免", "analysis_basis": "分析依据", "evidence_quote": "错误证据摘录",
        "attribution_quote": "归属证据摘录", "extraction_method": "提取方式", "extractor_model": "提取模型",
        "status": "复核状态", "reviewer": "复核人", "review_note": "复核说明", "evidence_urls": "所有证据网址",
    }
    translations = {"content_type": CONTENT_TYPES, "translation_origin": ORIGINS, "error_type": ERROR_TYPES,
                    "status": STATUSES, "analysis_basis": {"source": "来源观点", "suggestion": "自动建议", "manual": "人工分析"},
                    "extraction_method": {"structured": "结构化 / 标注规则", "llm": "LLM", "manual": "人工补录"}}
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(columns.values())
    for case in cases:
        row = {**case, "evidence_urls": "\n".join(dict.fromkeys(e["url"] for e in case["evidence"]))}
        writer.writerow(safe_csv_cell(translations.get(key, {}).get(row.get(key), row.get(key, ""))) for key in columns)
    return output.getvalue().encode("utf-8-sig")


def training_assignments(cases, universe=None):
    """Resolve connected groups in one pass, including links outside the selection."""
    eligible = [case for case in cases if case.get("instance_kind") != "production" and case["status"] == "verified" and case.get("corrected_text", "").strip()
                and normalized(case["corrected_text"]) != normalized(case["translated_text"])
                and "unknown" not in (case["source_lang"], case["target_lang"])]
    if not eligible:
        raise ValueError("当前范围没有已复核且填写有效正确译文的案例。")
    all_cases = universe if universe is not None else cases
    parent = {}
    def find(key):
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key
    def union(a, b):
        left, right = find(a), find(b)
        if left != right:
            parent[max(left, right)] = min(left, right)
    holdout_nodes = []
    for case in all_cases:
        if case.get("instance_kind") == "production":
            continue
        node = "case:" + case["id"]
        if case.get("holdout"):
            holdout_nodes.append(node)
        union(node, "source:" + hashlib.sha256(normalized(case["source_text"]).encode()).hexdigest())
        for evidence in case["evidence"]:
            union(node, "url:" + evidence["url"])
            union(node, "article:" + evidence["article_id"])
    # A later record can merge components. Resolve roots only after the last union.
    heldout = {find(node) for node in holdout_nodes}
    groups = sorted({find("case:" + case["id"]) for case in eligible} - heldout,
                    key=lambda value: hashlib.sha256(value.encode()).hexdigest())
    validation = set(groups[:max(1, len(groups) // 5)]) if len(groups) > 1 else set()
    assignments = []
    for case in eligible:
        group = find("case:" + case["id"])
        split = "test" if group in heldout else "validation" if group in validation else "train"
        assignments.append((case, group, split))
    return assignments


def build_training(cases, universe=None):
    return training_zip(len(cases), training_assignments(cases, universe))


def training_zip(selected_count, assignments):
    partitions = {"train": [], "validation": [], "test": []}
    provenance = []
    seen = set()
    for case, group, split in assignments:
        # Source language is part of the identity: the same text in two languages is two examples.
        key = (case["source_lang"].lower(), normalized(case["source_text"]), case["target_lang"].lower(), normalized(case["corrected_text"]))
        if key in seen:
            continue
        seen.add(key)
        partitions[split].append({"messages": [
            {"role": "system", "content": "Translate faithfully into the requested target language. Return only the translation."},
            {"role": "user", "content": json.dumps({"source_language": case["source_lang"], "target_language": case["target_lang"], "source": case["source_text"]}, ensure_ascii=False)},
            {"role": "assistant", "content": case["corrected_text"]},
        ]})
        provenance.append({"split": split, "line": len(partitions[split]), "case_id": case["id"], "group": hashlib.sha256(group.encode()).hexdigest()[:16],
                           "source_urls": list(dict.fromkeys(e["url"] for e in case["evidence"]))})
    manifest = {"schema_version": 1, "created_at": now(), "purpose": "reviewed-translation-sft",
                "selected_cases": selected_count, "eligible_cases": len(assignments), "excluded_cases": selected_count - len(assignments),
                "duplicate_targets_removed": len(assignments) - len(seen), "counts": {key: len(rows) for key, rows in partitions.items()},
                "grouping": "Shared source URLs, page snapshots and identical source texts form connected groups. Holdout propagates through the whole library, including cases outside current filters.",
                "note": "只使用人工复核的正确译文；错误译文保留在研究案例文件，不作为翻译训练的正确答案。公开可读不代表自动获得训练许可，请按来源实际授权使用。"}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        def write_lines(name, rows):
            with archive.open(name, "w") as stream:
                for line in _encoded_lines(rows):
                    stream.write(line)

        for split, rows in partitions.items():
            write_lines(split + ".jsonl", rows)
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        write_lines("provenance.jsonl", provenance)
        write_lines("reviewed-cases.jsonl", ({"schema_version": 1, **case} for case, _, _ in assignments))
    return output.getvalue()


def dpo_jsonl(cases, universe=None) -> bytes:
    """Export leakage-free DPO/ORPO preference pairs (chosen vs rejected) from verified non-production cases."""
    assignments = training_assignments(cases, universe)
    rows = []
    seen = set()
    for case, group, split in assignments:
        key = (
            case["source_lang"].lower(),
            normalized(case["source_text"]),
            case["target_lang"].lower(),
            normalized(case["corrected_text"]),
            normalized(case["translated_text"]),
        )
        if key in seen:
            continue
        seen.add(key)
        prompt_obj = {
            "source_language": case["source_lang"],
            "target_language": case["target_lang"],
            "source": case["source_text"],
        }
        rows.append({
            "schema_version": 1,
            "format": "dpo-orpo-v1",
            "split": split,
            "case_id": case["id"],
            "group": hashlib.sha256(group.encode()).hexdigest()[:16],
            "source_lang": case["source_lang"],
            "target_lang": case["target_lang"],
            "error_type": case.get("error_type", "other"),
            "severity": case.get("severity", "unknown"),
            "prompt": json.dumps(prompt_obj, ensure_ascii=False),
            "chosen": case["corrected_text"],
            "rejected": case["translated_text"],
            "source_text": case["source_text"],
            "source_urls": list(dict.fromkeys(e["url"] for e in case.get("evidence") or [])),
        })
    return json_lines(rows)
