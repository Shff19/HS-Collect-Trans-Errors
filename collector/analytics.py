"""Read-only multi-dimensional analytics for LLM translation error patterns and rule gaps.

Counts reflect collected/reviewed samples in this local database only — never
population error rates or model quality rankings.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict

from .rules_engine import DETECTOR_MODES
from .schema import ORIGINS, normalized
from .taxonomy import MITIGATION_LAYERS, TAXONOMY, recommended_layers

_TAXONOMY_BY_CODE = {item["code"]: item for item in TAXONOMY}
_UNDECLARED_MODELS = {"", "未知", "未披露", "来源未披露", "未实测", "未提供", "通用示例", "多模型对比",
                      "unknown", "n/a", "not disclosed"}


def declared_model(entry_type, value):
    """Only a reported or observed instance can contribute a named model."""
    name = normalized(value or "")
    return name if entry_type in ("observed", "reported") and name.casefold() not in _UNDECLARED_MODELS else ""


def _project(conn, kind, fields):
    paths = ",".join("'$." + field + "'" for field in fields)
    for row in conn.execute(f"SELECT json_extract(body,{paths}) FROM records WHERE kind=?", [kind]):
        yield json.loads(row[0])


def build_analytics_matrix(store, filters: dict | None = None) -> dict:
    """Compute Model x Dimension matrix, hotspots, rule engineering gaps, and layer coverage."""
    with store.connect() as conn:
        conn.execute("BEGIN")
        return _matrix(conn, filters or {})


def _matrix(conn, filters):
    only_reviewed = str(filters.get("scope") or "").strip().lower() == "reviewed"
    pair_filter = str(filters.get("pair") or "").strip().lower()
    domain_filter = str(filters.get("domain") or "").strip().lower()
    origin_filter = str(filters.get("origin") or "").strip().lower()

    case_origins: dict[str, str] = {}
    production_ids = set()
    origin_counts = {k: {"origin": k, "label": v, "total": 0, "verified": 0} for k, v in ORIGINS.items()}
    case_fields = ("id", "translation_origin", "status", "source_lang", "target_lang", "content_type", "instance_kind")
    for cid, origin, status, src_lang, tgt_lang, ctype, ikind in _project(conn, "case", case_fields):
        if ikind == "production":
            production_ids.add(cid)
            continue
        key = origin if origin in origin_counts else "unknown"
        if origin_filter:
            case_origins[cid] = key
            if key != origin_filter:
                continue
        if only_reviewed and status != "verified":
            continue
        pair = f"{str(src_lang or 'unknown').lower()}>{str(tgt_lang or 'unknown').lower()}"
        if pair_filter and pair != pair_filter:
            continue
        if domain_filter and domain_filter not in str(ctype or "").lower():
            continue
        origin_counts[key]["total"] += 1
        if status == "verified":
            origin_counts[key]["verified"] += 1

    # Use the organizer's exact group labels; similarly spelled domains may have different rules.
    rule_index: dict[tuple[str, str, str], dict] = {}
    rule_fields = ("id", "status", "scope.pair", "scope.domain", "taxonomy_code", "prompt_guidance",
                   "detector", "mitigation_layers", "stale")
    for rid, rstatus, rpair, rdomain, rcode, pguid, det, mlayers, stale in _project(conn, "knowledge_rule", rule_fields):
        if stale or rstatus == "retired":
            continue
        if pair_filter and str(rpair or "").lower() != pair_filter:
            continue
        if domain_filter and domain_filter not in str(rdomain or "").lower():
            continue
        rule_index[(rpair or "", rdomain or "", rcode or "")] = {
            "id": rid,
            "status": rstatus,
            "has_prompt_guidance": bool(str(pguid or "").strip()),
            "has_detector": bool(det),
            "mitigation_layers": mlayers if isinstance(mlayers, list) and mlayers else recommended_layers(rcode),
        }

    items_total = 0
    items_reviewed = 0
    dim_total: Counter = Counter()
    dim_reviewed: Counter = Counter()
    model_total: Counter = Counter()
    model_reviewed: Counter = Counter()
    model_dims: dict[str, Counter] = defaultdict(Counter)
    model_subtypes: dict[str, Counter] = defaultdict(Counter)
    hotspot_groups: dict[tuple[str, str, str], dict] = {}
    layer_counts: Counter = Counter()

    item_fields = ("status", "entry_type", "pair", "domain", "taxonomy_code", "dimension", "label", "model_reported", "source_case_id", "instance_kind")
    for status, etype, pair, domain, code, dim, label, model_rep, src_case_id, ikind in _project(conn, "knowledge_item", item_fields):
        if status == "deprecated" or etype in ("source_note", "statistical") or ikind == "production" or src_case_id in production_ids:
            continue
        if only_reviewed and status != "reviewed":
            continue
        pair_s = str(pair or "unknown>unknown")
        domain_s = str(domain or "")
        if pair_filter and pair_s.lower() != pair_filter:
            continue
        if domain_filter and domain_filter not in domain_s.lower():
            continue
        if origin_filter:
            # A model mentioned in research is not an attribution of the translation.
            origin = case_origins.get(src_case_id, "unknown") if src_case_id else ("ai" if etype == "observed" else "unknown")
            if origin != origin_filter:
                continue

        items_total += 1
        is_rev = status == "reviewed"
        if is_rev:
            items_reviewed += 1

        code_s = str(code or "")
        dim_s = str(dim or (_TAXONOMY_BY_CODE.get(code_s, {}).get("dimension", "未映射")))
        label_s = str(label or (_TAXONOMY_BY_CODE.get(code_s, {}).get("label", code_s or "未映射")))
        dim_total[dim_s] += 1
        if is_rev:
            dim_reviewed[dim_s] += 1

        model_s = declared_model(etype, model_rep)
        if model_s:
            model_total[model_s] += 1
            if is_rev:
                model_reviewed[model_s] += 1
            model_dims[model_s][dim_s] += 1
            if code_s:
                model_subtypes[model_s][code_s] += 1

        rinfo = rule_index.get((pair_s, domain_s, code_s))
        layers = rinfo["mitigation_layers"] if rinfo else recommended_layers(code_s)
        for layer in layers:
            if layer in MITIGATION_LAYERS:
                layer_counts[layer] += 1

        if code_s:
            hkey = (pair_s, domain_s, code_s)
            entry = hotspot_groups.get(hkey)
            if entry is None:
                entry = {
                    "pair": pair_s,
                    "domain": domain_s,
                    "taxonomy_code": code_s,
                    "dimension": dim_s,
                    "label": label_s,
                    "total": 0,
                    "reviewed": 0,
                    "rule_id": rinfo["id"] if rinfo else "",
                    "rule_status": rinfo["status"] if rinfo else "none",
                    "has_prompt_guidance": rinfo["has_prompt_guidance"] if rinfo else False,
                    "has_detector": rinfo["has_detector"] if rinfo else False,
                    "mitigation_layers": layers,
                }
                hotspot_groups[hkey] = entry
            entry["total"] += 1
            if is_rev:
                entry["reviewed"] += 1

    model_matrix = []
    for model_name, count in model_total.most_common(15):
        top_subs = [
            {
                "code": sub_code,
                "label": _TAXONOMY_BY_CODE.get(sub_code, {}).get("label", sub_code),
                "count": sub_cnt,
            }
            for sub_code, sub_cnt in model_subtypes[model_name].most_common(4)
        ]
        model_matrix.append({
            "model": model_name,
            "total": count,
            "reviewed": model_reviewed[model_name],
            "by_dimension": dict(model_dims[model_name]),
            "top_subtypes": top_subs,
        })

    dimension_breakdown = [
        {"dimension": dim, "total": cnt, "reviewed": dim_reviewed[dim]}
        for dim, cnt in dim_total.most_common()
    ]
    hotspots = sorted(
        hotspot_groups.values(),
        key=lambda row: (-row["total"], -row["reviewed"], row["pair"], row["taxonomy_code"], row["domain"]),
    )
    gap_hotspots = [row for row in hotspots if row["rule_status"] != "active" or (not row["has_prompt_guidance"] and not row["has_detector"])]
    scoped_rules = [rule for key, rule in rule_index.items() if not (only_reviewed or origin_filter) or key in hotspot_groups]

    layer_distribution = [
        {"layer": key, "label": label, "count": layer_counts[key]}
        for key, label in MITIGATION_LAYERS.items()
    ]

    return {
        "filters": {"scope": "reviewed" if only_reviewed else "all", "pair": pair_filter, "domain": domain_filter, "origin": origin_filter},
        "summary": {
            "items_total": items_total,
            "items_reviewed": items_reviewed,
            "rules_total": len(scoped_rules),
            "rules_active": sum(r["status"] == "active" for r in scoped_rules),
            "rules_with_prompt": sum(r["has_prompt_guidance"] for r in scoped_rules),
            "rules_with_detector": sum(r["has_detector"] for r in scoped_rules),
            "rules_engineered": sum(r["has_prompt_guidance"] or r["has_detector"] for r in scoped_rules),
            "distinct_models": len(model_total),
        },
        "origin_breakdown": list(origin_counts.values()),
        "dimension_breakdown": dimension_breakdown,
        "model_matrix": model_matrix,
        "hotspots": hotspots[:25],
        "rule_gaps": gap_hotspots[:15],
        "layer_distribution": layer_distribution,
        "mitigation_layers": MITIGATION_LAYERS,
        "detector_modes": DETECTOR_MODES,
        "honesty": "统计仅反映当前已收录/已复核样本数量，不代表任何模型的真实错误率或全网总体分布。",
    }
