"""Transactional local records, immutable page snapshots and optimistic review."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .production import PRODUCTION_APPROVALS, normalize_production_pair
from .schema import ModelSettings, Plan, normalized, now

_CASE_LIST_FIELDS = (
    "id", "status", "instance_kind", "source_lang", "target_lang", "region", "content_type",
    "source_text", "translated_text", "corrected_text", "error_type", "severity", "translation_origin",
    "tool_name", "model_name", "source_url", "source_title", "published_date", "analysis_basis",
)


class Conflict(ValueError):
    pass


class Missing(ValueError):
    pass


def uid():
    return uuid.uuid4().hex


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def fingerprint(case):
    values = [case["source_lang"].lower(), case["target_lang"].lower(), normalized(case["source_text"]), normalized(case["translated_text"])]
    return hashlib.sha256(encode(values).encode()).hexdigest()


def _article_key(article):
    return hashlib.sha256((article["url"] + "\n" + article.get("content_hash", "")).encode()).hexdigest()


def public_run(run):
    return {k: v for k, v in run.items() if k != "model_snapshot"}


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "translation-errors.sqlite3"
        self.instance_id()
        with self.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("数据版本与当前工具不兼容。")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, fingerprint TEXT,
                    body TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                    UNIQUE(kind, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS records_kind ON records(kind, created DESC);
                CREATE INDEX IF NOT EXISTS records_url ON records(kind, json_extract(body, '$.url'));
                CREATE INDEX IF NOT EXISTS records_status ON records(kind, json_extract(body, '$.status'));
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, body TEXT NOT NULL);
                PRAGMA user_version=1;
            """)
            defaults = ModelSettings().model_dump(exclude={"api_key", "clear_key"})
            conn.execute("INSERT OR IGNORE INTO settings VALUES ('model', ?)", [encode(defaults)])

    def instance_id(self):
        """Random identifier stored beside the data; it reveals nothing about the path."""
        path = self.directory / ".instance-id"
        if not path.exists():
            path.write_text(uuid.uuid4().hex + "\n", encoding="utf-8", newline="\n")
        return path.read_text(encoding="utf-8").strip()

    @contextmanager
    def connect(self, write=False):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        # The page cache lives only for this connection. Organize and list scans
        # exceed SQLite's 2 MB default; idle probes are unaffected.
        conn.execute("PRAGMA cache_size=-16000")
        conn.execute("PRAGMA temp_store=MEMORY")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _put(self, conn, kind, body, key=None):
        body = dict(body)
        body.setdefault("id", uid())
        body.setdefault("created", now())
        body["updated"] = now()
        conn.execute("""INSERT INTO records VALUES (?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET body=excluded.body, updated=excluded.updated,
            fingerprint=COALESCE(excluded.fingerprint,records.fingerprint)""",
            [body["id"], kind, key, encode(body), body["created"], body["updated"]])
        return body

    def _writer(self, conn):
        """Join a caller's transaction for compound writes, or own a standalone one."""
        return self.connect(True) if conn is None else nullcontext(conn)

    def put(self, kind, body, key=None):
        with self.connect(True) as conn:
            return self._put(conn, kind, body, key)

    def get(self, kind, identifier, conn=None):
        if conn is None:
            with self.connect() as connection:
                return self.get(kind, identifier, connection)
        row = conn.execute("SELECT body FROM records WHERE kind=? AND id=?", [kind, identifier]).fetchone()
        if not row:
            raise Missing("记录不存在。")
        return json.loads(row[0])

    def all(self, kind, conn=None):
        if conn is None:
            with self.connect() as connection:
                return self.all(kind, connection)
        return [json.loads(row[0]) for row in conn.execute("SELECT body FROM records WHERE kind=? ORDER BY created DESC, rowid DESC", [kind])]

    def setting(self):
        with self.connect() as conn:
            return json.loads(conn.execute("SELECT body FROM settings WHERE key='model'").fetchone()[0])

    def save_setting(self, body):
        with self.connect(True) as conn:
            conn.execute("UPDATE settings SET body=? WHERE key='model'", [encode(body)])

    def update_setting(self, transform):
        """Read-modify-write in one transaction so concurrent saves cannot drop a secret."""
        with self.connect(True) as conn:
            current = json.loads(conn.execute("SELECT body FROM settings WHERE key='model'").fetchone()[0])
            saved = transform(current)
            conn.execute("UPDATE settings SET body=? WHERE key='model'", [encode(saved)])
            return saved

    def save_plan(self, plan, identifier=None):
        body = plan.model_dump(mode="json")
        with self.connect(True) as conn:
            prior = self.get("plan", identifier, conn) if identifier else {}
            next_run = prior.get("next_run")
            if body["enabled"] and (not prior.get("enabled") or prior.get("interval_minutes") != body["interval_minutes"]):
                next_run = now()
            if not body["enabled"]:
                next_run = None
            return self._put(conn, "plan", {**prior, **body, "next_run": next_run, "schedule_error": ""})

    def enqueue(self, plan_id, automatic=False, *, quick=None, stop_mode=None, seconds=None):
        with self.connect(True) as conn:
            plan = quick.model_dump(mode="json") if quick is not None else self.get("plan", plan_id, conn)
            if automatic and (not plan["enabled"] or not plan.get("next_run") or plan["next_run"] > now()):
                return None
            active = conn.execute("SELECT body FROM records WHERE kind='run' AND json_extract(body,'$.status') IN ('queued','running')").fetchall()
            if any(json.loads(row[0])["plan_id"] == plan_id for row in active):
                if automatic:
                    return None
                raise Conflict("此计划已有排队或运行中的任务。")
            if len(active) >= 20:
                raise Conflict("待运行任务已达 20 个，请稍后再试。")
            model = json.loads(conn.execute("SELECT body FROM settings WHERE key='model'").fetchone()[0])
            if plan["use_llm"] and (not model.get("model") or plan["max_llm_calls"] == 0):
                raise ValueError("计划启用了 LLM，请先填写提取模型并将每轮调用上限设为正数。")
            snapshot = Plan.model_validate({k: plan[k] for k in Plan.model_fields}).model_dump(mode="json")
            if quick is not None:
                snapshot.update(quick_collect=True, stop_mode=stop_mode, max_duration_seconds=seconds)
            # The API key stays out of run records; the worker reads the protected value at run time.
            public_model = {k: v for k, v in model.items() if k != "secret"}
            run = self._put(conn, "run", {"plan_id": plan_id, "plan_name": plan["name"], "status": "queued",
                "automatic": automatic, "plan_snapshot": snapshot, "model_snapshot": public_model,
                "extractor_model": model.get("model", "") if plan["use_llm"] else "",
                "cancel_requested": False, "started": None, "finished": None,
                "counts": {"discovered": 0, "fetched": 0, "new_cases": 0, "duplicates": 0, "leads": 0, "skipped": 0, "errors": 0, "llm_calls": 0},
                "events": [], "errors": []})
            if plan["enabled"]:
                plan["next_run"] = (datetime.now(timezone.utc) + timedelta(minutes=plan["interval_minutes"])).isoformat(timespec="seconds")
                plan["schedule_error"] = ""
                self._put(conn, "plan", plan)
            return run

    def defer_plan(self, snapshot):
        """Record a scheduling failure only if the plan has not since changed."""
        with self.connect(True) as conn:
            plan = self.get("plan", snapshot["id"], conn)
            if plan != snapshot:
                return False
            plan["schedule_error"] = "自动任务暂未启动：检查模型设置或等待队列空位。"
            plan["next_run"] = (datetime.now(timezone.utc) + timedelta(minutes=min(plan["interval_minutes"], 15))).isoformat(timespec="seconds")
            self._put(conn, "plan", plan)
            return True

    def update_run(self, identifier, **changes):
        with self.connect(True) as conn:
            record = self.get("run", identifier, conn)
            record.update(changes)
            return self._put(conn, "run", record)

    def cancel_run(self, identifier):
        with self.connect(True) as conn:
            record = self.get("run", identifier, conn)
            if record["status"] == "queued":
                record.update(status="cancelled", finished=now())
            elif record["status"] == "running":
                record["cancel_requested"] = True
            return self._put(conn, "run", record)

    def has_queued(self):
        # Read-only probe so an idle worker does not take the write lock every tick.
        with self.connect() as conn:
            return conn.execute("SELECT 1 FROM records WHERE kind='run' AND json_extract(body,'$.status')='queued' LIMIT 1").fetchone() is not None

    def claim_run(self):
        with self.connect(True) as conn:
            row = conn.execute("SELECT body FROM records WHERE kind='run' AND json_extract(body,'$.status')='queued' ORDER BY created,rowid LIMIT 1").fetchone()
            if not row:
                return None
            record = json.loads(row[0])
            record.update(status="running", started=now())
            return self._put(conn, "run", record)

    def recover_runs(self):
        with self.connect(True) as conn:
            for record in self.all("run", conn):
                changed = False
                if "secret" in record.get("model_snapshot", {}):
                    # Runs written before the snapshot change must not keep the protected key.
                    record["model_snapshot"].pop("secret", None)
                    changed = True
                if record["status"] == "running":
                    record.update(status="interrupted", finished=now())
                    record["events"].append({"time": now(), "message": "上次进程退出时任务未结束。已保存结果保留；如需继续，请新建一轮采集。", "url": ""})
                    changed = True
                if changed:
                    self._put(conn, "run", record)

    def seen_urls(self, plan_id):
        """Use the plan's most recent extraction, not another plan's last article status."""
        latest = {}

        def remember(url, when, sequence, incomplete):
            if url and (url not in latest or (when, sequence) > latest[url][:2]):
                latest[url] = (when, sequence, incomplete)

        with self.connect() as conn:
            rows = conn.execute("""SELECT json_extract(a.body,'$.url'),
                    json_extract(p.body,'$.aliases'),
                    CASE WHEN json_extract(a.body,'$.plan_id')=? THEN json_extract(a.body,'$.requested_url') END,
                    COALESCE(json_extract(p.body,'$.incomplete'), json_extract(a.body,'$.status')='extract_error'),
                    COALESCE(json_extract(p.body,'$.attempted_at'),p.updated,a.updated), COALESCE(p.rowid,a.rowid)
                FROM records AS a LEFT JOIN records AS p
                    ON p.kind='article_progress' AND p.fingerprint=(? || ':' || a.id)
                WHERE a.kind='article' AND (p.id IS NOT NULL OR (json_extract(a.body,'$.status')!='error'
                    AND EXISTS(SELECT 1 FROM json_each(a.body,'$.plan_ids') WHERE value=?)))""",
                [plan_id, plan_id, plan_id])
            for url, aliases, legacy, incomplete, attempted, sequence in rows:
                remember(url, attempted, sequence, incomplete)
                # A redirect can change destinations. Revisiting its old target
                # directly must not override the last attempt via that redirect.
                if aliases:
                    for alias, when in json.loads(aliases).items():
                        remember(alias, when, sequence, incomplete)
                else:
                    remember(legacy, attempted, sequence, incomplete)
        return {url for url, (_, _, incomplete) in latest.items() if not incomplete}

    def seen_url(self, url, plan_id):
        return url in self.seen_urls(plan_id)

    def save_article_progress(self, body, incomplete):
        """Commit a page and its plan-local progress; return exact pairs to skip on resume."""
        with self.connect(True) as conn:
            article = self.save_article(body, conn=conn)
            article_id, plan_id = article["id"], article["plan_id"]
            key = plan_id + ":" + article_id
            found = conn.execute("SELECT body FROM records WHERE kind='article_progress' AND fingerprint=?", [key]).fetchone()
            prior = json.loads(found[0]) if found else {}
            accepted = []
            if incomplete and prior.get("incomplete"):
                accepted = prior.get("accepted")
                if accepted is None:
                    # Older partials predate exact per-attempt membership.
                    accepted = [row[0] for row in conn.execute("""SELECT fingerprint FROM records WHERE kind='case'
                        AND EXISTS(SELECT 1 FROM json_each(records.body,'$.plan_ids') WHERE value=?)
                        AND EXISTS(SELECT 1 FROM json_each(records.body,'$.evidence') WHERE json_extract(value,'$.article_id')=?)""",
                        [plan_id, article_id]) if row[0]]
            attempted = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            aliases = prior.get("aliases", {})
            requested = article.get("requested_url")
            if requested and requested != article["url"]:
                aliases[requested] = attempted
            self._put(conn, "article_progress", {**prior, "article_id": article_id, "plan_id": plan_id,
                      "aliases": aliases, "incomplete": incomplete, "accepted": accepted,
                      "status": article["status"], "attempted_at": attempted}, key)
            return article, set(accepted)

    def remember_completed_redirect(self, article):
        """Attach an alias only to a successful extraction of this exact snapshot by this plan."""
        with self.connect(True) as conn:
            row = conn.execute("""SELECT p.body FROM records a JOIN records p
                ON p.kind='article_progress' AND p.fingerprint=(? || ':' || a.id)
                WHERE a.kind='article' AND a.fingerprint=?""", [article["plan_id"], _article_key(article)]).fetchone()
            progress = json.loads(row[0]) if row else {}
            if progress.get("incomplete") or progress.get("status") not in ("lead", "collected"):
                return False
            progress["aliases"][article["requested_url"]] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            self._put(conn, "article_progress", progress)
            return True

    def _record_run_result(self, conn, run_id, *, article_id=None, case_id=None):
        if not run_id:
            return
        found = conn.execute("SELECT body FROM records WHERE kind='run_result' AND fingerprint=?", [run_id]).fetchone()
        result = json.loads(found[0]) if found else {"run_id": run_id, "article_ids": [], "case_ids": []}
        changed = not found
        for field, identifier in (("article_ids", article_id), ("case_ids", case_id)):
            if identifier and identifier not in result[field]:
                result[field].append(identifier)
                changed = True
        if changed:
            self._put(conn, "run_result", result, run_id)

    def _preserve_legacy_run(self, conn, run_id):
        """Before replacing a legacy pointer, retain only associations still known."""
        if not run_id or conn.execute("SELECT 1 FROM records WHERE kind='run_result' AND fingerprint=?", [run_id]).fetchone():
            return
        articles = [row[0] for row in conn.execute("SELECT id FROM records WHERE kind='article' AND json_extract(body,'$.run_id')=?", [run_id])]
        cases = [row[0] for row in conn.execute("""SELECT id FROM records WHERE kind='case'
            AND EXISTS(SELECT 1 FROM json_each(records.body,'$.evidence') AS ev
                JOIN records AS art ON art.kind='article' AND art.id=json_extract(ev.value,'$.article_id')
                WHERE json_extract(art.body,'$.run_id')=?)""", [run_id])]
        self._put(conn, "run_result", {"run_id": run_id, "article_ids": articles, "case_ids": cases}, run_id)

    @staticmethod
    def _run_filter(field, legacy_clause):
        # A saved membership is exact. Legacy reads retain their previous
        # behavior only while no membership has been recorded for that run.
        return ("(id IN (SELECT member.value FROM records AS result, "
                f"json_each(result.body,'$.{field}') AS member WHERE result.kind='run_result' AND result.fingerprint=?) "
                "OR (NOT EXISTS(SELECT 1 FROM records AS result WHERE result.kind='run_result' AND result.fingerprint=?) "
                f"AND ({legacy_clause})))")

    def save_article(self, body, *, conn=None):
        key = _article_key(body)
        with self._writer(conn) as conn:
            found = conn.execute("SELECT body FROM records WHERE kind='article' AND fingerprint=?", [key]).fetchone()
            prior = json.loads(found[0]) if found else {}
            self._preserve_legacy_run(conn, prior.get("run_id"))
            plans = list(dict.fromkeys([*prior.get("plan_ids", []), body["plan_id"]]))
            saved = self._put(conn, "article", {**prior, **body, "plan_ids": plans}, key)
            self._record_run_result(conn, saved.get("run_id"), article_id=saved["id"])
            return saved

    def update_article(self, identifier, *, conn=None, **changes):
        """Change only the named fields of a stored article, inside one transaction."""
        with self._writer(conn) as conn:
            record = self.get("article", identifier, conn)
            record.update(changes)
            return self._put(conn, "article", record)

    def ingest_case(self, case, article, plan_id, *, conn=None, track_progress=False):
        key = fingerprint(case)
        evidence = {"article_id": article["id"], "url": article["url"], "title": article["title"],
                    "published_date": article.get("published_date", ""), "date_basis": article.get("date_basis", "unknown"),
                    "collected_at": article["collected_at"], "content_hash": article["content_hash"],
                    "evidence_quote": case["evidence_quote"], "attribution_quote": case["attribution_quote"]}
        with self._writer(conn) as conn:
            if track_progress:
                # A merged case's plan_ids and evidence are independent sets.
                # Track this exact intake atomically even when the case already exists.
                stamp = now()
                conn.execute("""UPDATE records SET body=json_set(body,'$.accepted[#]',?,'$.updated',?), updated=?
                    WHERE kind='article_progress' AND fingerprint=?""", [key, stamp, stamp, plan_id + ":" + article["id"]])
            found = conn.execute("SELECT body FROM records WHERE kind='case' AND fingerprint=?", [key]).fetchone()
            if found:
                body = json.loads(found[0])
                self._record_run_result(conn, article.get("run_id"), article_id=article["id"], case_id=body["id"])
                changed = False
                if not any(e["article_id"] == article["id"] for e in body["evidence"]):
                    body["evidence"].append(evidence)
                    changed = True
                if plan_id not in body["plan_ids"]:
                    body["plan_ids"].append(plan_id)
                    changed = True
                if not changed:
                    # A repeat visit is not a revision. Keep optimistic review
                    # versions and approved rule support stable until evidence changes.
                    return body, False
                body["version"] += 1
                return self._put(conn, "case", body, key), False
            body = {**case, "article_id": article["id"], "source_url": article["url"], "source_title": article["title"],
                    "published_date": article.get("published_date", ""), "collected_at": article["collected_at"],
                    "evidence": [evidence], "plan_ids": [plan_id], "version": 1}
            saved = self._put(conn, "case", body, key)
            self._record_run_result(conn, article.get("run_id"), article_id=article["id"], case_id=saved["id"])
            return saved, True

    def save_production(self, body):
        key = body.get("fingerprint")
        with self.connect(True) as conn:
            if key:
                found = conn.execute("SELECT body FROM records WHERE kind='production_instance' AND fingerprint=?", [key]).fetchone()
                if found:
                    return json.loads(found[0])
            return self._put(conn, "production_instance", body, key)

    def production_instances(self):
        return self.all("production_instance")

    def review_production(self, identifier, *, version, approval, reviewer, review_note="", language_pair=None):
        if approval not in PRODUCTION_APPROVALS or not normalized(reviewer):
            raise ValueError("请选择有效状态并填写复核人。")
        if approval == "archived" and not normalized(review_note):
            raise ValueError("归档生产实例请填写说明。")
        with self.connect(True) as conn:
            prior = self.get("production_instance", identifier, conn)
            current_version = int(prior.get("version", 1))
            if current_version != version:
                raise Conflict("生产实例已有新修订，请刷新后再保存。")
            from .production import PRODUCTION_RULE_MAX_UTF16, utf16_len
            if approval == "approved" and utf16_len(str(prior.get("text") or "").strip()) > PRODUCTION_RULE_MAX_UTF16:
                raise ValueError("单条生产实例超过 2,000 字符上限，请分条录入后再标记为已核对。")
            pair = prior.get("language_pair", "") if language_pair is None else normalize_production_pair(language_pair)
            updated = {
                **prior,
                "approval": approval,
                "status": PRODUCTION_APPROVALS[approval],
                "reviewer": normalized(reviewer),
                "review_note": str(review_note or "").strip(),
                "language_pair": pair,
                "instance_kind": "production",
                "purpose": "人工清单",
                "boundary": "不能据此自动判定",
                "version": current_version + 1,
                "reviewed_at": now(),
            }
            new_key = hashlib.sha256((pair + "\n" + updated["text"]).encode() if pair else updated["text"].encode()).hexdigest()
            updated["fingerprint"] = new_key
            try:
                return self._put(conn, "production_instance", updated, new_key)
            except sqlite3.IntegrityError as exc:
                raise Conflict("修改后的语言对与生产实例正文与现有记录重复。") from exc

    def verify_health(self):
        """Read-only SQLite integrity and domain invariant self-check."""
        with self.connect() as conn:
            integrity = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
            counts = dict(conn.execute("SELECT kind, count(*) FROM records GROUP BY kind").fetchall())
            anomalies = []
            if integrity != "ok":
                anomalies.append(f"SQLite quick_check 异常：{integrity}")
            orphan_evidence = conn.execute("""
                SELECT count(*) FROM records AS c, json_each(json_extract(c.body,'$.evidence')) AS ev
                WHERE c.kind='case' AND NOT EXISTS(
                    SELECT 1 FROM records AS a WHERE a.kind='article' AND a.id=json_extract(ev.value,'$.article_id')
                )
            """).fetchone()[0]
            if orphan_evidence:
                anomalies.append(f"发现 {orphan_evidence} 条案例证据指向缺失的来源快照。")
            prod_in_cases = conn.execute("""
                SELECT count(*) FROM records WHERE kind='case' AND json_extract(body,'$.instance_kind')='production'
            """).fetchone()[0]
            if prod_in_cases:
                anomalies.append(f"发现 {prod_in_cases} 条生产实例混入案例表。")
            invalid_active_rules = conn.execute("""
                SELECT count(*) FROM records AS r WHERE r.kind='knowledge_rule'
                AND json_extract(r.body,'$.status')='active'
                AND (
                    IFNULL(json_extract(r.body,'$.stale'),0)=1
                    OR NOT EXISTS(
                        SELECT 1 FROM json_each(json_extract(r.body,'$.support_ids')) AS sup
                        JOIN records AS k ON k.kind='knowledge_item' AND k.id=sup.value
                        WHERE json_extract(k.body,'$.status')='reviewed'
                    )
                )
            """).fetchone()[0]
            if invalid_active_rules:
                anomalies.append(f"发现 {invalid_active_rules} 条已启用规则缺少已复核支持或已过期。")
            return {
                "ok": integrity == "ok" and not anomalies,
                "sqlite_integrity": integrity,
                "checked_at": now(),
                "counts": counts,
                "anomalies": anomalies,
            }

    def review_case(self, identifier, review, *, conn=None):
        body = review.model_dump()
        with self._writer(conn) as conn:
            prior = self.get("case", identifier, conn)
            if prior["version"] != body.pop("version"):
                raise Conflict("案例已有新修订或新证据，请刷新后再保存。")
            # Keep the original provenance (source / suggestion) unless the analysis text itself was changed.
            analysis_changed = any(body.get(k) != prior.get(k) for k in ("error_analysis", "analysis_quote", "prevention"))
            basis = "manual" if analysis_changed else prior.get("analysis_basis", "suggestion")
            revised = {**prior, **body, "version": prior["version"] + 1, "reviewed_at": now(), "analysis_basis": basis}
            if prior["status"] == "verified" and body["status"] == "verified" and not body["review_note"]:
                raise ValueError("修改已复核案例请填写本次复核说明。")
            try:
                saved = self._put(conn, "case", revised, fingerprint(revised))
            except sqlite3.IntegrityError as exc:
                raise Conflict("修改后的语言对和双语文本与另一案例重复。") from exc
            self._put(conn, "revision", {"case_id": identifier, "before": prior, "after_version": saved["version"], "reviewer": body["reviewer"], "note": body["review_note"]})
            return saved

    def record_page(self, where, values, order, page, page_size, *, all_rows=False, projection="body", fields=(), conn=None):
        """Read a list and its total from one snapshot. SQL fragments come from the callers' allowlists."""
        if conn is None:
            with self.connect() as connection:
                connection.execute("BEGIN")
                return self.record_page(where, values, order, page, page_size, all_rows=all_rows,
                                        projection=projection, fields=fields, conn=connection)
        if fields and projection == "body":
            projection = "json_extract(body," + ",".join("'$." + field + "'" for field in fields) + ")"
        sql = f"SELECT {projection} FROM records WHERE {where} ORDER BY {order}"
        args = list(values)
        if not all_rows:
            sql += " LIMIT ? OFFSET ?"
            args.extend([page_size, (page - 1) * page_size])
        decoded = (json.loads(row[0]) for row in conn.execute(sql, args))
        items = [dict(zip(fields, row)) for row in decoded] if fields else list(decoded)
        if all_rows:
            total = len(items)
        elif len(items) < page_size and (items or page == 1):
            total = (page - 1) * page_size + len(items)
        else:
            total = conn.execute("SELECT count(*) FROM records WHERE " + where, values).fetchone()[0]
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    def query_cases(self, filters=None, page=1, page_size=40, all_rows=False, *, conn=None, view="full"):
        filters = filters or {}
        clauses, values = ["kind='case'"], []
        for field in ("source_lang", "target_lang"):
            if filters.get(field):
                # Align with case_in_scope BCP-47 prefix semantics ("en" matches "en" and "en-US") using literal substr.
                clauses.append(
                    f"(lower(json_extract(body,'$.{field}'))=lower(?) OR "
                    f"substr(lower(IFNULL(json_extract(body,'$.{field}'),'')),1,length(?)+1)=lower(?)||'-')"
                )
                values.extend([filters[field]] * 3)
        for field in ("status", "region", "content_type", "translation_origin", "error_type",
                      "analysis_basis", "extraction_method"):
            if filters.get(field):
                clauses.append(f"lower(json_extract(body,'$.{field}'))=lower(?)")
                values.append(filters[field])
        for field, operator in (("start_date", ">="), ("end_date", "<=")):
            if filters.get(field):
                clauses.append("json_extract(body,'$.published_date') != ''")
                clauses.append(f"json_extract(body,'$.published_date'){operator}?")
                values.append(filters[field])
        if filters.get("plan_id"):
            clauses.append("EXISTS(SELECT 1 FROM json_each(json_extract(records.body,'$.plan_ids')) WHERE value=?)")
            values.append(filters["plan_id"])
        if filters.get("run_id"):
            legacy = ("EXISTS(SELECT 1 FROM json_each(json_extract(records.body,'$.evidence')) AS ev WHERE "
                           "EXISTS(SELECT 1 FROM records AS art WHERE art.kind='article' "
                           "AND art.id=json_extract(ev.value,'$.article_id') AND json_extract(art.body,'$.run_id')=?))")
            clauses.append(self._run_filter("case_ids", legacy))
            values.extend([filters["run_id"]] * 3)
        if filters.get("case_ids"):
            # Explicit selection scope (batch export). Missing ids are simply absent.
            ids = [value.strip() for value in filters["case_ids"].split(",") if value.strip()][:200]
            if ids:
                clauses.append("id IN (" + ",".join("?" * len(ids)) + ")")
                values.extend(ids)
            else:
                clauses.append("0=1")
        if filters.get("q"):
            # Search the reusable lessons and every merged source, not only the
            # first article and the original error pair. Keep literal matching:
            # percent signs and underscores in UI strings are not wildcards.
            search_fields = ("source_text", "translated_text", "corrected_text", "error_analysis",
                             "prevention", "context", "source_title", "source_url", "tool_name",
                             "model_name", "evidence_quote", "attribution_quote", "analysis_quote",
                             "review_note")
            evidence_fields = ("title", "url", "evidence_quote", "attribution_quote")
            matches = [f"instr(lower(json_extract(body,'$.{field}')), lower(?))>0" for field in search_fields]
            matches.append("EXISTS(SELECT 1 FROM json_each(json_extract(records.body,'$.evidence')) AS evidence WHERE "
                           + " OR ".join(f"instr(lower(json_extract(evidence.value,'$.{field}')), lower(?))>0"
                                         for field in evidence_fields) + ")")
            clauses.append("(" + " OR ".join(matches) + ")")
            values.extend([filters["q"]] * (len(search_fields) + len(evidence_fields)))
        where = " AND ".join(clauses)
        # List-only view option; exports keep the stable creation order.
        order = {"published_desc": "json_extract(body,'$.published_date') DESC, created DESC, rowid DESC",
                 "published_asc": "(json_extract(body,'$.published_date')=''), json_extract(body,'$.published_date') ASC, created DESC, rowid DESC",
                 }.get(filters.get("sort") or "collected", "created DESC, rowid DESC")
        projection, fields = "body", ()
        if view == "ids":
            projection = "json_object('id',id)"
        elif view == "summary":
            paths = ",".join("'$." + key + "'" for key in _CASE_LIST_FIELDS)
            projection = f"json_insert(json_extract(body,{paths}),'$[#]',COALESCE(json_array_length(body,'$.evidence'),0))"
            fields = (*_CASE_LIST_FIELDS, "evidence_count")
        return self.record_page(where, values, order, page, page_size, all_rows=all_rows, conn=conn,
                                projection=projection, fields=fields)

    @staticmethod
    def training_links(conn):
        """Stream the full library's grouping inputs without keeping out-of-scope case bodies."""
        rows = conn.execute("""SELECT json_extract(body,'$.id','$.source_text','$.holdout','$.evidence')
            FROM records WHERE kind='case' AND IFNULL(json_extract(body,'$.instance_kind'),'')!='production'""")
        for row in rows:
            identifier, source, holdout, evidence = json.loads(row[0])
            yield {"id": identifier, "source_text": source, "holdout": holdout, "evidence": evidence or []}

    def article_list(self, page=1, status="", plan_id="", run_id=""):
        clauses, values = ["kind='article'"], []
        if status:
            clauses.append("json_extract(body,'$.status')=?")
            values.append(status)
        if plan_id:
            clauses.append("EXISTS(SELECT 1 FROM json_each(json_extract(records.body,'$.plan_ids')) WHERE value=?)")
            values.append(plan_id)
        if run_id:
            clauses.append(self._run_filter("article_ids", "json_extract(body,'$.run_id')=?"))
            values.extend([run_id] * 3)
        return self.record_page(" AND ".join(clauses), values, "updated DESC,rowid DESC", page, 30,
                                projection="json_remove(body,'$.text','$.structured')")

    RUN_EVENTS_SHOWN = 100

    def recent_runs(self, conn=None, *, include_logs=True):
        """Dashboard view: the latest runs, each with at most the newest log lines.

        Polls that only show counters can omit event text and the plan snapshot.
        The default keeps the previous payload, including the full event total.
        """
        if conn is None:
            with self.connect() as connection:
                return self.recent_runs(connection, include_logs=include_logs)
        column = "json_remove(body,'$.model_snapshot')" if include_logs else "json_remove(body,'$.model_snapshot','$.events','$.plan_snapshot')"
        runs = [json.loads(row[0]) for row in conn.execute(
            "SELECT " + column + " FROM records WHERE kind='run' ORDER BY created DESC,rowid DESC LIMIT 50")]
        for run in runs:
            if include_logs:
                events = run.get("events", [])
                run["events_total"] = len(events)
                run["events"] = events[-self.RUN_EVENTS_SHOWN:]
            else:
                run["events"] = []
                run["events_total"] = 0
        return runs

    def source_outcomes(self):
        """Count distinct public URLs; a merged case can credit several sources."""
        with self.connect() as conn:
            # Aggregate the statuses before joining to articles. Do not return
            # the page text, query string, or individual evidence to the UI.
            rows = conn.execute("""
                WITH linked AS (
                    SELECT json_extract(ev.value, '$.article_id') AS article_id,
                           max(json_extract(c.body, '$.status') = 'verified') AS verified
                    FROM records c, json_each(c.body, '$.evidence') ev
                    WHERE c.kind = 'case'
                    GROUP BY 1
                )
                SELECT json_extract(a.body, '$.url'), max(linked.article_id IS NOT NULL),
                       max(coalesce(linked.verified, 0))
                FROM records a LEFT JOIN linked ON linked.article_id = a.id
                WHERE a.kind = 'article' AND length(json_extract(a.body, '$.text')) > 0
                GROUP BY 1
            """)
            sources = {}
            for url, linked, verified in rows:
                try:
                    parsed = urlsplit(url or "")
                    if parsed.scheme not in ("http", "https") or not parsed.hostname:
                        continue
                    host = parsed.hostname
                except ValueError:
                    continue
                row = sources.setdefault(host, {"host": host, "pages": 0, "with_cases": 0, "verified": 0})
                row["pages"] += 1
                row["with_cases"] += linked
                row["verified"] += verified
        ordered = sorted(sources.values(), key=lambda x: (-x["pages"], -x["verified"], x["host"]))
        return {"total": len(ordered), "items": ordered[:20]}

    def stats(self, conn=None):
        if conn is None:
            with self.connect() as connection:
                connection.execute("BEGIN")
                return self.stats(connection)
        counts = dict(conn.execute("SELECT kind,count(*) FROM records WHERE kind IN ('article','plan','production_instance') GROUP BY kind"))
        statuses, categories = {}, {}
        for status, category, count in conn.execute("""SELECT json_extract(body,'$.status'),json_extract(body,'$.error_type'),count(*)
                FROM records WHERE kind='case' GROUP BY 1,2"""):
            statuses[status] = statuses.get(status, 0) + count
            if status is not None and status != "rejected":
                categories[category] = categories.get(category, 0) + count
        return {
            "cases": sum(statuses.values()),
            "articles": counts.get("article", 0),
            "plans": counts.get("plan", 0),
            "production_instances": counts.get("production_instance", 0),
            "statuses": statuses,
            "categories": categories,
        }
