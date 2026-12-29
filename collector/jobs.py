"""Single-worker persistent queue and interval scheduling while the app is open."""
from __future__ import annotations

import json
import logging
import threading
import time
from urllib.parse import urlsplit

from pydantic import ValidationError

from .extract import (
    article_document, discovery_entries, grounded_case, labelled_cases,
    markdown_table_cases, model_cases, prioritize_candidates, search_urls,
)
from .knowledge import Knowledge
from .network import Cancelled, Fetcher, RateLimited
from .schema import case_in_scope, date_in_scope, now
from .store import fingerprint

logger = logging.getLogger("translation_errors.collector")
MODEL_SETTING_KEYS = ("model", "base_url", "key_env", "token_parameter", "json_mode", "max_output_tokens")
EVENT_LIMIT = 500
ERROR_LIMIT = 50


class SourceDeferred(ValueError):
    pass


class ObservedFetcher:
    """Remember source health across restarts; apply past backoff only next run."""
    def __init__(self, fetcher, knowledge, cancelled=lambda: False):
        self.fetcher, self.knowledge = fetcher, knowledge
        self.cancelled = cancelled
        enabled = knowledge.settings()["enabled"]
        self.blocked = {s["host"]: s["next_attempt"] for s in knowledge.store.all("knowledge_source_health")
                        if s.get("next_attempt") and s["next_attempt"] > now()} if enabled else {}

    def get(self, url):
        host = urlsplit(url).hostname or ""
        if self.cancelled():
            raise Cancelled()
        if host in self.blocked:
            raise SourceDeferred(f"来源 {host} 连续失败，暂停至 {self.blocked[host]}；本轮保留其他来源。")
        return self.fetcher.get(url)

    def failed(self, url, exc):
        if not isinstance(exc, SourceDeferred):
            self.knowledge.record_source(url, str(exc), getattr(exc, "seconds", 0))


def domain_allowed(url, plan):
    host = (urlsplit(url).hostname or "").lower().encode("idna").decode()
    def matches(domains):
        return any(host == domain or host.endswith("." + domain) for domain in domains)
    return not matches(plan["exclude_domains"]) and (not plan["include_domains"] or matches(plan["include_domains"]))


class RunContext:
    """Mutable state of one collection run, shared by the step methods."""

    def __init__(self, store, run, fetcher, cancelled):
        self.store, self.run, self.plan = store, run, run["plan_snapshot"]
        self.counts, self.events = dict(run["counts"]), list(run["events"])
        # Bounded failure list kept beside the full event log, so the run card can
        # show what broke without opening the whole log.
        self.errors = list(run.get("errors") or [])
        self.fetcher, self.cancelled = fetcher, cancelled
        self.seen = set()
        self.candidates = []
        self.processed_snapshots = set()
        self.discovery_succeeded = False
        self.attempted = self.accepted = 0
        self._pending_events = 0
        self._flushed_at = None

    def checkpoint(self):
        if self.cancelled():
            raise Cancelled()

    def log(self, message, url=""):
        self.events.append({"time": now(), "message": message, "url": url})
        self._pending_events += 1
        if len(self.events) > EVENT_LIMIT:
            del self.events[:-EVENT_LIMIT]
        if self._flushed_at is None or self._pending_events >= 4 or time.monotonic() - self._flushed_at >= 1:
            self.flush_log()

    def flush_log(self):
        if not self._pending_events:
            return
        self.store.update_run(self.run["id"], counts=dict(self.counts), events=list(self.events), errors=list(self.errors))
        self._pending_events = 0
        self._flushed_at = time.monotonic()

    def fail(self, message, url=""):
        """One source or one page failing is recorded, never fatal to the batch."""
        self.counts["errors"] += 1
        self.errors.append({"time": now(), "message": str(message)[:400], "url": url})
        if len(self.errors) > ERROR_LIMIT:
            del self.errors[:-ERROR_LIMIT]
        self.log(message, url)
        self.flush_log()


class Runner:
    def __init__(self, store, fetcher_factory=Fetcher, model_extract=model_cases):
        self.store, self.fetcher_factory, self.model_extract = store, fetcher_factory, model_extract
        self.knowledge = Knowledge(store)
        self.stop = threading.Event()
        self.thread = None
        # In-memory cancel flags: the fetcher checks these every fraction of a second,
        # so they must not cost a database read each time.
        self.cancel_requests = set()

    def request_cancel(self, run_id):
        self.cancel_requests.add(run_id)

    def start(self):
        self.store.recover_runs()
        self.thread = threading.Thread(target=self.loop, name="translation-errors-collector", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=3)

    def schedule(self):
        for plan in self.store.all("plan"):
            if plan["enabled"] and plan.get("next_run") and plan["next_run"] <= now():
                try:
                    self.store.enqueue(plan["id"], automatic=True)
                except ValueError:
                    # Configuration errors remain visible as plan errors, with no paid request.
                    self.store.defer_plan(plan)

    def _idle_probe(self):
        """Check scheduled plans, automatic knowledge organize, and queued runs in one read."""
        current = now()
        due_plans = []
        organize_due = False
        has_queued = False
        with self.store.connect() as conn:
            for row in conn.execute("SELECT body FROM records WHERE kind='plan'"):
                plan = json.loads(row[0])
                if plan.get("enabled") and plan.get("next_run") and plan["next_run"] <= current:
                    due_plans.append(plan)
            cfg = self.knowledge.settings(conn)
            organize_due = bool(cfg.get("enabled") and cfg.get("next_run") and cfg["next_run"] <= current)
            has_queued = conn.execute(
                "SELECT 1 FROM records WHERE kind='run' AND json_extract(body,'$.status')='queued' LIMIT 1"
            ).fetchone() is not None
        return due_plans, organize_due, has_queued

    def loop(self):
        while not self.stop.is_set():
            try:
                due_plans, organize_due, has_queued = self._idle_probe()
                for plan in due_plans:
                    try:
                        self.store.enqueue(plan["id"], automatic=True)
                        has_queued = True
                    except ValueError:
                        self.store.defer_plan(plan)
                if organize_due:
                    self.knowledge.organize(automatic=True)
                run = self.store.claim_run() if has_queued else None
                if run:
                    self.execute(run)
                    continue
            except Exception as exc:
                # Log only the exception type: messages may carry URLs or connection details.
                logger.error("collector loop error: %s", type(exc).__name__)
            self.stop.wait(2)

    def execute(self, run):
        duration = run["plan_snapshot"].get("max_duration_seconds")
        deadline = time.monotonic() + duration if duration else None

        def expired():
            return deadline is not None and time.monotonic() >= deadline

        def cancelled():
            return self.stop.is_set() or run["id"] in self.cancel_requests or expired()

        store = self.store
        ctx = RunContext(store, run, None, cancelled)
        try:
            # Setup can fail after claim_run has persisted the running state.
            ctx.checkpoint()
            ctx.fetcher = ObservedFetcher(self.fetcher_factory(ctx.plan["request_delay"], cancelled), self.knowledge, cancelled)
            if not ctx.plan["revisit"]:
                ctx.seen = store.seen_urls(run["plan_id"])
            self._discover(ctx)
            self._collect(ctx)
            ctx.checkpoint()
            final = "completed_with_errors" if ctx.counts["errors"] else "completed"
            counts = ctx.counts
            if counts["errors"] and not counts["fetched"] and not counts["skipped"] and (ctx.candidates or not ctx.discovery_succeeded):
                final = "failed"
            store.update_run(run["id"], status=final, finished=now(), counts=counts, events=ctx.events, errors=ctx.errors)
        except Cancelled:
            if self.stop.is_set():
                final = "interrupted"
            elif run["id"] in self.cancel_requests or not expired():
                final = "cancelled"
            else:
                ctx.log("已达到快速采集时限，停止发起新请求，保留已保存的案例与线索。")
                final = "completed_with_errors" if ctx.counts["errors"] else "completed"
            store.update_run(run["id"], status=final, finished=now(), counts=ctx.counts, events=ctx.events, errors=ctx.errors)
        except Exception as exc:
            logger.error("collection run error: %s", type(exc).__name__)
            ctx.fail("任务发生内部错误，已保存的案例仍保留。请检查运行环境后重新运行。")
            store.update_run(run["id"], status="failed", finished=now(), counts=ctx.counts, events=ctx.events, errors=ctx.errors)
        finally:
            self.cancel_requests.discard(run["id"])
            try:
                self.knowledge.organize()
            except Exception as exc:
                # A failed index refresh must not hide the run's final status.
                logger.error("knowledge refresh error: %s", type(exc).__name__)

    # Discovery: feeds, the page list, and search providers with bounded fallback.

    def _discover(self, ctx):
        plan = ctx.plan
        ctx.candidates = [{"url": url, "title": "", "published_date": "", "date_basis": "unknown"} for url in plan["page_urls"]]
        for url in plan["feed_urls"]:
            ctx.checkpoint()
            try:
                ctx.candidates.extend(discovery_entries(ctx.fetcher.get(url)))
                self.knowledge.record_source(url)
                ctx.discovery_succeeded = True
            except ValueError as exc:
                # Transport success is insufficient when the response is HTML
                # instead of an RSS feed. Remember this functional failure.
                ctx.fetcher.failed(url, exc)
                ctx.fail(str(exc), url)
        self._search(ctx)
        unique = {}
        for item in ctx.candidates:
            prior = unique.get(item["url"])
            if prior is None:
                unique[item["url"]] = dict(item)
                continue
            # A direct URL has no date. A later RSS hit can supply it without
            # changing discovery order or replacing already known metadata.
            if not prior.get("title") and item.get("title"):
                prior["title"] = item["title"]
            if not prior.get("published_date") and item.get("published_date"):
                prior.update(published_date=item["published_date"], date_basis=item["date_basis"])
        ctx.candidates = prioritize_candidates(list(unique.values()), pin_urls=set(plan["page_urls"]))
        ctx.counts["discovered"] = len(unique)
        ctx.log(f"发现 {len(unique)} 个候选网址（已按错译信号与高密度来源预筛排序）。")
        if not unique and ctx.counts["errors"]:
            ctx.log("未取得候选网址。请编辑采集计划，填写允许抓取的 RSS / 网页或更换搜索入口后重试；模型 API 只负责正文提取。")

    def _search(self, ctx):
        # Keep the saved plan intact. Fall back only when every query of a
        # search provider failed; a valid empty feed is not a source failure.
        plan = ctx.plan
        providers = [plan["search"]]
        if plan["search"] in ("google_news_rss", "bing_news", "bing_web", "gdelt"):
            providers += [p for p in ("bing_news", "gdelt") if p != plan["search"]]
        for index, provider in enumerate(providers):
            urls = search_urls({**plan, "search": provider})
            if not urls:
                break
            if index:
                label = "Bing 新闻 RSS" if provider == "bing_news" else "GDELT 免费新闻索引"
                ctx.log(f"上一搜索入口全部失败，尝试备用入口：{label}（无需模型 API）。")
            if self._query_provider(ctx, provider, urls):
                break

    def _query_provider(self, ctx, provider, urls):
        succeeded = False
        parser_kind = provider if provider in ("gdelt", "github_issues", "hn_algolia", "stackexchange", "arxiv_api") else "rss"
        for url in urls:
            ctx.checkpoint()
            try:
                ctx.candidates.extend(discovery_entries(ctx.fetcher.get(url), parser_kind))
                self.knowledge.record_source(url)
                succeeded = True
                ctx.discovery_succeeded = True
            except ValueError as exc:
                ctx.fetcher.failed(url, exc)
                ctx.fail(str(exc), url)
                if isinstance(exc, (RateLimited, SourceDeferred)):
                    ctx.log("搜索入口已限流或处于冷却期，跳过该入口剩余关键词；指定来源仍按原计划处理。")
                    break
        return succeeded

    # Collection: one candidate at a time, bounded by the plan's page and case limits.

    def _collect(self, ctx):
        plan = ctx.plan
        skipped_seen = skipped_domain = 0
        for item in ctx.candidates:
            ctx.checkpoint()
            if ctx.attempted >= plan["max_pages"] or ctx.accepted >= plan["max_cases"]:
                ctx.log("达到本轮网页数或案例数上限。")
                break
            url = item["url"]
            try:
                allowed = domain_allowed(url, plan)
            except ValueError:
                ctx.fail("候选网址的域名无效，已跳过；继续处理其他来源。", url)
                continue
            if not allowed or url in ctx.seen:
                ctx.counts["skipped"] += 1
                if not allowed:
                    skipped_domain += 1
                else:
                    skipped_seen += 1
                continue
            ctx.attempted += 1
            self._process(ctx, item)
        if skipped_seen:
            ctx.log(f"{skipped_seen} 个网址此前已处理，本轮未重新提取。若此前只有线索或已更换提取方式，请勾选“重新处理已访问网页”。")
        if skipped_domain:
            ctx.log(f"{skipped_domain} 个网址不符合包含 / 排除域名设置，未读取正文。")

    def _process(self, ctx, item):
        url, plan, counts = item["url"], ctx.plan, ctx.counts
        article = {**item, "requested_url": url, "plan_id": ctx.run["plan_id"], "run_id": ctx.run["id"],
                   "collected_at": now(), "text": "", "content_hash": "", "status": "error", "note": ""}
        try:
            page = ctx.fetcher.get(url)
            if not domain_allowed(page.url, plan):
                counts["skipped"] += 1
                ctx.log("重定向后的来源不在域名范围内。", url)
                return
            article.update(article_document(page))
            self.knowledge.record_source(url)
            if not article["published_date"] and item["published_date"]:
                article.update(published_date=item["published_date"], date_basis="feed")
            counts["fetched"] += 1
            snapshot = (article["url"], article["content_hash"])
            repeated = snapshot in ctx.processed_snapshots
            if url != article["url"] and (repeated or article["url"] in ctx.seen):
                repeated = self.store.remember_completed_redirect(article) or repeated
            if repeated:
                counts["skipped"] += 1
                ctx.log("本计划已处理同一正文快照，跳过重复提取；不重复占用案例或模型额度。", url)
                return
            # Discovery/indexing time is not a publication date. Keep
            # undated sources subject to the plan's unknown-date policy.
            if not date_in_scope(article["published_date"], plan) or any(word.casefold() in article["text"].casefold() for word in plan["exclude_keywords"]):
                article.update(status="out_of_scope", note="发布日期或排除关键词不符合计划。")
                self.store.save_article_progress(article, incomplete=False)
                counts["skipped"] += 1
                return
            # Redirect aliases must not retry a failed paid extraction in the
            # same run. Different content at the same URL is still processed.
            ctx.processed_snapshots.add(snapshot)
            # Persist an unfinished state before extraction. A cancelled run
            # must not make this URL look successfully processed next time.
            article, processed = self.store.save_article_progress(
                {**article, "status": "extract_error", "note": "正文已保存，提取尚未完成；下轮可继续处理。"},
                incomplete=True)
            article.update(status="lead", note="已读取正文；暂未提取到证据完整的双语错误案例。")
            if not plan["use_llm"]:
                article["note"] += " 本轮为免模型采集，可人工补录；也可启用 API 辅助提取并勾选重新处理已访问网页。"
            if not plan["revisit"]:
                ctx.seen.update({url, article["url"]})
            self._store_cases(ctx, article, self._extract(ctx, article), processed)
            if article["status"] in ("lead", "extract_error"):
                counts["leads"] += 1
            self.store.save_article_progress(article, incomplete=article["status"] in ("error", "extract_error"))
            ctx.log(article["note"], article["url"])
        except ValueError as exc:
            ctx.fetcher.failed(url, exc)
            article.update(status="error", note=str(exc), structured=[])
            self.store.save_article(article)
            ctx.fail(str(exc), url)

    def _extract(self, ctx, article):
        """Only usable local evidence can suppress optional model extraction."""
        raw_cases = []
        usable = []
        invalid = 0
        seen, seen_usable = set(), set()
        local_candidates = [
            *(article.get("structured") or [])[:100],
            *markdown_table_cases(article["text"])[:100],
            *labelled_cases(article["text"])[:100],
        ]
        for raw in local_candidates:
            ctx.checkpoint()
            try:
                case = grounded_case(raw, article["text"], "structured")
            except (ValueError, ValidationError):
                invalid += 1
                continue
            identity = fingerprint(case)
            # An out-of-scope variant cannot hide a later in-scope variant of
            # the same sentence pair. Use the store's normalized identity.
            if case_in_scope(case, ctx.plan) and identity not in seen_usable:
                seen_usable.add(identity)
                usable.append((raw, "structured", ""))
            if identity not in seen:
                seen.add(identity)
                raw_cases.append((raw, "structured", ""))
        if invalid:
            ctx.log(f"本地提取有 {invalid} 个候选字段或证据无效，已排除；继续检查其他提取结果。", article["url"])
            article["note"] = f"{invalid} 个本地候选字段或引用证据不完整，保留为待补充线索。"
        if usable or not ctx.plan["use_llm"]:
            # In-scope cases must precede out-of-scope records at the 100-case cap.
            return usable or raw_cases
        if ctx.counts["llm_calls"] >= ctx.plan["max_llm_calls"]:
            article.update(status="extract_error", note="已达本轮 LLM 调用上限，正文已保存；下轮将继续尝试提取。")
            return []
        if ctx.accepted >= ctx.plan["max_cases"]:
            return raw_cases
        ctx.checkpoint()
        try:
            settings = self._model_settings(ctx.run)
            ctx.counts["llm_calls"] += 1
            ctx.log("正在调用提取模型（单次请求不自动重试）。", article["url"])
            candidates = self.model_extract(settings, article["text"], ctx.plan)
            ctx.checkpoint()
            if not candidates:
                article["note"] = "模型未找到同时含原文、实际错译和明确错误证据的案例，正文保留为线索；可查看正文是否缺少图片 / 视频中的句对，或改用证据完整的文字来源。"
            return [(raw, "llm", settings["model"]) for raw in candidates]
        except ValueError as exc:
            article.update(status="extract_error", note=str(exc))
            ctx.fail(str(exc), article["url"])
            return []

    def _model_settings(self, run):
        """Snapshot settings plus the current protected key, which runs never persist.

        A changed model or endpoint since enqueue aborts the call instead of
        silently sending the run's content to a different service.
        """
        snapshot = run["model_snapshot"]
        current = self.store.setting()
        if any(current.get(key) != snapshot.get(key) for key in MODEL_SETTING_KEYS):
            raise ValueError("模型设置在本轮运行前已变化；本轮不再调用模型，请重新运行。")
        return {**snapshot, "secret": current.get("secret", "")}

    def _store_cases(self, ctx, article, raw_cases, processed):
        plan, counts = ctx.plan, ctx.counts
        saved_count = rejected_scope = invalid_count = resumed_count = 0
        invalid_fields = invalid_evidence = 0
        seen = set()
        limited = False
        for raw, method, model in raw_cases:
            ctx.checkpoint()
            try:
                case = grounded_case(raw, article["text"], method, model)
            except ValidationError:
                invalid_count += 1
                invalid_fields += 1
                continue
            except ValueError:
                invalid_count += 1
                invalid_evidence += 1
                continue
            if not case_in_scope(case, plan):
                rejected_scope += 1
                continue
            identity = fingerprint(case)
            if identity in seen:
                continue
            seen.add(identity)
            if identity in processed:
                resumed_count += 1
                continue
            if ctx.accepted >= plan["max_cases"]:
                limited = True
                break
            _, inserted = self.store.ingest_case(case, article, ctx.run["plan_id"], track_progress=True)
            counts["new_cases" if inserted else "duplicates"] += 1
            saved_count += 1
            # Existing scheduled plans count merges; quick collection targets new cases.
            if inserted or not plan.get("quick_collect"):
                ctx.accepted += 1
        if invalid_count:
            ctx.log(f"排除无效候选 {invalid_count} 条：字段 / 分类格式不符合要求 {invalid_fields} 条；原文、错译或证据无法在正文定位 / 过短 {invalid_evidence} 条。未放宽证据校验。", article["url"])
        if limited:
            article.update(status="extract_error", note=f"本轮收集 {saved_count} 条；案例上限已达到，剩余候选下轮继续提取，已入库案例不重复占用额度。")
        elif saved_count or resumed_count:
            article.update(status="collected", note=f"本轮收集 {saved_count} 条（含重复合并）；证据无效 {invalid_count} 条，范围外 {rejected_scope} 条。")
        elif rejected_scope:
            article.update(status="out_of_scope", note=f"提取候选不符合语言对、地区、内容类型或翻译归属范围（{rejected_scope} 条）。")
        elif invalid_count:
            article["note"] = f"{invalid_count} 个候选字段或引用证据不完整，保留为待补充线索。"
