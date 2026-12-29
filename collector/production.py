"""Production-instance intake. These rows never become training cases."""
from __future__ import annotations

import hashlib
import re

from .schema import Plan

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"'<>|]+|\\\\[A-Za-z0-9._$-]+[\\/][^\s\"'<>|]+|"
    r"/(?:home|Users|workspace|tmp|var|opt|etc|mnt|Volumes|private)/[^\s\"']+)"
)
_SECRET = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|Bearer\s+[A-Za-z0-9._-]{16,})\b", re.I)

PRODUCTION_APPROVALS = {"pending": "待复核", "approved": "已核对", "archived": "已归档"}
PRODUCTION_RULE_MAX_UTF16 = 2000


def utf16_len(value: str) -> int:
    return len(str(value or "").encode("utf-16-le")) // 2


def _split_utf16_chunks(text: str, max_units: int = 1960) -> list[str]:
    """Split text cleanly by UTF-16 code units without breaking characters or surrogate pairs."""
    if utf16_len(text) <= max_units:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_units = 0
    for ch in text:
        units = 2 if ord(ch) > 0xFFFF else 1
        if cur and cur_units + units > max_units:
            chunks.append("".join(cur))
            cur = [ch]
            cur_units = units
        else:
            cur.append(ch)
            cur_units += units
    if cur:
        chunks.append("".join(cur))
    return chunks


def normalize_production_pair(language_pair: str = "") -> str:
    raw = re.sub(r"(?:->|→)", ">", str(language_pair or "").strip())
    if not raw:
        return ""
    return Plan.pairs([raw])[0]


def strip_preview(text: str, names: list[str] | None = None) -> dict:
    raw = str(text or "")
    found = []

    def replace(pattern, label, value):
        mask = "[" + label + "]"
        cleaned, count = pattern.subn(mask, value)
        found.extend({"kind": label, "value": mask} for _ in range(count))
        return cleaned

    cleaned = replace(_SECRET, "密钥", raw)
    cleaned = replace(_EMAIL, "邮箱", cleaned)
    cleaned = replace(_PATH, "路径", cleaned)
    # Sort longest-first so "Acme Corp" is masked whole before "Acme", and match case-insensitively.
    tokens = sorted(
        dict.fromkeys(str(name or "").strip() for name in (names or []) if len(str(name or "").strip()) >= 2),
        key=lambda item: (-len(item), item.casefold()),
    )
    for token in tokens:
        cleaned = replace(re.compile(re.escape(token), re.I), "客户名", cleaned)
    return {
        "text": cleaned,
        "redactions": found,
        "committed": False,
        "over_limit": utf16_len(cleaned.strip()) > PRODUCTION_RULE_MAX_UTF16,
        "honesty": "确认前不写入。生产实例不进入训练导出。",
    }


def production_record(
    preview: dict,
    *,
    confirmed: bool,
    language_pair: str = "",
    names: list[str] | None = None,
) -> dict:
    if not confirmed:
        raise ValueError("请先确认脱敏预览，再写入。")
    if not isinstance(preview, dict) or "text" not in preview:
        raise ValueError("缺少预览。")
    # Re-apply deterministic sanitization so tampered or stale client payloads cannot store raw PII/paths.
    verified = strip_preview(str(preview.get("text") or ""), names)
    cleaned = verified["text"].strip()
    if not cleaned:
        raise ValueError("生产实例内容不能为空。")
    pair = normalize_production_pair(language_pair)
    return {
        "instance_kind": "production",
        "status": PRODUCTION_APPROVALS["pending"],
        "approval": "pending",
        "text": cleaned,
        "language_pair": pair[:40],
        "purpose": "人工清单",
        "boundary": "不能据此自动判定",
        "version": 1,
        "reviewer": "",
        "review_note": "",
        "fingerprint": hashlib.sha256((pair + "\n" + cleaned).encode() if pair else cleaned.encode()).hexdigest(),
    }


def checklist_package(
    records: list[dict],
    *,
    only_approved: bool = False,
    language_pair: str = "",
) -> dict:
    pair_filter = normalize_production_pair(language_pair) if str(language_pair or "").strip() else ""
    rules = []
    for record in records or []:
        approval = record.get("approval", "pending")
        if approval == "archived":
            continue
        if only_approved and approval != "approved":
            continue
        if pair_filter and str(record.get("language_pair") or "").lower() != pair_filter:
            continue
        text = str(record.get("text") or "").strip()
        if not text:
            continue
        base_status = "approved" if approval == "approved" else "candidate"
        parts = _split_utf16_chunks(text, 1960) if utf16_len(text) > PRODUCTION_RULE_MAX_UTF16 else [text]
        total_parts = len(parts)
        for part_idx, part in enumerate(parts, 1):
            index = len(rules) + 1
            rule_text = f"[第 {part_idx}/{total_parts} 段] {part}" if total_parts > 1 else part
            rule = {
                "id": "production-" + str(index),
                "text": rule_text,
                "status": base_status,
                "enabled": False,
                "useInQA": False,
                "useInTranslate": False,
                "category": "delivery",
                "purpose": "人工清单",
            }
            if record.get("language_pair"):
                rule["languagePair"] = record["language_pair"]
            rules.append(rule)
    return {
        "format": "lm-linguistic-rules",
        "version": 1,
        "purpose": "人工清单",
        "sets": [{
            "id": "production-checklist",
            "name": "生产实例人工清单",
            "enabled": False,
            "rules": rules,
        }],
        "honesty": "不能据此自动判定。交给 QATrans 时默认是人工清单，不是确定性检查。",
    }
