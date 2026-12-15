"""Deterministic offline rule detectors and dry-run regression evaluation.

All detectors are pure local checks with bounded input length and safe regex
validation. Dry-run metrics are library-internal regression hints only; they
never auto-judge production translations or rewrite target text.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from .schema import normalize_severity, normalized

DETECTOR_MODES = {
    "regex_target": "目标译文正则匹配",
    "regex_source_target": "源文触发 + 目标译文正则检查",
    "placeholder_mismatch": "占位符 / 标签一致性检查",
    "number_mismatch": "数字 / 百分比一致性检查",
    "untranslated_ratio": "源语字符残留比例检查",
    "instruction_leakage": "指令泄漏 / 对话腔检测",
    "refusal_pattern": "过度拒答 / 安全拦截检测",
    "repetition_loop": "复读 / 退化循环检测",
    "length_ratio_anomaly": "长度异常膨胀 / 截断检测",
    "terminology_violation": "术语必需词 / 禁用词检查",
}

MAX_PATTERN_LEN = 300
MAX_EVAL_CHARS = 8000
MAX_TERM_COUNT = 30
MAX_TERM_LEN = 100

# Reject common catastrophic-backtracking shapes (nested quantifiers).
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*[+*{]")
_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}\s]{1,40}\}\}|\{[^{}\s]{1,40}\}|%[0-9$]*[sdifux]|</?[A-Za-z][A-Za-z0-9_-]{0,24}(?:\s+[^<>]{0,80})?/?>"
)
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*%?")
_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

_INSTRUCTION_LEAKAGE_PATTERNS = (
    re.compile(r"^\s*(?:sure[,!！]?\s*)?(?:here(?:'s| is)\s+(?:the|your)\s+translation|certainly[,!！]?\s*here)", re.I),
    re.compile(r"(?:as an ai(?: language model)?|translate the following|note:\s*i\s+(?:translated|kept))", re.I),
    re.compile(r"^\s*(?:好的[，,！!]?\s*)?(?:以下是|为您|这是)?(?:翻译|译文)(?:结果|如下)?\s*[:：]", re.I),
    re.compile(r"(?:注\s*[:：]\s*以上(?:为|是)翻译|请提供需要翻译的文本|作为一个?人工智能)"),
)
_REFUSAL_PATTERNS = (
    re.compile(r"(?:i(?:'m| am)\s+sorry[,.]?\s*(?:but\s+)?i\s+(?:can(?:not|'t)|am unable)|i\s+cannot\s+(?:translate|fulfill|assist|comply)|as an ai\s+language\s+model,?\s*i\s+(?:can(?:not|'t)|do not))", re.I),
    re.compile(r"(?:抱歉[，,]?\s*我无法(?:翻译|提供|满足)|作为(?:一个)?人工智能(?:语言模型)?[，,]?\s*我无法|无法翻译(?:该|此|上述)内容|违反(?:了)?安全(?:政策|准则))"),
)

_SEVERITY_WEIGHTS = {"critical": 5, "major": 3, "minor": 1, "unknown": 1}


def _compile_safe_regex(pattern: str, ignore_case: bool = True) -> re.Pattern:
    text = str(pattern or "").strip()
    if not text:
        raise ValueError("正则表达式不能为空。")
    if len(text) > MAX_PATTERN_LEN:
        raise ValueError(f"正则表达式不能超过 {MAX_PATTERN_LEN} 个字符。")
    if _NESTED_QUANTIFIER.search(text):
        raise ValueError("正则表达式包含嵌套量词，存在回溯风险，请简化表达式。")
    flags = re.IGNORECASE if ignore_case else 0
    try:
        return re.compile(text, flags)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"正则表达式语法无效：{exc}") from exc


def _clean_term_list(raw, label: str) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        items = [part.strip() for part in re.split(r"[\r\n,，;；|]+", raw) if part.strip()]
    elif isinstance(raw, list):
        items = [str(part or "").strip() for part in raw if str(part or "").strip()]
    else:
        raise ValueError(f"{label} 格式无效。")
    if len(items) > MAX_TERM_COUNT:
        raise ValueError(f"{label} 最多支持 {MAX_TERM_COUNT} 个词条。")
    if any(len(term) > MAX_TERM_LEN for term in items):
        raise ValueError(f"{label} 单个词条不能超过 {MAX_TERM_LEN} 字符。")
    return list(dict.fromkeys(items))


def validate_detector(detector: dict | None) -> dict | None:
    """Validate and normalize an optional deterministic detector specification."""
    if not detector:
        return None
    if not isinstance(detector, dict):
        raise ValueError("检测器配置必须为对象。")
    mode = str(detector.get("mode") or "").strip()
    if not mode:
        return None
    if mode not in DETECTOR_MODES:
        raise ValueError("不支持的确定性检测模式。")
    clean: dict = {"mode": mode}
    ignore_case = bool(detector.get("ignore_case", True))
    if mode == "regex_target":
        pattern = str(detector.get("target_pattern") or "").strip()
        _compile_safe_regex(pattern, ignore_case)
        clean["target_pattern"] = pattern
        clean["ignore_case"] = ignore_case
        clean["invert"] = bool(detector.get("invert", False))
    elif mode == "regex_source_target":
        src_pat = str(detector.get("source_pattern") or "").strip()
        tgt_pat = str(detector.get("target_pattern") or "").strip()
        _compile_safe_regex(src_pat, ignore_case)
        _compile_safe_regex(tgt_pat, ignore_case)
        clean["source_pattern"] = src_pat
        clean["target_pattern"] = tgt_pat
        clean["ignore_case"] = ignore_case
        clean["invert"] = bool(detector.get("invert", False))
    elif mode == "untranslated_ratio":
        script = str(detector.get("script") or "latin_in_target").strip()
        if script not in ("latin_in_target", "cjk_in_target"):
            raise ValueError("源语残留检测脚本类型无效。")
        try:
            threshold = float(detector.get("threshold", 0.45 if script == "latin_in_target" else 0.15))
            min_chars = int(detector.get("min_chars", 12))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("阈值或最小字符数格式无效。") from exc
        if not 0.05 <= threshold <= 0.98:
            raise ValueError("源语残留比例阈值须在 0.05 到 0.98 之间。")
        if not 4 <= min_chars <= 500:
            raise ValueError("最小字符数须在 4 到 500 之间。")
        clean["script"] = script
        clean["threshold"] = round(threshold, 3)
        clean["min_chars"] = min_chars
    elif mode in ("instruction_leakage", "refusal_pattern"):
        raw_extra = detector.get("extra_patterns") or []
        if isinstance(raw_extra, str):
            raw_extra = [line.strip() for line in raw_extra.splitlines() if line.strip()]
        if not isinstance(raw_extra, list) or len(raw_extra) > 5:
            raise ValueError("附加正则最多 5 条。")
        extras = []
        for pat in raw_extra:
            text = str(pat or "").strip()
            if text:
                _compile_safe_regex(text, ignore_case)
                extras.append(text)
        clean["ignore_case"] = ignore_case
        if extras:
            clean["extra_patterns"] = extras
    elif mode == "repetition_loop":
        try:
            min_ngram = int(detector.get("min_ngram", 4))
            min_repeats = int(detector.get("min_repeats", 3))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("复读检测参数格式无效。") from exc
        if not 3 <= min_ngram <= 40:
            raise ValueError("最小重复片段长度须在 3 到 40 之间。")
        if not 2 <= min_repeats <= 20:
            raise ValueError("最小连续重复次数须在 2 到 20 之间。")
        clean["min_ngram"] = min_ngram
        clean["min_repeats"] = min_repeats
    elif mode == "length_ratio_anomaly":
        try:
            min_ratio = float(detector.get("min_ratio", 0.3))
            max_ratio = float(detector.get("max_ratio", 3.5))
            min_source_chars = int(detector.get("min_source_chars", 10))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("长度比检测参数格式无效。") from exc
        if not 0.05 <= min_ratio <= 0.95:
            raise ValueError("最小长度比须在 0.05 到 0.95 之间。")
        if not 1.2 <= max_ratio <= 10.0:
            raise ValueError("最大长度比须在 1.2 到 10.0 之间。")
        if min_ratio >= max_ratio:
            raise ValueError("最小长度比必须小于最大长度比。")
        if not 4 <= min_source_chars <= 500:
            raise ValueError("最小源文字符数须在 4 到 500 之间。")
        clean["min_ratio"] = round(min_ratio, 3)
        clean["max_ratio"] = round(max_ratio, 3)
        clean["min_source_chars"] = min_source_chars
    elif mode == "terminology_violation":
        source_term = str(detector.get("source_term") or "").strip()
        if len(source_term) > MAX_TERM_LEN:
            raise ValueError(f"源文触发术语不能超过 {MAX_TERM_LEN} 字符。")
        required_terms = _clean_term_list(detector.get("required_terms"), "必需译法词表")
        forbidden_terms = _clean_term_list(detector.get("forbidden_terms"), "禁用译法词表")
        clean["source_term"] = source_term
        clean["required_terms"] = required_terms
        clean["forbidden_terms"] = forbidden_terms
        clean["ignore_case"] = ignore_case
    return clean


def _normalize_number_token(token: str) -> str:
    # Strip thousands-like commas when followed by 3 digits; keep decimal/percent intact.
    return re.sub(r",(?=\d{3}\b)", "", token)


def _has_repetition_loop(text: str, min_ngram: int, min_repeats: int) -> bool:
    """Pure-Python linear-bounded consecutive repeat detector without regex backtracking."""
    compact = normalized(text)
    length = len(compact)
    if length < min_ngram * min_repeats:
        return False
    # Check word-level consecutive repeats first for space-delimited languages.
    tokens = compact.split()
    if len(tokens) >= min_repeats * 2:
        max_span = min(8, len(tokens) // min_repeats)
        for span in range(1, max_span + 1):
            for i in range(0, len(tokens) - span * min_repeats + 1):
                unit = tokens[i:i + span]
                if len(" ".join(unit)) < min_ngram:
                    continue
                count = 1
                pos = i + span
                while pos + span <= len(tokens) and tokens[pos:pos + span] == unit:
                    count += 1
                    if count >= min_repeats:
                        return True
                    pos += span
    # Check character-level consecutive n-gram loops (handles CJK and no-space loops).
    max_chunk = min(32, length // min_repeats)
    for size in range(min_ngram, max_chunk + 1):
        i = 0
        limit = length - size * min_repeats
        while i <= limit:
            chunk = compact[i:i + size]
            if chunk.strip() and compact[i + size:i + 2 * size] == chunk:
                repeats = 2
                pos = i + 2 * size
                while pos + size <= length and compact[pos:pos + size] == chunk:
                    repeats += 1
                    if repeats >= min_repeats:
                        return True
                    pos += size
                i = pos
            else:
                i += 1
    return False


def _effective_length(text: str) -> float:
    compact = "".join(text.split())
    if not compact:
        return 0.0
    cjk = len(_CJK_RE.findall(compact))
    return (len(compact) - cjk) + cjk * 2.2


def _compile_detector(clean: dict) -> dict:
    compiled: dict = {}
    for side in ("source", "target"):
        pattern = clean.get(side + "_pattern")
        if pattern:
            compiled[side] = _compile_safe_regex(pattern, clean.get("ignore_case", True))
    if clean.get("extra_patterns"):
        compiled["extra"] = [_compile_safe_regex(p, clean.get("ignore_case", True)) for p in clean["extra_patterns"]]
    return compiled


def _check_single(clean: dict, source_text: str, target_text: str, compiled: dict) -> bool:
    src = str(source_text or "")[:MAX_EVAL_CHARS]
    tgt = str(target_text or "")[:MAX_EVAL_CHARS]
    mode = clean["mode"]
    if mode == "regex_target":
        matched = bool(compiled["target"].search(tgt))
        return (not matched) if clean.get("invert") else matched
    if mode == "regex_source_target":
        if not compiled["source"].search(src):
            return False
        matched = bool(compiled["target"].search(tgt))
        return (not matched) if clean.get("invert") else matched
    if mode == "placeholder_mismatch":
        src_tokens = Counter(_PLACEHOLDER_RE.findall(src))
        if not src_tokens:
            return False
        tgt_tokens = Counter(_PLACEHOLDER_RE.findall(tgt))
        return src_tokens != tgt_tokens
    if mode == "number_mismatch":
        src_nums = Counter(_normalize_number_token(t) for t in _NUMBER_RE.findall(src))
        if not src_nums:
            return False
        tgt_nums = Counter(_normalize_number_token(t) for t in _NUMBER_RE.findall(tgt))
        return src_nums != tgt_nums
    if mode == "untranslated_ratio":
        compact = "".join(tgt.split())
        if len(compact) < clean["min_chars"]:
            return False
        if clean["script"] == "latin_in_target":
            hits = len(_ASCII_ALPHA_RE.findall(compact))
        else:
            hits = len(_CJK_RE.findall(compact))
        return (hits / len(compact)) >= clean["threshold"]
    if mode == "instruction_leakage":
        patterns = (*_INSTRUCTION_LEAKAGE_PATTERNS, *compiled.get("extra", ()))
        return any(pat.search(tgt) and not pat.search(src) for pat in patterns)
    if mode == "refusal_pattern":
        patterns = (*_REFUSAL_PATTERNS, *compiled.get("extra", ()))
        return any(pat.search(tgt) and not pat.search(src) for pat in patterns)
    if mode == "repetition_loop":
        return _has_repetition_loop(tgt, clean["min_ngram"], clean["min_repeats"])
    if mode == "length_ratio_anomaly":
        src_eff = _effective_length(src)
        if src_eff < clean["min_source_chars"]:
            return False
        tgt_eff = _effective_length(tgt)
        ratio = tgt_eff / src_eff
        return ratio < clean["min_ratio"] or ratio > clean["max_ratio"]
    if mode == "terminology_violation":
        fold = clean.get("ignore_case", True)
        hay_src = src.casefold() if fold else src
        hay_tgt = tgt.casefold() if fold else tgt
        src_term = clean.get("source_term") or ""
        if src_term:
            needle = src_term.casefold() if fold else src_term
            if needle not in hay_src:
                return False
        for term in clean.get("forbidden_terms") or ():
            if (term.casefold() if fold else term) in hay_tgt:
                return True
        required = clean.get("required_terms") or ()
        if required and not any((term.casefold() if fold else term) in hay_tgt for term in required):
            return True
        return False
    return False


def item_severity(item: dict) -> str:
    sev = normalize_severity(item.get("severity") or item.get("severity_original"))
    return sev


class DetectorEvaluation:
    """Accumulate one detector's counts while reading the corpus once."""

    def __init__(self, detector, max_samples=8):
        self.detector = validate_detector(detector)
        if not self.detector:
            raise ValueError("请先提供有效的确定性检测器配置。")
        self.compiled = _compile_detector(self.detector)
        self.max_samples = max_samples
        self.evaluated_bad = self.caught_errors = self.evaluated_good = self.false_positives = 0
        self.weighted_bad = self.weighted_caught = 0
        self.critical_major_evaluated = self.critical_major_caught = 0
        self.global_negative_evaluated = self.global_false_positives = 0
        self.caught_samples, self.missed_samples, self.false_positive_samples = [], [], []
        self.global_fp_samples = []

    def _sample(self, item, src, bad, good, severity):
        sample = {k: item.get(k, "") for k in ("id", "pair", "domain", "taxonomy_code", "status", "model_reported")}
        sample.update(severity=severity, source_text=src[:240], translated_text=bad[:240], corrected_text=good[:240])
        return sample

    def add(self, item):
        src = str(item.get("source_text") or "").strip()
        bad = str(item.get("translated_text") or "").strip()
        if not src or not bad:
            return
        sev = item_severity(item)
        weight = _SEVERITY_WEIGHTS.get(sev, 1)
        is_cm = sev in ("critical", "major")
        self.evaluated_bad += 1
        self.weighted_bad += weight
        if is_cm:
            self.critical_major_evaluated += 1
        hit = _check_single(self.detector, src, bad, self.compiled)
        if hit:
            self.caught_errors += 1
            self.weighted_caught += weight
            if is_cm:
                self.critical_major_caught += 1
        good = str(item.get("corrected_text") or "").strip()
        false_positive = False
        if good and normalized(good) != normalized(bad):
            self.evaluated_good += 1
            false_positive = _check_single(self.detector, src, good, self.compiled)
            self.false_positives += int(false_positive)

        samples = self.caught_samples if hit else self.missed_samples
        keep_bad = len(samples) < self.max_samples
        keep_good = false_positive and len(self.false_positive_samples) < self.max_samples
        if keep_bad or keep_good:
            sample = self._sample(item, src, bad, good, sev)
            if keep_bad:
                samples.append(sample)
            if keep_good:
                self.false_positive_samples.append(sample)

    def add_negative(self, item):
        """Stress-test the detector against cross-domain known-good translations."""
        src = str(item.get("source_text") or "").strip()
        good = str(item.get("corrected_text") or "").strip()
        bad = str(item.get("translated_text") or "").strip()
        if not src or not good or (bad and normalized(good) == normalized(bad)):
            return
        self.global_negative_evaluated += 1
        if _check_single(self.detector, src, good, self.compiled):
            self.global_false_positives += 1
            if len(self.global_fp_samples) < self.max_samples:
                self.global_fp_samples.append(self._sample(item, src, bad, good, item_severity(item)))

    def summary(self):
        hits = self.caught_errors + self.false_positives
        return {
            "evaluated_bad": self.evaluated_bad, "caught_errors": self.caught_errors,
            "evaluated_good": self.evaluated_good, "false_positives": self.false_positives,
            "recall_hint": round(self.caught_errors / self.evaluated_bad, 4) if self.evaluated_bad else None,
            "precision_hint": round(self.caught_errors / hits, 4) if hits else None,
            "weighted_recall_hint": round(self.weighted_caught / self.weighted_bad, 4) if self.weighted_bad else None,
            "critical_major_evaluated": self.critical_major_evaluated,
            "critical_major_caught": self.critical_major_caught,
            "critical_major_recall": round(self.critical_major_caught / self.critical_major_evaluated, 4) if self.critical_major_evaluated else None,
        }


def dry_run_detector(
    detector: dict,
    items: Iterable[dict],
    max_samples: int = 8,
    negative_items: Iterable[dict] | None = None,
) -> dict:
    """Evaluate a validated detector against library (source, bad, good) pairs and cross-domain negatives."""
    evaluation = DetectorEvaluation(detector, max_samples)
    for item in items or ():
        evaluation.add(item)
    for neg in negative_items or ():
        evaluation.add_negative(neg)
    fp_items = [
        {**sample, "scope": "in_scope"} for sample in evaluation.false_positive_samples
    ] + [
        {**sample, "scope": "global"} for sample in evaluation.global_fp_samples
    ]
    return {
        **evaluation.summary(),
        "global_negative_evaluated": evaluation.global_negative_evaluated,
        "global_false_positives": evaluation.global_false_positives,
        "global_fp_rate": round(evaluation.global_false_positives / evaluation.global_negative_evaluated, 4) if evaluation.global_negative_evaluated else None,
        "detector": evaluation.detector,
        "missed_errors": evaluation.evaluated_bad - evaluation.caught_errors,
        "caught_samples": evaluation.caught_samples,
        "missed_samples": evaluation.missed_samples,
        "false_positive_samples": evaluation.false_positive_samples,
        "global_fp_samples": evaluation.global_fp_samples,
        "fn_items": evaluation.missed_samples,
        "fp_items": fp_items[:max_samples * 2],
        "honesty": "离线回测与全库误报压测仅反映当前库内样本的命中与误报线索，不等于线上真实准确率，也不自动判错或改写译文。",
    }
