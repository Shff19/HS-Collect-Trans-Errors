from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import Field

from . import VERSION
from .active_probe import run_active_probe
from .analytics import build_analytics_matrix
from .datasets import csv_export, dpo_jsonl, research_jsonl, safe_csv_cell, training_assignments, training_zip
from .exports_rules import build_eval_pairs_jsonl, build_prompt_pack, build_rule_spec_package
from .extract import grounded_case, labelled_cases, markdown_table_cases, probe_model_settings
from .guard import LocalGuard
from .jobs import Runner
from .knowledge import Knowledge
from .media_extract import extract_image_ocr, extract_pdf_text
from .production import PRODUCTION_APPROVALS, checklist_package, production_record, strip_preview
from .rules_engine import DETECTOR_MODES
from .schema import (
    CONTENT_TYPES, ERROR_TYPES, ORIGINS, SEARCH_PROVIDERS, SEVERITIES, STATUSES,
    CaseData, Contract, ModelSettings, Plan, Review,
)
from .secrets import protect, public_settings
from .semantic_qa import dual_track_evaluate, evaluate_gemba_mqm, evaluate_neural_qe
from .store import Conflict, Missing, Store, encode, public_run

ROOT = Path(__file__).resolve().parent.parent
CASE_FILTERS = ("q", "status", "source_lang", "target_lang", "region", "content_type", "translation_origin", "error_type",
                "analysis_basis", "extraction_method", "plan_id", "start_date", "end_date", "run_id", "case_ids")
KNOWLEDGE_FILTERS = ("q", "entry_type", "status", "pair", "domain", "taxonomy_code")
KNOWLEDGE_RULE_FILTERS = ("q", "status", "pair", "taxonomy_code")
STATIC_ASSETS = ("app.js", "style.css", "knowledge.js", "common.js", "hs-connect.js")
# Batch selection scope: up to 200 ids of 32 hex characters plus separators.
CASE_IDS_LIMIT = 200 * 33


class QuickCollect(Contract):
    stop_mode: Literal["cases", "duration", "either"] = "either"
    max_cases: int = Field(default=5, ge=1, le=100, strict=True)
    max_duration_seconds: int = Field(default=120, ge=15, le=1800, strict=True)
    topic: str = Field(default="", max_length=120)


class KnowledgeUpload(Contract):
    filename: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=28 * 1024 * 1024)


class KnowledgeReview(Contract):
    version: int = Field(ge=1)
    status: str = Field(max_length=30)
    reviewer: str = Field(min_length=1, max_length=100)
    review_note: str = Field(min_length=1, max_length=4000)
    taxonomy_code: str = Field(default="", max_length=100)
    prevention: str | None = Field(default=None, max_length=6000)


class KnowledgeSettings(Contract):
    enabled: bool = False
    interval_minutes: int = Field(default=60, ge=15, le=525600)
    pair_target: int = Field(default=100, ge=1, le=100000)


class CoveragePlan(Contract):
    pair: str = Field(min_length=1, max_length=100)
    use_llm: bool = False


class SourcePlan(Contract):
    use_llm: bool = False


class ProductionPreviewRequest(Contract):
    text: str = Field(default="", max_length=20000)
    names: list[str] = Field(default_factory=list, max_length=100)


class ProductionCommitRequest(Contract):
    preview: dict
    confirmed: bool = False
    languagePair: str = Field(default="", max_length=40)
    names: list[str] = Field(default_factory=list, max_length=100)


class ProductionReviewRequest(Contract):
    version: int = Field(default=1, ge=1)
    approval: str = Field(min_length=1, max_length=20)
    reviewer: str = Field(min_length=1, max_length=100)
    review_note: str = Field(default="", max_length=2000)
    language_pair: str | None = Field(default=None, max_length=40)


class ObservedErrorRequest(Contract):
    pair: str = Field(min_length=3, max_length=40)
    domain: str = Field(default="general", max_length=100)
    model_reported: str = Field(default="", max_length=200)
    source_text: str = Field(min_length=2, max_length=12000)
    translated_text: str = Field(min_length=2, max_length=12000)
    corrected_text: str = Field(default="", max_length=12000)
    taxonomy_code: str = Field(default="", max_length=100)
    error_l1: str = Field(default="", max_length=100)
    error_l2: str = Field(default="", max_length=100)
    explanation: str = Field(default="", max_length=6000)
    prevention: str = Field(default="", max_length=6000)
    context: str = Field(default="", max_length=4000)
    prev_context: str = Field(default="", max_length=2000)
    next_context: str = Field(default="", max_length=2000)
    error_spans: list[str] = Field(default_factory=list, max_length=20)
    severity: str = Field(default="unknown", max_length=40)
    severity_original: str = Field(default="未知", max_length=40)
    source_title: str = Field(default="", max_length=300)


class BenchmarkRequest(Contract):
    only_active: bool = False
    only_reviewed: bool = False
    pair: str = Field(default="", max_length=40)
    domain: str = Field(default="", max_length=100)


class BlindspotPlanRequest(Contract):
    pair: str = Field(default="", max_length=40)
    taxonomy_code: str = Field(default="", max_length=100)
    domain: str = Field(default="", max_length=100)
    search: str = Field(default="github_issues", max_length=40)
    use_llm: bool = False


class ChallengeSeedsRequest(Contract):
    pair: str = Field(default="", max_length=40)
    taxonomy_code: str = Field(default="", max_length=100)
    limit: int = Field(default=30, ge=1, le=200)
    format: str = Field(default="json", max_length=16)


class SemanticEvalRequest(Contract):
    mode: str = Field(default="gemba_mqm", max_length=30)
    pair: str = Field(default="", max_length=40)
    domain: str = Field(default="", max_length=100)
    taxonomy_code: str = Field(default="", max_length=100)
    only_reviewed: bool = False
    limit: int = Field(default=10, ge=1, le=30)
    qe_url: str = Field(default="", max_length=1000)
    qe_threshold: float = Field(default=0.7, ge=0.05, le=0.99)
    include_deterministic: bool = True
    items: list[dict] = Field(default_factory=list, max_length=30)


class ActiveProbeRequest(Contract):
    pair: str = Field(default="", max_length=40)
    taxonomy_code: str = Field(default="", max_length=100)
    limit: int = Field(default=5, ge=1, le=20)
    seeds: list[dict] = Field(default_factory=list, max_length=20)
    targets: list[dict] = Field(min_length=1, max_length=4)
    disagreement_threshold: float = Field(default=0.45, ge=0.05, le=0.95)
    run_semantic_judge: bool = False
    save_observed: bool = False


class MediaPdfRequest(Contract):
    filename: str = Field(default="paper.pdf", min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=17 * 1024 * 1024)
    max_pages: int = Field(default=25, ge=1, le=25)


class MediaOcrRequest(Contract):
    filename: str = Field(default="screenshot.png", min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=12 * 1024 * 1024)
    mode: str = Field(default="auto", max_length=20)


class RuleSpecUpdate(Contract):
    version: int = Field(ge=1)
    reviewer: str = Field(min_length=1, max_length=100)
    review_note: str = Field(min_length=1, max_length=4000)
    mitigation_layers: list[str] = Field(default_factory=list, max_length=10)
    prompt_guidance: str = Field(default="", max_length=4000)
    detector: dict | None = None


class RuleDryRunRequest(Contract):
    detector: dict | None = None
    pair: str = Field(default="", max_length=40)
    taxonomy_code: str = Field(default="", max_length=100)
    only_reviewed: bool = False


def query_params(request, names, limits=None):
    """Allowlisted, length-capped query parameters; unknown keys are ignored."""
    limits = limits or {}
    return {key: request.query_params.get(key, "")[:limits.get(key, 500)] for key in names}


def create_app(directory=None, testing=False):
    store = Store(directory or os.environ.get("TRANSLATION_ERRORS_DATA", ROOT / "data"))
    runner, token = Runner(store), secrets.token_urlsafe(32)
    knowledge = Knowledge(store)

    @asynccontextmanager
    async def lifespan(app):
        if not testing:
            runner.start()
        yield
        runner.close()

    app = FastAPI(title="Translation Errors", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.store, app.state.runner, app.state.knowledge = store, runner, knowledge
    app.add_middleware(LocalGuard, token=token, testing=testing)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # FastAPI's default error includes submitted input (possibly an API key).
        fields = [".".join(str(part) for part in error["loc"][1:] if part != "__root__") or "表单" for error in exc.errors()]
        return JSONResponse({"detail": "填写内容无效，请检查字段和范围：" + "、".join(fields or ["表单"])}, 422)

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({"detail": str(exc)}, 409 if isinstance(exc, Conflict) else 404 if isinstance(exc, Missing) else 400)

    _status_routes(app, store, token)
    _collection_routes(app, store, runner, knowledge)
    _knowledge_routes(app, store, knowledge)
    _export_routes(app, store, knowledge)
    _static_routes(app)
    return app


def _status_routes(app, store, token):
    @app.get("/api/health")
    def health():
        return {"app": "Translation Errors", "version": VERSION, "ok": True, "instance": store.instance_id()}

    @app.get("/api/health/verify")
    def health_verify():
        return store.verify_health()

    @app.get("/api/bootstrap")
    def bootstrap():
        return {"token": token, "version": VERSION, "storage": "sqlite",
                "content_types": CONTENT_TYPES, "error_types": ERROR_TYPES,
                "origins": ORIGINS, "statuses": STATUSES, "severities": SEVERITIES,
                "search_providers": list(SEARCH_PROVIDERS), "detector_modes": DETECTOR_MODES,
                "production_approvals": PRODUCTION_APPROVALS,
                "default_plan": Plan().model_dump(mode="json"),
                "settings": public_settings(store.setting())}

    @app.get("/api/dashboard")
    def dashboard(logs: bool = True):
        with store.connect() as conn:
            conn.execute("BEGIN")
            return {"stats": store.stats(conn), "plans": store.all("plan", conn), "runs": store.recent_runs(conn, include_logs=logs)}

    @app.get("/api/analytics/sources")
    def source_outcomes():
        return store.source_outcomes()

    @app.get("/api/analytics/matrix")
    def analytics_matrix(request: Request):
        params = query_params(request, ("scope", "pair", "domain", "origin"))
        return build_analytics_matrix(store, params)

    @app.post("/api/shutdown")
    def shutdown():
        callback = getattr(app.state, "shutdown", None)
        if callback is None:
            raise ValueError("请关闭启动窗口以停止此实例。")
        callback()
        return {"ok": True}


def _collection_routes(app, store, runner, knowledge):
    @app.post("/api/quick-collect")
    def quick_collect(body: QuickCollect):
        # Snapshot a one-off job, never a scheduled plan. Hidden fields do not
        # silently impose the UI's default two minutes / five cases.
        keywords = [f"{body.topic} 翻译错误", f"{body.topic} mistranslation"] if body.topic else [
            '"AI translation" error', 'software localization mistranslation', '翻译错误 误译',
        ]
        plan = Plan(name="模型快速采集", search="bing_news", keywords=keywords,
                    max_cases=100 if body.stop_mode == "duration" else body.max_cases,
                    max_pages=20, max_llm_calls=10, use_llm=True, revisit=True)
        return public_run(store.enqueue("__quick_model__", quick=plan, stop_mode=body.stop_mode,
                                        seconds=600 if body.stop_mode == "cases" else body.max_duration_seconds))

    @app.post("/api/plans")
    def add_plan(body: Plan):
        return store.save_plan(body)

    @app.put("/api/plans/{identifier}")
    def edit_plan(identifier: str, body: Plan):
        return store.save_plan(body, identifier)

    @app.post("/api/plans/{identifier}/run")
    def start_run(identifier: str):
        return public_run(store.enqueue(identifier))

    @app.post("/api/runs/{identifier}/cancel")
    def cancel_run(identifier: str):
        record = store.cancel_run(identifier)
        if record["cancel_requested"]:
            runner.request_cancel(identifier)
        return public_run(record)

    @app.get("/api/settings")
    def settings():
        return public_settings(store.setting())

    def _same_origin(url_a: str, url_b: str) -> bool:
        a, b = urlsplit((url_a or "").strip()), urlsplit((url_b or "").strip())
        return (a.scheme.lower(), (a.hostname or "").lower(), a.port) == (b.scheme.lower(), (b.hostname or "").lower(), b.port)

    @app.put("/api/settings")
    def save_settings(body: ModelSettings):
        def merge(old):
            saved = body.model_dump(exclude={"api_key", "clear_key"})
            if body.clear_key:
                saved["secret"] = ""
            elif body.api_key:
                saved["secret"] = protect(body.api_key)
            elif old.get("secret") and old.get("base_url") and body.base_url and not _same_origin(old.get("base_url"), body.base_url):
                raise ValueError("更换模型接口主机时不会复用原主机的 API Key，请重新填写新密钥或勾选清除密钥。")
            else:
                saved["secret"] = old.get("secret", "")
            return saved
        # Read and write in one transaction so two saves cannot drop each other's secret.
        return public_settings(store.update_setting(merge))

    @app.post("/api/settings/models")
    def list_models(body: ModelSettings):
        from .hs_connect import connect
        return connect({"action": "models", "url": body.base_url, "key": body.api_key})

    @app.post("/api/settings/test")
    def test_settings(body: ModelSettings | None = None):
        stored = store.setting()
        if body is None:
            effective = stored
        else:
            candidate = body.model_dump(exclude={"api_key", "clear_key"})
            if body.clear_key:
                candidate["secret"] = ""
            elif body.api_key:
                candidate["secret"] = protect(body.api_key)
            elif stored.get("secret") and stored.get("base_url") and body.base_url and not _same_origin(stored.get("base_url"), body.base_url):
                raise ValueError("测试新模型接口主机时不会转发已保存的旧 API Key，请填写新密钥或改用环境变量。")
            else:
                candidate["secret"] = stored.get("secret", "")
            effective = candidate
        return probe_model_settings(effective, runner.model_extract)

    @app.get("/api/cases")
    def cases(request: Request, page: int = Query(1, ge=1), page_size: int = Query(40, ge=1, le=100)):
        params = query_params(request, CASE_FILTERS, {"case_ids": CASE_IDS_LIMIT})
        # Sort is a list view option; exports keep the stable creation order.
        params["sort"] = request.query_params.get("sort", "")[:20]
        return store.query_cases(params, page, page_size, view=request.query_params.get("view", "full"))

    @app.get("/api/cases/{identifier}")
    def case_detail(identifier: str):
        with store.connect() as conn:
            conn.execute("BEGIN")
            case = store.get("case", identifier, conn)
            history = [json.loads(row[0]) for row in conn.execute("SELECT body FROM records WHERE kind='revision' AND json_extract(body,'$.case_id')=? ORDER BY created DESC,rowid DESC LIMIT 30", [identifier])]
        return {"case": case, "history": history}

    @app.put("/api/cases/{identifier}")
    def edit_case(identifier: str, body: Review):
        # Validate against immutable snapshots before taking the write lock.
        # review_case checks the version again inside the transaction.
        if body.status != "rejected":
            with store.connect() as conn:
                conn.execute("BEGIN")
                case = store.get("case", identifier, conn)
                if case["version"] != body.version:
                    raise Conflict("案例已有新修订或新证据，请刷新后再保存。")
                _require_grounded_review(case, body, store, conn)
        with store.connect(True) as conn:
            saved = store.review_case(identifier, body, conn=conn)
            knowledge.organize(conn=conn)
        return saved

    @app.get("/api/articles")
    def articles(page: int = Query(1, ge=1), status: str = "", plan_id: str = "", run_id: str = ""):
        return store.article_list(page, status, plan_id, run_id)

    @app.get("/api/articles/{identifier}")
    def article_detail(identifier: str):
        return store.get("article", identifier)

    @app.get("/api/production")
    def production_list(approval: str = "", language_pair: str = ""):
        rows = store.production_instances()
        counts = {"total": len(rows), "pending": 0, "approved": 0, "archived": 0}
        for item in rows:
            key = item.get("approval", "pending")
            if key in counts:
                counts[key] += 1
        filtered = [
            item for item in rows
            if (not approval or item.get("approval", "pending") == approval)
            and (not language_pair or str(item.get("language_pair") or "").lower() == language_pair.strip().lower())
        ]
        return {"items": filtered, "counts": counts}

    @app.post("/api/production/preview")
    def production_preview(body: ProductionPreviewRequest):
        return strip_preview(body.text, body.names)

    @app.post("/api/production/commit")
    def production_commit(body: ProductionCommitRequest):
        saved = production_record(body.preview, confirmed=body.confirmed, language_pair=body.languagePair, names=body.names)
        return store.save_production(saved)

    @app.put("/api/production/{identifier}")
    def production_review(identifier: str, body: ProductionReviewRequest):
        return store.review_production(
            identifier,
            version=body.version,
            approval=body.approval,
            reviewer=body.reviewer,
            review_note=body.review_note,
            language_pair=body.language_pair,
        )

    @app.get("/api/production/checklist")
    def production_checklist(only_approved: bool = False, language_pair: str = ""):
        payload = checklist_package(store.production_instances(), only_approved=only_approved, language_pair=language_pair)
        return Response(json.dumps(payload, ensure_ascii=False, indent=2).encode(), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="production-checklist.json"'})

    @app.post("/api/articles/{identifier}/cases")
    def add_manual_case(identifier: str, body: CaseData):
        with store.connect(True) as conn:
            article = store.get("article", identifier, conn)
            case = grounded_case(body.model_dump(), article["text"], "manual")
            saved, inserted = store.ingest_case(case, article, article["plan_id"], conn=conn)
            store.update_article(identifier, status="collected", note="已人工补录案例。", conn=conn)
            knowledge.organize(conn=conn)
        return {"case": saved, "inserted": inserted}


def _require_grounded_review(case, body, store, conn):
    raw = body.model_dump(include=CaseData.model_fields.keys())
    valid = False
    pair_supported = False
    for evidence in case["evidence"]:
        article = store.get("article", evidence["article_id"], conn)
        try:
            grounded = grounded_case(raw, article["text"], "manual")
        except ValueError:
            continue
        pair_supported = True
        # A later source may contain the full attribution or analysis. Require
        # one complete source rather than mixing unsupported partial quotes.
        if any(grounded[key] != raw[key] for key in
               ("translation_origin", "tool_name", "model_name", "attribution_quote", "analysis_quote")):
            continue
        valid = True
        break
    if not valid:
        if pair_supported:
            raise ValueError("归属或分析引文缺少正文依据，请留空未知字段或补充来源证据。")
        raise ValueError("原文、错误译文及引文必须能在某个来源正文中定位。")


def _knowledge_routes(app, store, knowledge):
    @app.get("/api/knowledge/dashboard")
    def knowledge_dashboard(compact: bool = False):
        return knowledge.dashboard(compact=compact)

    @app.get("/api/knowledge/items")
    def knowledge_items(request: Request, page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=100), compact: bool = False):
        return knowledge.query(query_params(request, KNOWLEDGE_FILTERS), page, page_size, compact=compact)

    @app.get("/api/knowledge/items/{identifier}")
    def knowledge_item(identifier: str):
        return store.get("knowledge_item", identifier)

    @app.put("/api/knowledge/items/{identifier}")
    def review_knowledge(identifier: str, body: KnowledgeReview):
        return knowledge.review("knowledge_item", identifier, **body.model_dump())

    @app.post("/api/knowledge/observed")
    def add_observed_error(body: ObservedErrorRequest):
        return knowledge.add_observed(body.model_dump())

    @app.get("/api/knowledge/rules")
    def knowledge_rules(compact: bool = False):
        return {"items": knowledge.rule_summaries() if compact else store.all("knowledge_rule")}

    @app.post("/api/knowledge/rules/dry-run")
    def dry_run_custom_rule(body: RuleDryRunRequest):
        return knowledge.dry_run_rule("", **body.model_dump())

    @app.get("/api/knowledge/rules/export.prompt-pack")
    def knowledge_rules_prompt_pack(request: Request, format: str = "md", only_active: bool = False):
        if format not in ("md", "json"):
            raise Missing("护栏包导出格式仅支持 md 或 json。")
        rows = knowledge.query_rules(query_params(request, KNOWLEDGE_RULE_FILTERS))
        data, media, filename = build_prompt_pack(rows, fmt=format, only_active=only_active)
        return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/api/knowledge/rules/export.rule-spec")
    def knowledge_rules_spec_export(request: Request, only_active: bool = False, with_dry_run: bool = False):
        with store.connect() as conn:
            conn.execute("BEGIN")
            rows = knowledge.query_rules(query_params(request, KNOWLEDGE_RULE_FILTERS), conn)
            payload = build_rule_spec_package(rows, knowledge=knowledge, only_active=only_active, with_dry_run=with_dry_run, conn=conn)
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="translation-rule-spec.json"'},
        )

    @app.get("/api/knowledge/rules/export.{format}")
    def knowledge_rules_export(format: str, request: Request):
        rows = knowledge.query_rules(query_params(request, KNOWLEDGE_RULE_FILTERS))
        if format in ("checklist", "json"):
            payload = knowledge.rules_checklist_package(rows)
            data = json.dumps(payload, ensure_ascii=False, indent=2)
            media, filename = "application/json", "translation-knowledge-checklist.json"
        elif format == "jsonl":
            data = "\n".join(encode(row) for row in rows) + ("\n" if rows else "")
            media, filename = "application/x-ndjson", "translation-knowledge-rules.jsonl"
        elif format == "csv":
            data = _knowledge_rules_csv(rows)
            media, filename = "text/csv", "translation-knowledge-rules.csv"
        else:
            raise Missing("规则导出格式不存在。")
        return Response(data.encode("utf-8"), media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/api/knowledge/rules/{identifier}")
    def knowledge_rule(identifier: str):
        return store.get("knowledge_rule", identifier)

    @app.put("/api/knowledge/rules/{identifier}")
    def review_rule(identifier: str, body: KnowledgeReview):
        return knowledge.review("knowledge_rule", identifier, **body.model_dump())

    @app.put("/api/knowledge/rules/{identifier}/spec")
    def update_rule_spec(identifier: str, body: RuleSpecUpdate):
        return knowledge.update_rule_spec(identifier, **body.model_dump())

    @app.post("/api/knowledge/rules/{identifier}/dry-run")
    def dry_run_saved_rule(identifier: str, body: RuleDryRunRequest):
        return knowledge.dry_run_rule(identifier, **body.model_dump())

    @app.put("/api/knowledge/settings")
    def knowledge_settings(body: KnowledgeSettings):
        return knowledge.save_settings(**body.model_dump())

    @app.post("/api/knowledge/organize")
    def organize_knowledge():
        return knowledge.organize()

    @app.post("/api/knowledge/coverage-plan")
    def knowledge_coverage(body: CoveragePlan):
        return knowledge.coverage_plan(**body.model_dump())

    @app.post("/api/knowledge/source-plan")
    def knowledge_source_plan(body: SourcePlan):
        return knowledge.source_plan(**body.model_dump())

    @app.post("/api/knowledge/benchmark")
    def knowledge_benchmark(body: BenchmarkRequest):
        return knowledge.benchmark_detectors(**body.model_dump())

    @app.post("/api/knowledge/blindspot-plan")
    def knowledge_blindspot_plan(body: BlindspotPlanRequest):
        return knowledge.blindspot_plan(**body.model_dump())

    @app.post("/api/knowledge/challenge-seeds")
    def knowledge_challenge_seeds(body: ChallengeSeedsRequest):
        fmt = (body.format or "json").strip().lower()
        if fmt not in ("json", "jsonl"):
            raise ValueError("对抗种子输出格式仅支持 json 或 jsonl。")
        payload = knowledge.generate_challenge_seeds(pair=body.pair, taxonomy_code=body.taxonomy_code, limit=body.limit)
        if fmt == "jsonl":
            return Response(
                payload["jsonl"].encode("utf-8"),
                media_type="application/x-ndjson",
                headers={"Content-Disposition": 'attachment; filename="translation-challenge-seeds.jsonl"'},
            )
        return payload

    @app.post("/api/knowledge/semantic-eval")
    def knowledge_semantic_eval(body: SemanticEvalRequest):
        mode = (body.mode or "gemba_mqm").strip().lower()
        if mode not in ("gemba_mqm", "neural_qe"):
            raise ValueError("语义评测模式仅支持 gemba_mqm 或 neural_qe。")
        with store.connect() as conn:
            conn.execute("BEGIN")
            if body.items:
                eval_items = body.items[:body.limit]
            else:
                eval_items = []
                for item in knowledge._evaluation_items(conn, body.pair, None, body.taxonomy_code, body.only_reviewed, ordered=True):
                    if body.domain and body.domain.lower() not in str(item.get("domain") or "").lower():
                        continue
                    eval_items.append(item)
                    if len(eval_items) >= body.limit:
                        break
            detectors = []
            if body.include_deterministic:
                for rule in store.all("knowledge_rule", conn):
                    if not rule.get("stale") and rule.get("status") != "retired" and rule.get("detector"):
                        detectors.append(rule["detector"])
        if mode == "gemba_mqm":
            sem_report = evaluate_gemba_mqm(store.setting(), eval_items, max_calls=body.limit)
        else:
            if not body.qe_url:
                raise ValueError("neural_qe 模式须提供本机或 HTTPS 神经 QE 服务地址（qe_url）。")
            sem_report = evaluate_neural_qe(body.qe_url, eval_items, threshold=body.qe_threshold, max_items=body.limit)
        dual = dual_track_evaluate(eval_items, detectors=detectors, semantic_results=sem_report["results"]) if body.include_deterministic else None
        return {**sem_report, "dual_track": dual}

    @app.post("/api/knowledge/active-probe")
    def knowledge_active_probe(body: ActiveProbeRequest):
        seeds = body.seeds
        if not seeds:
            seeds = knowledge.generate_challenge_seeds(pair=body.pair, taxonomy_code=body.taxonomy_code, limit=body.limit)["items"]
        if not seeds:
            raise ValueError("当前范围内没有可用于主动探针的种子样本；请先录入或提供自定义 seeds。")
        return run_active_probe(
            knowledge,
            seeds=seeds,
            targets=body.targets,
            settings=store.setting(),
            disagreement_threshold=body.disagreement_threshold,
            max_probes=body.limit,
            run_semantic_judge=body.run_semantic_judge,
            save_observed=body.save_observed,
        )

    @app.post("/api/media/extract-pdf")
    def media_extract_pdf(body: MediaPdfRequest):
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("PDF 文件编码无效，请重新选择文件。") from exc
        doc = extract_pdf_text(content, max_pages=body.max_pages)
        candidates = [*markdown_table_cases(doc["text"])[:30], *labelled_cases(doc["text"])[:30]]
        return {
            **doc,
            "filename": body.filename.replace("\\", "/").split("/")[-1][:200],
            "candidates": candidates,
            "candidate_count": len(candidates),
            "honesty": "PDF 提取结果仅作本地审阅与线索预览，不自动写入案例库或知识库。",
        }

    @app.post("/api/media/ocr")
    def media_ocr(body: MediaOcrRequest):
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("图片文件编码无效，请重新选择文件。") from exc
        return extract_image_ocr(content, body.filename, mode=body.mode, settings=store.setting())

    @app.post("/api/knowledge/import/preview")
    def preview_import(body: KnowledgeUpload):
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("文件编码无效，请重新选择文件。") from exc
        return knowledge.preview(content, body.filename)

    @app.post("/api/knowledge/import/{identifier}/commit")
    def commit_import(identifier: str):
        return knowledge.commit(identifier)

    @app.get("/api/knowledge/export.{format}")
    def knowledge_export(format: str, request: Request):
        rows = knowledge.query(query_params(request, KNOWLEDGE_FILTERS), all_rows=True)["items"]
        if format == "jsonl":
            data = "\n".join(encode(row) for row in rows) + ("\n" if rows else "")
            media = "application/x-ndjson"
        elif format == "csv":
            data, media = _knowledge_csv(rows), "text/csv"
        else:
            raise Missing("知识导出格式不存在。")
        return Response(data.encode("utf-8"), media_type=media, headers={"Content-Disposition": f'attachment; filename="translation-knowledge.{format}"'})


def _knowledge_csv(rows):
    fields = ["id", "pair", "entry_type", "status", "domain", "dimension", "taxonomy_code", "error_l1", "error_l2",
              "source_text", "translated_text", "corrected_text", "explanation", "prevention", "model_reported", "citation_kind",
              "source_title", "source_url", "severity_original", "frequency", "intake_version", "sources"]
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(fields)
    for row in rows:
        values = [encode(row.get(f, [])) if f == "sources" else str(row.get(f, "")) for f in fields]
        writer.writerow([safe_csv_cell(value) for value in values])
    return "\ufeff" + stream.getvalue()


def _knowledge_rules_csv(rows):
    fields = ["id", "status", "pair", "domain", "dimension", "taxonomy_code", "label",
              "check", "limitations", "support_total", "support_reviewed", "reported_total", "reconstructed_total", "sources"]
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(fields)
    for row in rows:
        scope = row.get("scope") or {}
        mapped = {**row, "pair": scope.get("pair", ""), "domain": scope.get("domain", ""), "sources": encode(row.get("sources", []))}
        writer.writerow([safe_csv_cell(mapped.get(f, "")) for f in fields])
    return "\ufeff" + stream.getvalue()


def _export_routes(app, store, knowledge):
    @app.get("/api/export/eval-pairs")
    def export_eval_pairs(request: Request, include_knowledge: bool = False):
        filters = query_params(request, CASE_FILTERS, {"case_ids": CASE_IDS_LIMIT})
        with store.connect() as conn:
            conn.execute("BEGIN")
            selected = []
            if filters["status"].lower() in ("", "verified"):
                selected = store.query_cases({**filters, "status": "verified"}, all_rows=True, conn=conn)["items"]
            k_items = knowledge.query({"status": "reviewed"}, all_rows=True, conn=conn)["items"] if include_knowledge else None
        data = build_eval_pairs_jsonl(selected, k_items)
        return Response(data, media_type="application/x-ndjson",
                        headers={"Content-Disposition": 'attachment; filename="translation-errors-eval-pairs.jsonl"'})

    @app.get("/api/export/{kind}")
    def export(kind: str, request: Request):
        if kind not in ("jsonl", "csv", "training", "dpo"):
            raise Missing("导出类型不存在。")
        filters = query_params(request, CASE_FILTERS, {"case_ids": CASE_IDS_LIMIT})
        with store.connect() as conn:
            conn.execute("BEGIN")
            selected = store.query_cases(filters, all_rows=True, conn=conn)["items"]
            if kind in ("training", "dpo"):
                universe = store.training_links(conn) if any(filters.values()) else selected
                if kind == "training":
                    assignments = training_assignments(selected, universe)
                else:
                    dpo_data = dpo_jsonl(selected, universe)
        if kind == "jsonl":
            data, name, media = research_jsonl(selected), "translation-errors.jsonl", "application/x-ndjson"
        elif kind == "csv":
            data, name, media = csv_export(selected), "translation-errors.csv", "text/csv"
        elif kind == "dpo":
            data, name, media = dpo_data, "translation-errors-dpo.jsonl", "application/x-ndjson"
        else:
            data, name, media = training_zip(len(selected), assignments), "translation-errors-training.zip", "application/zip"
        return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _static_routes(app):
    @app.api_route("/", methods=["GET", "HEAD"])
    def index():
        return FileResponse(ROOT / "web" / "index.html")

    @app.api_route("/assets/{name}", methods=["GET", "HEAD"])
    def asset(name: str):
        if name not in STATIC_ASSETS:
            raise Missing("资源不存在。")
        return FileResponse(ROOT / "web" / name)
