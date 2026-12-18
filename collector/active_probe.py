"""Active challenge probing and multi-model disagreement mining.

Runs manual, strictly budgeted single-shot translations across 1-4 target models on
local challenge seeds, computes deterministic cross-model divergence + surface QA hits,
optionally invokes the GEMBA-MQM semantic judge, and (only when explicitly requested)
stores high-suspicion outputs as pending 'observed' knowledge records.
"""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urlsplit

import httpx

from .rules_engine import _check_single, _compile_detector, validate_detector
from .schema import Plan, normalized
from .secrets import reveal
from .semantic_qa import evaluate_gemba_mqm, validate_qe_url
from .taxonomy import TAXONOMY

_TAXONOMY_CODES = {t["code"] for t in TAXONOMY}

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*%?")
_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}\s]{1,40}\}\}|\{[^{}\s]{1,40}\}|%[0-9$]*[sdifux]|</?[A-Za-z][A-Za-z0-9_-]{0,24}(?:\s+[^<>]{0,80})?/?>"
)
_NEGATION_RE = re.compile(
    r"\b(?:not|never|no|cannot|can't|don't|do not|must not|without|unless)\b|不得|禁止|切勿|不要|不能|不可|请勿|严禁|未|无|不",
    re.I,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

_PROBE_DETECTORS = tuple(
    (clean, _compile_detector(clean))
    for clean in (
        validate_detector({"mode": "instruction_leakage"}),
        validate_detector({"mode": "refusal_pattern"}),
        validate_detector({"mode": "repetition_loop"}),
        validate_detector({"mode": "placeholder_mismatch"}),
        validate_detector({"mode": "number_mismatch"}),
    )
    if clean
)


def _char_trigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", str(text or "").casefold())
    if not compact:
        return set()
    if len(compact) <= 3:
        return {compact}
    return {compact[i:i + 3] for i in range(len(compact) - 2)}


def _eff_len(text: str) -> float:
    compact = "".join(str(text or "").split())
    cjk = len(_CJK_RE.findall(compact))
    return (len(compact) - cjk) + cjk * 2.2


def compute_disagreement(outputs: list[dict], source_text: str = "") -> dict:
    """Compute deterministic lexical + structural disagreement across 2+ candidate translations."""
    clean_outs = [
        {"model": str(o.get("model") or f"model-{i + 1}"), "translation": str(o.get("translation") or "").strip()}
        for i, o in enumerate(outputs or [])
        if str(o.get("translation") or "").strip()
    ]
    if len(clean_outs) < 2:
        return {
            "disagreement_score": 0.0,
            "lexical_divergence": 0.0,
            "signals": [],
            "compared_models": len(clean_outs),
        }

    grams = [_char_trigrams(o["translation"]) for o in clean_outs]
    distances = []
    for i in range(len(grams)):
        for j in range(i + 1, len(grams)):
            union = len(grams[i] | grams[j])
            inter = len(grams[i] & grams[j])
            distances.append(1.0 - (inter / union) if union else 0.0)
    lexical_div = sum(distances) / len(distances) if distances else 0.0

    signals = []
    bonus = 0.0
    num_sets = [Counter(re.sub(r",(?=\d{3}\b)", "", t) for t in _NUMBER_RE.findall(o["translation"])) for o in clean_outs]
    if any(ns != num_sets[0] for ns in num_sets[1:]):
        signals.append("数值/百分比分歧")
        bonus += 0.25

    ph_sets = [Counter(_PLACEHOLDER_RE.findall(o["translation"])) for o in clean_outs]
    if any(ps != ph_sets[0] for ps in ph_sets[1:]):
        signals.append("占位符/标签分歧")
        bonus += 0.25

    neg_flags = [bool(_NEGATION_RE.search(o["translation"])) for o in clean_outs]
    if len(set(neg_flags)) > 1:
        signals.append("否定极性分歧")
        bonus += 0.30

    lengths = [max(1.0, _eff_len(o["translation"])) for o in clean_outs]
    if max(lengths) / min(lengths) >= 1.8:
        signals.append("译文长度显著分歧（疑似漏译/增译）")
        bonus += 0.20

    if lexical_div >= 0.55:
        signals.append("多模型用词/语义显著分歧")

    score = min(1.0, round(lexical_div * 0.65 + bonus, 4))
    return {
        "disagreement_score": score,
        "lexical_divergence": round(lexical_div, 4),
        "signals": signals,
        "compared_models": len(clean_outs),
    }


def _same_origin(url_a: str, url_b: str) -> bool:
    a, b = urlsplit((url_a or "").strip()), urlsplit((url_b or "").strip())
    return (a.scheme.lower(), (a.hostname or "").lower(), a.port) == (b.scheme.lower(), (b.hostname or "").lower(), b.port)


_MAX_PROBE_CHARS = 4000


def _validate_probe_length(text: str) -> None:
    if len(text) > _MAX_PROBE_CHARS:
        raise ValueError(f"探针原文不能超过 {_MAX_PROBE_CHARS} 字符，请缩短原文后再试。")


def translate_once(target_cfg: dict, source_text: str, source_lang: str, target_lang: str) -> str:
    """Single-shot translation call using the configured model protocol."""
    from . import hs_connect
    _validate_probe_length(source_text)
    model = str(target_cfg.get("model") or "").strip()
    if not model:
        raise ValueError("探针目标缺少模型名称。")
    base_url = validate_qe_url(target_cfg.get("base_url") or "")
    headers = {"Content-Type": "application/json"}
    key = reveal(target_cfg)
    if key:
        headers["Authorization"] = "Bearer " + key
    token_param = target_cfg.get("token_parameter") or "max_tokens"
    messages = [
        {
            "role": "system",
            "content": (
                f"Translate the user's text faithfully from {source_lang or 'source'} into {target_lang or 'target'}. "
                "Return ONLY the translation with no explanation."
            ),
        },
        {"role": "user", "content": source_text},
    ]
    payload = {"model": model, "messages": messages, token_param: min(int(target_cfg.get("max_output_tokens") or 1200), 1200)}
    endpoint, headers, payload = hs_connect.prepare(base_url, headers, payload)
    try:
        with httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=False, trust_env=False) as client:
            resp = client.post(endpoint, headers=headers, json=payload)
            if resp.status_code != 200:
                raise ValueError(f"模型 {model} 返回 HTTP {resp.status_code}（不自动重试）。")
            body = hs_connect.as_chat(resp.json())
            choice = body["choices"][0]
            if choice.get("finish_reason") not in (None, "stop") or choice.get("message", {}).get("refusal"):
                raise ValueError(f"模型 {model} 拒绝或截断。")
            text = str(choice["message"].get("content") or "").strip()
            if not text:
                raise ValueError(f"模型 {model} 返回空译文。")
            return text
    except httpx.HTTPError as exc:
        raise ValueError(f"模型 {model} 连接失败或超时（不自动重试）。") from exc
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"模型 {model} 响应格式无效。") from exc


def _resolve_target(raw_target: dict, default_settings: dict) -> dict:
    model = str(raw_target.get("model") or "").strip()
    if not model or len(model) > 200:
        raise ValueError("每个探针目标须提供有效的 model 名称。")
    base_url = str(raw_target.get("base_url") or default_settings.get("base_url") or "").strip()
    if not base_url:
        raise ValueError("请提供探针目标 base_url 或先配置默认模型地址。")
    base_url = validate_qe_url(base_url)
    key_env = str(raw_target.get("key_env") or "").strip()
    if key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
        raise ValueError("探针目标 key_env 名称无效。")
    # Never forward saved DPAPI secret to a different host!
    same_host = bool(default_settings.get("base_url")) and _same_origin(default_settings["base_url"], base_url)
    return {
        "model": model,
        "base_url": base_url,
        "key_env": key_env or (default_settings.get("key_env", "") if same_host else ""),
        "secret": default_settings.get("secret", "") if same_host and not key_env else "",
        "token_parameter": str(raw_target.get("token_parameter") or default_settings.get("token_parameter") or "max_tokens"),
        "max_output_tokens": int(default_settings.get("max_output_tokens") or 1200),
    }


def run_active_probe(
    knowledge,
    *,
    seeds: list[dict],
    targets: list[dict],
    settings: dict,
    disagreement_threshold: float = 0.45,
    max_probes: int = 5,
    run_semantic_judge: bool = False,
    save_observed: bool = False,
    translate_fn=None,
    judge_fn=None,
) -> dict:
    """Execute bounded active probing on challenge seeds across 1-4 models and surface high-suspicion errors."""
    if not targets or len(targets) > 4:
        raise ValueError("请配置 1 到 4 个待探测模型。")
    if not 0.05 <= float(disagreement_threshold) <= 0.95:
        raise ValueError("分歧度阈值须在 0.05 到 0.95 之间。")
    budget = max(1, min(int(max_probes or 5), 20))
    resolved_targets = [_resolve_target(t, settings or {}) for t in targets]
    translator = translate_fn or translate_once
    judge = judge_fn or evaluate_gemba_mqm

    # Validate the entire selected batch before making a paid call or saving a result.
    selected_seeds = []
    for seed in seeds or []:
        src = str(seed.get("source_text") or "").strip()
        if not src:
            continue
        _validate_probe_length(src)
        raw_pair = re.sub(r"(?:->|→)", ">", str(seed.get("pair") or "").strip())
        pair = Plan.pairs([raw_pair])[0]
        selected_seeds.append((seed, src, pair))
        if len(selected_seeds) >= budget:
            break
    results, errors = [], []
    flagged_total = 0
    saved_count = 0

    for idx, (seed, src, pair) in enumerate(selected_seeds):
        src_lang, tgt_lang = pair.split(">", 1)
        outputs = []
        for target in resolved_targets:
            try:
                translation = translator(target, src, src_lang, tgt_lang)
            except ValueError as exc:
                errors.append({"seed_id": seed.get("seed_id") or f"seed-{idx + 1}", "model": target["model"], "message": str(exc)})
                continue
            det_hits = [clean["mode"] for clean, comp in _PROBE_DETECTORS if _check_single(clean, src, translation, comp)]
            outputs.append({
                "model": target["model"],
                "translation": translation,
                "deterministic_hits": det_hits,
                "semantic_verdict": None,
            })

        disagreement = compute_disagreement(outputs, src)
        any_det = any(o["deterministic_hits"] for o in outputs)
        high_disagreement = disagreement["disagreement_score"] >= float(disagreement_threshold)

        # Optional semantic judge on suspicious outputs (or all outputs when single-model probe + judge enabled)
        if run_semantic_judge and outputs and (high_disagreement or any_det or len(outputs) == 1):
            judge_items = [
                {"id": f"{idx}-{position}", "pair": pair, "source_text": src, "translated_text": o["translation"]}
                for position, o in enumerate(outputs)
            ]
            jrep = judge(settings, judge_items, max_calls=len(judge_items))
            by_id = {r["id"]: r for r in jrep.get("results") or []}
            for o, item in zip(outputs, judge_items):
                o["semantic_verdict"] = by_id.get(item["id"])
            for jerr in jrep.get("errors") or []:
                errors.append({"seed_id": seed.get("seed_id") or f"seed-{idx + 1}", "model": "judge", "message": jerr.get("message", "")})

        any_sem = any((o.get("semantic_verdict") or {}).get("flagged") for o in outputs)
        is_flagged = high_disagreement or any_det or any_sem
        if is_flagged:
            flagged_total += 1

        saved_ids = []
        if save_observed and is_flagged and knowledge is not None:
            # Older generated seeds included the unmodified base translation.
            reference = str(seed.get("reference_hint") or "")
            if seed.get("synthetic") and seed.get("base_source_text") and seed["base_source_text"] != src:
                reference = ""
            for o in outputs:
                sem = o.get("semantic_verdict") or {}
                suspicious_out = bool(o["deterministic_hits"] or sem.get("flagged") or high_disagreement)
                if not suspicious_out:
                    continue
                reasons = []
                if disagreement["signals"]:
                    reasons.append("多模型分歧：" + "、".join(disagreement["signals"]))
                if o["deterministic_hits"]:
                    reasons.append("确定性命中：" + "、".join(o["deterministic_hits"]))
                if sem.get("rationale"):
                    reasons.append("语义裁判：" + sem["rationale"])
                alt = next((x["translation"] for x in outputs if x["model"] != o["model"] and normalized(x["translation"]) != normalized(o["translation"])), "")
                raw_code = str(sem.get("taxonomy_code") or seed.get("taxonomy_code") or "").strip()
                valid_code = raw_code if raw_code in _TAXONOMY_CODES else ""
                saved = knowledge.add_observed({
                    "pair": pair,
                    "domain": str(seed.get("domain") or "general"),
                    "model_reported": o["model"],
                    "source_text": src,
                    "translated_text": o["translation"],
                    "corrected_text": reference,
                    "taxonomy_code": valid_code,
                    "error_l2": "" if valid_code else raw_code,
                    "explanation": "；".join(reasons) + (f"（对照模型译文：{alt[:200]}）" if alt else ""),
                    "prevention": str(seed.get("expected_trap") or ""),
                    "context": f"主动对抗探针 · 变异类型：{seed.get('mutation_type') or 'custom'}",
                    "error_spans": list(sem.get("error_spans") or []),
                    "severity": str(sem.get("severity") or ("major" if o["deterministic_hits"] else "unknown")),
                    "severity_original": str(sem.get("severity") or "待复核"),
                    "source_title": "主动对抗探针（多模型分歧/语义筛查）",
                })
                saved_ids.append(saved["item"]["id"])
                if saved.get("inserted"):
                    saved_count += 1

        results.append({
            "seed_id": seed.get("seed_id") or f"seed-{idx + 1}",
            "mutation_type": seed.get("mutation_type") or "custom",
            "pair": pair,
            "source_text": src[:300],
            "expected_trap": str(seed.get("expected_trap") or ""),
            "disagreement": disagreement,
            "flagged": is_flagged,
            "outputs": outputs,
            "saved_ids": saved_ids,
        })

    return {
        "probed": len(results),
        "flagged": flagged_total,
        "saved_count": saved_count,
        "disagreement_threshold": round(float(disagreement_threshold), 3),
        "results": results,
        "errors": errors,
        "honesty": "主动对抗探针仅在手动触发与预算上限内执行（不自动重试），高分歧或命中的样本以待复核（pending）实测记录入库，须人工确认后再用于规则或评测。",
    }
