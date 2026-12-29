"""Engineering-oriented rule exports: Prompt Guardrail Pack, Rule Spec, and Eval Pairs.

These exports complement (never alter) existing CSV/JSONL/training/checklist contracts.
"""
from __future__ import annotations

import json
from collections import defaultdict

from .datasets import json_lines
from .schema import normalized, now
from .taxonomy import MITIGATION_LAYERS, classify_case, recommended_layers


def build_prompt_pack(rules: list[dict], *, fmt: str = "md", only_active: bool = False) -> tuple[bytes, str, str]:
    """Generate a Prompt Engineering Guardrail Pack (Markdown or JSON) from rules."""
    selected = [
        r for r in (rules or [])
        if not r.get("stale") and r.get("status") != "retired" and (not only_active or r.get("status") == "active")
    ]
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for rule in selected:
        scope = rule.get("scope") or {}
        grouped[(scope.get("pair") or "unknown>unknown", scope.get("domain") or "通用")].append(rule)

    sections = []
    for (pair, domain), group in sorted(grouped.items()):
        ordered = sorted(group, key=lambda r: (r.get("status") != "active", -int(r.get("support_reviewed", 0)), -int(r.get("support_total", 0))))
        directives = []
        for rule in ordered:
            guidance = str(rule.get("prompt_guidance") or "").strip()
            preventions = [p for p in (rule.get("prevention_digest") or []) if str(p).strip()]
            examples = (rule.get("contrastive_examples") or [])[:3]
            directives.append({
                "rule_id": rule.get("id", ""),
                "status": rule.get("status", "draft"),
                "taxonomy_code": rule.get("taxonomy_code", ""),
                "dimension": rule.get("dimension", ""),
                "label": rule.get("label", ""),
                "mitigation_layers": rule.get("mitigation_layers") or recommended_layers(rule.get("taxonomy_code", "")),
                "prompt_guidance": guidance,
                "prevention_digest": preventions[:3],
                "check": rule.get("check", ""),
                "limitations": rule.get("limitations", ""),
                "support_total": int(rule.get("support_total", 0)),
                "support_reviewed": int(rule.get("support_reviewed", 0)),
                "models_reported": rule.get("models_reported") or {},
                "few_shot_examples": [
                    {
                        "source": ex.get("source_text", ""),
                        "avoid": ex.get("translated_text", ""),
                        "prefer": ex.get("corrected_text", ""),
                        "reason": ex.get("explanation", ""),
                        "status": ex.get("status", ""),
                    }
                    for ex in examples
                ],
            })
        sections.append({"pair": pair, "domain": domain, "directives": directives})

    honesty = "本护栏参考包由本地错误知识库生成，用于辅助编写翻译 System Prompt 与 Few-shot 约束；未复核草案须人工审定后再投入生产。"
    if fmt == "json":
        payload = {
            "format": "te-prompt-pack",
            "version": 1,
            "created_at": now(),
            "only_active": bool(only_active),
            "rule_count": len(selected),
            "honesty": honesty,
            "sections": sections,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"), "application/json", "translation-prompt-pack.json"

    lines = [
        "# LLM 翻译 Prompt 改进护栏参考包",
        "",
        f"> 生成时间：{now()} | 收录规则：{len(selected)} 条 | 范围：{'仅已启用规则' if only_active else '含草案与已启用规则'}",
        f"> 边界说明：{honesty}",
        "",
    ]
    if not sections:
        lines.append("（当前筛选范围内没有可导出的规则。）")
    for sec in sections:
        lines.append(f"## 语言对 `{sec['pair']}` · 领域：{sec['domain']}")
        lines.append("")
        for idx, item in enumerate(sec["directives"], 1):
            status_tag = "已启用" if item["status"] == "active" else "草案"
            lines.append(f"### {idx}. [{status_tag}] {item['label']}（`{item['taxonomy_code']}` · 依据 {item['support_reviewed']}/{item['support_total']}）")
            if item["prompt_guidance"]:
                lines.append(f"- **Prompt 约束条款**：{item['prompt_guidance']}")
            elif item["prevention_digest"]:
                lines.append(f"- **聚合预防建议**：{'；'.join(item['prevention_digest'])}")
            else:
                lines.append(f"- **核查指引**：{item['check']}")
            if item["models_reported"]:
                top_models = "、".join(f"{m}({c})" for m, c in list(item["models_reported"].items())[:5])
                lines.append(f"- **相关记录模型（非错误率）**：{top_models}")
            lines.append(f"- **适用边界**：{item['limitations']}")
            if item["few_shot_examples"]:
                lines.append("- **正反例对照（Few-shot 参考）**：")
                for ex in item["few_shot_examples"]:
                    lines.append(f"  - 原文：`{ex['source']}`")
                    lines.append(f"    - 避免：`{ex['avoid']}`")
                    lines.append(f"    - 建议：`{ex['prefer']}`")
            lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode("utf-8"), "text/markdown; charset=utf-8", "translation-prompt-pack.md"


def build_rule_spec_package(rules: list[dict], *, knowledge=None, only_active: bool = False, with_dry_run: bool = False, conn=None) -> dict:
    """Export rules grouped by intervention layer with deterministic detectors and optional dry-run stats."""
    selected = [
        r for r in (rules or [])
        if not r.get("stale") and r.get("status") != "retired" and (not only_active or r.get("status") == "active")
    ]
    summaries = knowledge.rule_dry_run_summaries(selected, conn) if with_dry_run and knowledge is not None else {}
    by_layer: dict[str, list[str]] = {layer: [] for layer in MITIGATION_LAYERS}
    exported_rules = []
    for rule in selected:
        layers = rule.get("mitigation_layers") or recommended_layers(rule.get("taxonomy_code", ""))
        entry = {
            "id": rule.get("id", ""),
            "status": rule.get("status", "draft"),
            "scope": rule.get("scope") or {},
            "taxonomy_code": rule.get("taxonomy_code", ""),
            "dimension": rule.get("dimension", ""),
            "label": rule.get("label", ""),
            "mitigation_layers": layers,
            "prompt_guidance": rule.get("prompt_guidance", ""),
            "check": rule.get("check", ""),
            "limitations": rule.get("limitations", ""),
            "prevention_digest": rule.get("prevention_digest") or [],
            "models_reported": rule.get("models_reported") or {},
            "detector": rule.get("detector"),
            "contrastive_examples": rule.get("contrastive_examples") or [],
            "support_total": int(rule.get("support_total", 0)),
            "support_reviewed": int(rule.get("support_reviewed", 0)),
            "sources": rule.get("sources") or [],
        }
        if with_dry_run and knowledge is not None and entry["detector"]:
            entry["dry_run_summary"] = summaries.get(entry["id"])
        exported_rules.append(entry)
        for layer in layers:
            if layer in by_layer:
                by_layer[layer].append(entry["id"])

    return {
        "format": "te-rule-spec",
        "version": 1,
        "created_at": now(),
        "only_active": bool(only_active),
        "mitigation_layers": MITIGATION_LAYERS,
        "summary": {
            "total_rules": len(exported_rules),
            "active_rules": sum(1 for r in exported_rules if r["status"] == "active"),
            "with_prompt_guidance": sum(1 for r in exported_rules if str(r.get("prompt_guidance") or "").strip()),
            "with_detector": sum(1 for r in exported_rules if r.get("detector")),
        },
        "by_layer": by_layer,
        "rules": exported_rules,
        "honesty": "规则规范包用于参考实现译前/Prompt/译后检测与人工审校；检测器与离线回测指标不替代线上人工评估，不自动改写译文。",
    }


def build_eval_pairs_jsonl(cases: list[dict], knowledge_items: list[dict] | None = None) -> bytes:
    """Export reviewed (source, bad_translation, good_translation) contrastive regression pairs as JSONL."""
    rows = []
    seen = set()

    for case in cases or []:
        if case.get("instance_kind") == "production" or case.get("status") != "verified":
            continue
        src = str(case.get("source_text") or "").strip()
        bad = str(case.get("translated_text") or "").strip()
        good = str(case.get("corrected_text") or "").strip()
        if not src or not bad or not good or normalized(bad) == normalized(good):
            continue
        pair = f"{str(case.get('source_lang', 'unknown')).lower()}>{str(case.get('target_lang', 'unknown')).lower()}"
        dedup_key = (pair, normalized(src), normalized(bad), normalized(good))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        mapped = classify_case(case.get("error_type", ""))
        rows.append({
            "schema_version": 1,
            "purpose": "translation-error-eval-pairs",
            "record_source": "case",
            "id": case.get("id", ""),
            "entry_type": "reported",
            "source_lang": case.get("source_lang", "unknown"),
            "target_lang": case.get("target_lang", "unknown"),
            "pair": pair,
            "domain": case.get("content_type", "unknown"),
            "translation_origin": case.get("translation_origin", "unknown"),
            "model_name": case.get("model_name", ""),
            "error_type": case.get("error_type", "other"),
            "taxonomy_code": mapped.get("taxonomy_code", ""),
            "source_text": src,
            "bad_translation": bad,
            "good_translation": good,
            "error_analysis": case.get("error_analysis", ""),
            "prevention": case.get("prevention", ""),
        })

    for item in knowledge_items or []:
        if item.get("status") != "reviewed" or item.get("entry_type") in ("source_note", "statistical"):
            continue
        # Projected cases belong exclusively to the authoritative, filtered case selection.
        if item.get("source_case_id") or item.get("instance_kind") == "production":
            continue
        src = str(item.get("source_text") or "").strip()
        bad = str(item.get("translated_text") or "").strip()
        good = str(item.get("corrected_text") or "").strip()
        if not src or not bad or not good or normalized(bad) == normalized(good):
            continue
        pair = str(item.get("pair") or "unknown>unknown").lower()
        dedup_key = (pair, normalized(src), normalized(bad), normalized(good))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        rows.append({
            "schema_version": 1,
            "purpose": "translation-error-eval-pairs",
            "record_source": "knowledge",
            "id": item.get("id", ""),
            "entry_type": item.get("entry_type", ""),
            "source_lang": item.get("source_lang", "unknown"),
            "target_lang": item.get("target_lang", "unknown"),
            "pair": pair,
            "domain": item.get("domain", ""),
            "translation_origin": "ai" if item.get("entry_type") == "observed" else "unknown",
            "model_name": item.get("model_reported", ""),
            "error_type": item.get("error_l1", ""),
            "taxonomy_code": item.get("taxonomy_code", ""),
            "source_text": src,
            "bad_translation": bad,
            "good_translation": good,
            "error_analysis": item.get("explanation", ""),
            "prevention": item.get("prevention", ""),
        })

    return json_lines(rows)
