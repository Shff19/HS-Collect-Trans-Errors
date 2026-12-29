"""Version-one input contracts. Unknown facts are values, not guesses."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CONTENT_TYPES = {
    "news": "新闻 / 公共传播", "software": "软件 / 网站", "game": "游戏",
    "subtitle": "字幕 / 影视", "marketing": "营销 / 电商", "legal": "法律 / 政策",
    "medical": "医疗 / 健康", "technical": "技术 / 产品文档", "literary": "文学 / 出版",
    "signage": "标识 / 菜单", "social": "社交媒体", "research": "研究 / 评测",
    "other": "其他", "unknown": "未知",
}
ERROR_TYPES = {
    "mistranslation": "误译", "omission": "漏译", "addition": "增译",
    "terminology": "术语", "numbers": "数字 / 单位", "named_entity": "专名",
    "negation": "否定 / 逻辑", "untranslated": "未译", "grammar": "语法 / 拼写",
    "style": "风格 / 语域", "cultural": "文化 / 语境", "formatting": "格式 / 标签",
    "hallucination": "幻觉 / 编造", "other": "其他 / 待判定",
}
ORIGINS = {"human": "人工翻译", "mt": "MT", "ai": "AI / LLM", "mixed": "人机混合", "unknown": "未知"}
STATUSES = {"pending": "待复核", "verified": "已复核", "rejected": "已否决"}
SEVERITIES = {"minor": "轻微", "major": "重大", "critical": "严重", "unknown": "未知"}
SEARCH_PROVIDERS = (
    "none", "google_news_rss", "bing_news", "bing_web", "gdelt",
    "github_issues", "hn_algolia", "stackexchange", "arxiv_api",
)

_SEVERITY_ALIASES = {
    "minor": "minor", "轻微": "minor", "低": "minor", "low": "minor",
    "major": "major", "重大": "major", "中": "major", "medium": "major", "high": "major",
    "critical": "critical", "严重": "critical", "致命": "critical", "fatal": "critical", "severe": "critical",
    "unknown": "unknown", "未知": "unknown", "未提供": "unknown", "": "unknown",
}


def normalize_severity(value: str | None) -> str:
    key = str(value or "").strip().casefold()
    return _SEVERITY_ALIASES.get(key, "unknown")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalized(text):
    return " ".join(str(text).split())


def public_url(value):
    """Syntactic validation. DNS/address checks happen at request time."""
    if not isinstance(value, str) or len(value) > 3000 or re.search(r"[\x00-\x20\\]", value):
        raise ValueError("网址无效。")
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError
        if parts.port not in (None, 80, 443):
            raise ValueError
    except ValueError as exc:
        raise ValueError("来源必须是标准 HTTP(S) 网址，不含账号或非标准端口。") from exc
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or "/", parts.query, ""))


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Plan(Contract):
    name: str = Field(default="翻译错误观察", min_length=1, max_length=120)
    enabled: bool = False
    interval_minutes: int = Field(default=1440, ge=15, le=525600)
    keywords: list[str] = Field(default_factory=lambda: ["mistranslation translation error", "翻译错误 误译"], max_length=12)
    language_pairs: list[str] = Field(default_factory=list, max_length=30)
    regions: list[str] = Field(default_factory=list, max_length=30)
    content_types: list[str] = Field(default_factory=list, max_length=14)
    origins: list[str] = Field(default_factory=list, max_length=5)
    start_date: date | None = None
    end_date: date | None = None
    lookback_days: int = Field(default=0, ge=0, le=36500)
    include_unknown_scope: bool = True
    include_unknown_date: bool = True
    search: str = "google_news_rss"
    search_market: str = "zh-CN"
    feed_urls: list[str] = Field(default_factory=list, max_length=30)
    page_urls: list[str] = Field(default_factory=list, max_length=100)
    include_domains: list[str] = Field(default_factory=list, max_length=50)
    exclude_domains: list[str] = Field(default_factory=list, max_length=50)
    exclude_keywords: list[str] = Field(default_factory=list, max_length=50)
    max_pages: int = Field(default=20, ge=1, le=200)
    max_cases: int = Field(default=60, ge=1, le=1000)
    request_delay: float = Field(default=2, ge=1, le=60)
    use_llm: bool = False
    max_llm_calls: int = Field(default=10, ge=0, le=200)
    revisit: bool = False

    @field_validator("feed_urls", "page_urls")
    @classmethod
    def urls(cls, values):
        return list(dict.fromkeys(public_url(v) for v in values))

    @field_validator("keywords", "regions", "exclude_keywords")
    @classmethod
    def strings(cls, values):
        if any(not v.strip() or len(v) > 200 for v in values):
            raise ValueError("关键词或地区须为 1–200 字符。")
        return list(dict.fromkeys(v.strip() for v in values))

    @field_validator("language_pairs")
    @classmethod
    def pairs(cls, values):
        for value in values:
            if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\s*>\s*[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", value):
                raise ValueError("语言对请使用 en>zh、zh>ja 或 en-US>zh-CN 格式。")
        return list(dict.fromkeys(re.sub(r"\s", "", v).lower() for v in values))

    @field_validator("include_domains", "exclude_domains")
    @classmethod
    def domains(cls, values):
        output = []
        for value in values:
            domain = value.strip().lower().encode("idna").decode()
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,250}[a-z0-9])?", domain) or ".." in domain:
                raise ValueError("域名只填写 example.com，不包含协议、路径或通配符。")
            output.append(domain)
        return list(dict.fromkeys(output))

    @model_validator(mode="after")
    def valid(self):
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("开始日期不能晚于结束日期。")
        if self.search not in SEARCH_PROVIDERS:
            raise ValueError("请选择有效的搜索方式。")
        if not re.fullmatch(r"[a-zA-Z]{2}-[a-zA-Z]{2}", self.search_market):
            raise ValueError("搜索市场格式为 zh-CN / en-US / ja-JP。")
        if set(self.content_types) - CONTENT_TYPES.keys() or set(self.origins) - ORIGINS.keys():
            raise ValueError("内容类型或翻译归属无效。")
        if not self.feed_urls and not self.page_urls and (self.search == "none" or not self.keywords):
            raise ValueError("至少填写搜索关键词、RSS 或网页网址中的一项。")
        return self


class ModelSettings(Contract):
    base_url: str = Field(default="https://api.openai.com/v1", max_length=1000)
    model: str = Field(default="", max_length=200)
    key_env: str = Field(default="", max_length=100)
    api_key: str = Field(default="", max_length=2000)
    clear_key: bool = False
    max_output_tokens: int = Field(default=4000, ge=500, le=16000)
    token_parameter: str = "max_tokens"
    json_mode: bool = True

    @model_validator(mode="after")
    def valid(self):
        try:
            p = urlsplit(self.base_url)
            port = p.port
            if not p.hostname or p.username or p.password or p.query or p.fragment:
                raise ValueError
            if p.scheme != "https" and not (p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")):
                raise ValueError
            if port is not None and not 1 <= port <= 65535:
                raise ValueError
        except ValueError as exc:
            raise ValueError("模型地址需为 HTTPS，或本机 HTTP 服务的 API 基础地址。") from exc
        self.base_url = self.base_url.rstrip("/")
        if self.key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.key_env):
            raise ValueError("密钥环境变量名称无效。")
        if self.token_parameter not in ("max_tokens", "max_completion_tokens"):
            raise ValueError("Token 参数无效。")
        return self


class CaseData(Contract):
    source_lang: str = Field(default="unknown", max_length=40)
    target_lang: str = Field(default="unknown", max_length=40)
    region: str = Field(default="unknown", max_length=100)
    content_type: str = "unknown"
    translation_origin: str = "unknown"
    tool_name: str = Field(default="", max_length=200)
    model_name: str = Field(default="", max_length=200)
    source_text: str = Field(min_length=1, max_length=12000)
    translated_text: str = Field(min_length=1, max_length=12000)
    corrected_text: str = Field(default="", max_length=12000)
    error_type: str = "other"
    error_analysis: str = Field(default="", max_length=6000)
    prevention: str = Field(default="", max_length=6000)
    evidence_quote: str = Field(min_length=1, max_length=12000)
    attribution_quote: str = Field(default="", max_length=6000)
    analysis_quote: str = Field(default="", max_length=6000)
    context: str = Field(default="", max_length=4000)
    severity: str = "unknown"
    error_spans: list[str] = Field(default_factory=list, max_length=20)
    prev_context: str = Field(default="", max_length=2000)
    next_context: str = Field(default="", max_length=2000)

    @field_validator("error_spans", mode="before")
    @classmethod
    def clean_spans(cls, value):
        if value is None or value == "":
            return []
        if isinstance(value, str):
            value = [part for part in re.split(r"[\r\n|;；]+", value) if part.strip()]
        if not isinstance(value, list):
            raise ValueError("错误片段须为字符串列表。")
        cleaned = []
        for item in value:
            text = str(item or "").strip()
            if not text:
                continue
            if len(text) > 500:
                raise ValueError("单条错误片段不能超过 500 字符。")
            cleaned.append(text)
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def valid(self):
        for language in (self.source_lang, self.target_lang):
            if language != "unknown" and not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", language):
                raise ValueError("语言请使用 en / zh-CN / ja 等代码，未知用 unknown。")
        if self.content_type not in CONTENT_TYPES or self.translation_origin not in ORIGINS or self.error_type not in ERROR_TYPES:
            raise ValueError("案例分类无效。")
        if self.severity not in SEVERITIES:
            raise ValueError("严重度无效。")
        return self


class Review(CaseData):
    version: int = Field(ge=1)
    status: str = "pending"
    reviewer: str = Field(default="", max_length=100)
    review_note: str = Field(default="", max_length=4000)
    holdout: bool = False

    @model_validator(mode="after")
    def review_valid(self):
        if self.status not in STATUSES:
            raise ValueError("复核状态无效。")
        if self.status == "verified" and (not self.reviewer or not self.error_analysis or not self.prevention
                                          or "unknown" in (self.source_lang, self.target_lang)):
            raise ValueError("确认案例需填写复核人、语言对、错误分析及预防建议。")
        if self.status == "rejected" and not self.review_note:
            raise ValueError("否决案例请填写复核说明。")
        return self


def date_in_scope(published, plan, today=None):
    today = today or datetime.now(timezone.utc).date()
    starts = [date.fromisoformat(plan["start_date"])] if plan.get("start_date") else []
    if plan.get("lookback_days"):
        starts.append(today - timedelta(days=plan["lookback_days"] - 1))
    end = date.fromisoformat(plan["end_date"]) if plan.get("end_date") else None
    if not starts and not end:
        return True
    if not published:
        return plan["include_unknown_date"]
    try:
        value = date.fromisoformat(published[:10])
    except (ValueError, TypeError):
        return plan["include_unknown_date"]
    return (not starts or value >= max(starts)) and (not end or value <= end)


def case_in_scope(case, plan):
    allow_unknown = plan["include_unknown_scope"]
    for key, choices in (("content_type", plan["content_types"]), ("translation_origin", plan["origins"])):
        if choices and case[key] not in choices and not (case[key] == "unknown" and allow_unknown):
            return False
    if plan["regions"] and case["region"].casefold() not in {s.casefold() for s in plan["regions"]}:
        if not (case["region"] == "unknown" and allow_unknown):
            return False
    if plan["language_pairs"]:
        source, target = case["source_lang"].lower(), case["target_lang"].lower()
        if "unknown" in (source, target):
            return allow_unknown
        def matches(actual, expected):
            return actual == expected or actual.startswith(expected + "-")
        return any(matches(source, pair.split(">")[0]) and matches(target, pair.split(">")[1]) for pair in plan["language_pairs"])
    return True
