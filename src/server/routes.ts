/**
 * Express API router and static file whitelist for the Translation Errors workbench.
 */
import crypto from "node:crypto";
import path from "node:path";
import express, { NextFunction, Request, Response } from "express";
import {
  CONTENT_TYPES,
  DEFAULT_PLAN,
  DETECTOR_MODES,
  ERROR_TYPES,
  ORIGINS,
  PRODUCTION_APPROVALS,
  SEARCH_PROVIDERS,
  SEVERITIES,
  STATUSES,
  VERSION,
} from "./constants";
import { buildCsv, evaluateDetector, normalized, stripPreview } from "./rulesEngine";
import { CaseRecord, HttpError, KnowledgeItem, KnowledgeRule, MemoryStore } from "./store";

const STATIC_ASSETS = new Set(["app.js", "style.css", "knowledge.js", "common.js", "hs-connect.js"]);

function queryParams(req: Request, keys: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const key of keys) {
    const val = req.query[key];
    out[key] = typeof val === "string" ? val.slice(0, key === "case_ids" ? 6600 : 500) : "";
  }
  return out;
}

/** Minimal valid uncompressed ZIP archive builder (zero external dependencies). */
function buildZip(files: Array<{ name: string; content: string }>): Buffer {
  const crcTable = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    crcTable[i] = c >>> 0;
  }
  const crc32 = (buf: Buffer) => {
    let c = 0xffffffff;
    for (let i = 0; i < buf.length; i++) c = crcTable[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  };

  const localParts: Buffer[] = [];
  const centralParts: Buffer[] = [];
  let offset = 0;

  for (const file of files) {
    const nameBuf = Buffer.from(file.name, "utf8");
    const dataBuf = Buffer.from(file.content, "utf8");
    const crc = crc32(dataBuf);

    const local = Buffer.alloc(30 + nameBuf.length);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(0, 6);
    local.writeUInt16LE(0, 8);
    local.writeUInt16LE(0, 10);
    local.writeUInt16LE(0, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(dataBuf.length, 18);
    local.writeUInt32LE(dataBuf.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    local.writeUInt16LE(0, 28);
    nameBuf.copy(local, 30);

    const central = Buffer.alloc(46 + nameBuf.length);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(0, 8);
    central.writeUInt16LE(0, 10);
    central.writeUInt16LE(0, 12);
    central.writeUInt16LE(0, 14);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(dataBuf.length, 20);
    central.writeUInt32LE(dataBuf.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt16LE(0, 30);
    central.writeUInt16LE(0, 32);
    central.writeUInt16LE(0, 34);
    central.writeUInt16LE(0, 36);
    central.writeUInt32LE(0, 38);
    central.writeUInt32LE(offset, 42);
    nameBuf.copy(central, 46);

    localParts.push(local, dataBuf);
    centralParts.push(central);
    offset += local.length + dataBuf.length;
  }

  const centralDir = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(files.length, 8);
  eocd.writeUInt16LE(files.length, 10);
  eocd.writeUInt32LE(centralDir.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, centralDir, eocd]);
}

function buildCasesCsv(rows: CaseRecord[]): string {
  const fields = [
    "id",
    "status",
    "source_lang",
    "target_lang",
    "region",
    "content_type",
    "translation_origin",
    "tool_name",
    "model_name",
    "error_type",
    "severity",
    "source_text",
    "translated_text",
    "corrected_text",
    "error_analysis",
    "prevention",
    "source_title",
    "source_url",
    "published_date",
    "reviewer",
  ];
  return buildCsv(
    fields,
    rows.map((r) => Object.fromEntries(fields.map((f) => [f, (r as unknown as Record<string, unknown>)[f] ?? ""]))),
  );
}

function buildKnowledgeCsv(rows: KnowledgeItem[]): string {
  const fields = [
    "id",
    "pair",
    "entry_type",
    "status",
    "domain",
    "dimension",
    "taxonomy_code",
    "error_l1",
    "error_l2",
    "source_text",
    "translated_text",
    "corrected_text",
    "explanation",
    "prevention",
    "model_reported",
    "citation_kind",
    "source_title",
    "source_url",
    "severity_original",
    "frequency",
    "intake_version",
    "sources",
  ];
  return buildCsv(
    fields,
    rows.map((r) =>
      Object.fromEntries(
        fields.map((f) => [
          f,
          f === "sources" ? JSON.stringify(r.sources) : (r as unknown as Record<string, unknown>)[f] ?? "",
        ]),
      ),
    ),
  );
}

function buildKnowledgeRulesCsv(rows: KnowledgeRule[]): string {
  const fields = [
    "id",
    "status",
    "pair",
    "domain",
    "dimension",
    "taxonomy_code",
    "label",
    "check",
    "limitations",
    "support_total",
    "support_reviewed",
    "reported_total",
    "reconstructed_total",
    "sources",
  ];
  return buildCsv(
    fields,
    rows.map((r) => ({
      id: r.id,
      status: r.status,
      pair: r.scope.pair,
      domain: r.scope.domain,
      dimension: r.dimension,
      taxonomy_code: r.taxonomy_code,
      label: r.label,
      check: r.check,
      limitations: r.limitations,
      support_total: r.support_total,
      support_reviewed: r.support_reviewed,
      reported_total: r.reported_total,
      reconstructed_total: r.reconstructed_total,
      sources: JSON.stringify(r.sources),
    })),
  );
}

// Keep all cases connected by source text or document in the same partition.
// One held-out case reserves its entire connected component for evaluation.
export function partitionCases<T extends Pick<CaseRecord, "source_text" | "source_url" | "holdout" | "evidence">>(rows: T[]) {
  const byKey = new Map<string, number>();
  const parent = rows.map((_, i) => i);
  function find(i: number): number {
    while (parent[i] !== i) {
      parent[i] = parent[parent[i]];
      i = parent[i];
    }
    return i;
  }
  rows.forEach((row, i) => {
    function link(kind: string, value: string) {
      if (!value) return;
      const key = `${kind}:${value}`;
      const prior = byKey.get(key);
      if (prior === undefined) byKey.set(key, i);
      else parent[find(i)] = find(prior);
    }
    link("text", normalized(row.source_text));
    link("url", row.source_url);
    for (const ev of row.evidence) {
      link("url", ev.url);
      link("article", ev.article_id);
      link("content", ev.content_hash);
    }
  });
  const held = new Set(rows.flatMap((row, i) => row.holdout ? [find(i)] : []));
  const trainRows: T[] = [], testRows: T[] = [];
  rows.forEach((row, i) => (held.has(find(i)) ? testRows : trainRows).push(row));
  return { trainRows, testRows };
}

export function createApp(webDir: string) {
  const app = express();
  const store = new MemoryStore();
  const sessionToken = crypto.randomBytes(24).toString("base64url");

  app.use((req, res, next) => {
    const host = req.headers.host || "";
    const origin = req.headers.origin;
    if (!/^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$/i.test(host) ||
        (origin && origin !== `http://${host}`) || req.header("Sec-Fetch-Site") === "cross-site") {
      return res.status(403).json({ detail: "仅允许本机同源访问。" });
    }
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Content-Type-Options", "nosniff");
    res.setHeader("X-Frame-Options", "DENY");
    next();
  });
  app.use(express.json({ limit: "30mb" }));

  // Lightweight session token guard for mutating API routes
  app.use("/api", (req: Request, res: Response, next: NextFunction) => {
    if (["POST", "PUT", "DELETE", "PATCH"].includes(req.method)) {
      const provided = req.header("X-TE-Token") || "";
      if (provided !== sessionToken) {
        return res.status(403).json({ detail: "缺少或无效的会话令牌，请刷新页面后重试。" });
      }
    }
    next();
  });

  // --- Status & Bootstrap ---

  app.get("/api/health", (_req, res) => {
    res.json({ app: "Translation Errors", version: VERSION, ok: true, instance: store.instanceId });
  });

  app.get("/api/health/verify", (_req, res) => {
    res.json(store.verifyHealth());
  });

  app.get("/api/bootstrap", (_req, res) => {
    res.json({
      token: sessionToken,
      storage: "memory",
      version: VERSION,
      content_types: CONTENT_TYPES,
      error_types: ERROR_TYPES,
      origins: ORIGINS,
      statuses: STATUSES,
      severities: SEVERITIES,
      search_providers: [...SEARCH_PROVIDERS],
      detector_modes: DETECTOR_MODES,
      production_approvals: PRODUCTION_APPROVALS,
      default_plan: DEFAULT_PLAN,
      settings: store.publicSettings(),
    });
  });

  app.get("/api/dashboard", (req, res) => {
    const includeLogs = req.query.logs !== "0" && req.query.logs !== "false";
    res.json({
      stats: store.stats(),
      plans: [...store.plans.values()],
      runs: store.recentRuns(includeLogs),
    });
  });

  app.get("/api/analytics/matrix", (req, res) => {
    res.json(store.analyticsMatrix(queryParams(req, ["scope", "pair", "domain", "origin"])));
  });

  // --- Plans & Runs ---

  app.post("/api/plans", (req, res) => {
    res.json(store.savePlan(req.body || {}));
  });

  app.put("/api/plans/:id", (req, res) => {
    res.json(store.savePlan(req.body || {}, req.params.id));
  });

  app.post("/api/plans/:id/run", (req, res) => {
    res.json(store.enqueueRun(req.params.id));
  });

  app.post("/api/runs/:id/cancel", (req, res) => {
    res.json(store.cancelRun(req.params.id));
  });

  app.post("/api/quick-collect", (req, res) => {
    res.json(store.enqueueQuickCollect(req.body || {}));
  });

  // --- Model Settings ---

  app.get("/api/settings", (_req, res) => {
    res.json(store.publicSettings());
  });

  app.put("/api/settings", (req, res) => {
    const body = req.body || {};
    const baseUrl = String(body.base_url || store.settings.base_url).trim().replace(/\/+$/, "");
    try {
      const parsed = new URL(baseUrl);
      const isLocal = ["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname);
      if (parsed.username || parsed.password || parsed.search || parsed.hash ||
          (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && isLocal))) {
        throw new Error();
      }
    } catch {
      throw new HttpError(400, "模型地址需为 HTTPS，或本机 HTTP 服务的 API 基础地址。");
    }

    if (new URL(baseUrl).origin !== new URL(store.settings.base_url).origin && !body.api_key &&
        ((store.settings.secret && !body.clear_key) ||
         (store.settings.key_env && body.key_env === store.settings.key_env && process.env[store.settings.key_env]))) {
      throw new HttpError(400, "更换接口主机时请重新填写密钥，或清除原密钥和环境变量名。");
    }
    store.settings.base_url = baseUrl;
    store.settings.model = String(body.model || "").trim().slice(0, 200);
    store.settings.key_env = String(body.key_env || "").trim().slice(0, 100);
    store.settings.max_output_tokens = Math.max(500, Math.min(16000, Number(body.max_output_tokens || 4000)));
    store.settings.token_parameter =
      body.token_parameter === "max_completion_tokens" ? "max_completion_tokens" : "max_tokens";
    store.settings.json_mode = body.json_mode !== false;
    if (body.clear_key) store.settings.secret = "";
    else if (body.api_key) store.settings.secret = String(body.api_key).trim();

    res.json(store.publicSettings());
  });

  app.post("/api/settings/models", (req, res) => {
    const body = req.body || {};
    if (!body.base_url) throw new HttpError(400, "请先填写 API 地址。");
    throw new HttpError(400, "临时演示不提供真实模型目录。请手填模型 ID 或使用 SQLite 工作台。");
  });

  app.post("/api/settings/test", (req, res) => {
    const body = req.body || {};
    const model = String(body.model || store.settings.model || "").trim();
    const key = String(body.api_key || store.settings.secret || (store.settings.key_env ? process.env[store.settings.key_env] : "") || "").trim();
    if (!model) {
      throw new HttpError(400, "请先填写模型 ID 再执行探针测试。");
    }
    if (!key) {
      throw new HttpError(400, "未检测到可用的 API Key 或环境变量密钥，请在服务端环境变量中配置后再测试。");
    }
    throw new HttpError(400, "临时演示只检查配置格式，未验证生成能力。请在 SQLite 工作台中测试。");
  });

  // --- Cases & Articles ---

  const CASE_FILTERS = [
    "q",
    "status",
    "source_lang",
    "target_lang",
    "region",
    "content_type",
    "translation_origin",
    "error_type",
    "analysis_basis",
    "extraction_method",
    "plan_id",
    "start_date",
    "end_date",
    "run_id",
    "case_ids",
    "sort",
  ];

  app.get("/api/cases", (req, res) => {
    const filters = queryParams(req, CASE_FILTERS);
    const page = Math.max(1, Number(req.query.page || 1));
    const pageSize = Math.max(1, Math.min(100, Number(req.query.page_size || 40)));
    const view = typeof req.query.view === "string" ? req.query.view : "full";
    res.json(store.queryCases(filters, page, pageSize, view));
  });

  app.get("/api/cases/:id", (req, res) => {
    res.json(store.getCaseDetail(req.params.id));
  });

  app.put("/api/cases/:id", (req, res) => {
    res.json(store.reviewCase(req.params.id, req.body || {}));
  });

  app.get("/api/articles", (req, res) => {
    const page = Math.max(1, Number(req.query.page || 1));
    const status = typeof req.query.status === "string" ? req.query.status : "";
    const planId = typeof req.query.plan_id === "string" ? req.query.plan_id : "";
    const runId = typeof req.query.run_id === "string" ? req.query.run_id : "";
    res.json(store.listArticles(page, status, planId, runId));
  });

  app.get("/api/articles/:id", (req, res) => {
    const art = store.articles.get(req.params.id);
    if (!art) throw new HttpError(404, "来源正文不存在。");
    res.json(art);
  });

  app.post("/api/articles/:id/cases", (req, res) => {
    res.json(store.addManualCase(req.params.id, req.body || {}));
  });

  // --- Production ---

  app.get("/api/production", (req, res) => {
    const approval = typeof req.query.approval === "string" ? req.query.approval : "";
    const languagePair = typeof req.query.language_pair === "string" ? req.query.language_pair : "";
    res.json(store.listProduction(approval, languagePair));
  });

  app.post("/api/production/preview", (req, res) => {
    const body = req.body || {};
    res.json(stripPreview(String(body.text || ""), Array.isArray(body.names) ? body.names.map(String) : []));
  });

  app.post("/api/production/commit", (req, res) => {
    const body = req.body || {};
    res.json(
      store.commitProduction(
        body.preview,
        Boolean(body.confirmed),
        String(body.languagePair || ""),
        Array.isArray(body.names) ? body.names.map(String) : [],
      ),
    );
  });

  app.get("/api/production/checklist", (req, res) => {
    const onlyApproved = req.query.only_approved === "true" || req.query.only_approved === "1";
    const languagePair = typeof req.query.language_pair === "string" ? req.query.language_pair : "";
    const payload = store.productionChecklist(onlyApproved, languagePair);
    res.setHeader("Content-Disposition", 'attachment; filename="production-checklist.json"');
    res.type("application/json").send(JSON.stringify(payload, null, 2));
  });

  app.put("/api/production/:id", (req, res) => {
    const body = req.body || {};
    res.json(
      store.reviewProduction(req.params.id, {
        version: Number(body.version || 1),
        approval: String(body.approval || "pending"),
        reviewer: String(body.reviewer || ""),
        review_note: String(body.review_note || ""),
        language_pair: body.language_pair !== undefined ? String(body.language_pair) : undefined,
      }),
    );
  });

  // --- Knowledge ---

  const KNOWLEDGE_FILTERS = ["q", "entry_type", "status", "pair", "domain", "taxonomy_code"];
  const RULE_FILTERS = ["q", "status", "pair", "taxonomy_code"];

  app.get("/api/knowledge/dashboard", (_req, res) => {
    res.json(store.knowledgeDashboard());
  });

  app.get("/api/knowledge/items", (req, res) => {
    const filters = queryParams(req, KNOWLEDGE_FILTERS);
    const page = Math.max(1, Number(req.query.page || 1));
    const pageSize = Math.max(1, Math.min(100, Number(req.query.page_size || 30)));
    res.json(store.queryKnowledgeItems(filters, page, pageSize));
  });

  app.get("/api/knowledge/items/:id", (req, res) => {
    const item = store.knowledgeItems.get(req.params.id);
    if (!item) throw new HttpError(404, "知识条目不存在。");
    res.json(item);
  });

  app.put("/api/knowledge/items/:id", (req, res) => {
    res.json(store.reviewKnowledgeItem(req.params.id, req.body || {}));
  });

  app.post("/api/knowledge/observed", (req, res) => {
    res.json(store.addObserved(req.body || {}));
  });

  app.get("/api/knowledge/rules", (_req, res) => {
    res.json({ items: [...store.knowledgeRules.values()] });
  });

  app.post("/api/knowledge/rules/dry-run", (req, res) => {
    res.json(store.dryRunRule("", req.body || {}));
  });

  app.get("/api/knowledge/rules/export.prompt-pack", (req, res) => {
    const fmt = String(req.query.format || "md");
    if (fmt !== "md" && fmt !== "json") throw new HttpError(404, "护栏包导出格式仅支持 md 或 json。");
    const onlyActive = req.query.only_active === "true";
    const rows = store
      .queryKnowledgeRules(queryParams(req, RULE_FILTERS))
      .filter((r) => !r.stale && r.status !== "retired" && (!onlyActive || r.status === "active"));

    if (fmt === "json") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-prompt-pack.json"');
      return res.type("application/json").send(
        JSON.stringify(
          {
            format: "translation-prompt-pack",
            version: VERSION,
            honesty: "以下 Prompt 约束仅作参考护栏，不自动改写或判错。",
            rules: rows.map((r) => ({
              id: r.id,
              pair: r.scope.pair,
              domain: r.scope.domain,
              taxonomy_code: r.taxonomy_code,
              label: r.label,
              status: r.status,
              prompt_guidance: r.prompt_guidance || r.check,
            })),
          },
          null,
          2,
        ),
      );
    }

    const mdLines = [
      "# Translation Errors · Prompt 护栏参考包",
      "",
      "> 说明：基于本地已整理规则生成，仅作 Prompt 编写与人工审校参考，不构成自动判错。",
      "",
      ...rows.flatMap((r) => [
        `## [${r.scope.pair || "通用"} · ${r.scope.domain || "通用"}] ${r.label} (\`${r.taxonomy_code}\`)`,
        `- 状态：${r.status} · 支持 ${r.support_total} 条（已复核 ${r.support_reviewed} 条）`,
        `- 约束条款：${r.prompt_guidance || r.check}`,
        `- 适用边界：${r.limitations}`,
        "",
      ]),
    ];
    res.setHeader("Content-Disposition", 'attachment; filename="translation-prompt-pack.md"');
    res.type("text/markdown; charset=utf-8").send(mdLines.join("\n"));
  });

  app.get("/api/knowledge/rules/export.rule-spec", (req, res) => {
    const onlyActive = req.query.only_active === "true";
    const withDryRun = req.query.with_dry_run === "true";
    const rows = store
      .queryKnowledgeRules(queryParams(req, RULE_FILTERS))
      .filter((r) => !r.stale && r.status !== "retired" && (!onlyActive || r.status === "active"));

    const payload = {
      format: "translation-rule-spec",
      version: VERSION,
      honesty: "规则工程规范默认不自动拦截或改写译文，须经项目复核后按需集成。",
      rules: rows.map((r) => ({
        ...r,
        dry_run: withDryRun && r.detector ? store.dryRunRule(r.id, {}) : null,
      })),
    };
    res.setHeader("Content-Disposition", 'attachment; filename="translation-rule-spec.json"');
    res.type("application/json").send(JSON.stringify(payload, null, 2));
  });

  app.get("/api/knowledge/rules/export.:format", (req, res) => {
    const fmt = req.params.format;
    const rows = store.queryKnowledgeRules(queryParams(req, RULE_FILTERS));
    if (fmt === "checklist" || fmt === "json") {
      const usable = rows.filter((r) => !r.stale && r.status !== "retired");
      const payload = {
        format: "translation-knowledge-checklist",
        version: 1,
        honesty: "人工核查清单，不能据此自动判错或改写译文。",
        rules: usable.map((r) => ({
          id: r.id,
          status: r.status,
          pair: r.scope.pair,
          domain: r.scope.domain,
          taxonomy_code: r.taxonomy_code,
          label: r.label,
          check: r.prompt_guidance || r.check,
          limitations: r.limitations,
          enabled: false,
        })),
      };
      res.setHeader("Content-Disposition", 'attachment; filename="translation-knowledge-checklist.json"');
      return res.type("application/json").send(JSON.stringify(payload, null, 2));
    }
    if (fmt === "jsonl") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-knowledge-rules.jsonl"');
      return res.type("application/x-ndjson").send(rows.map((r) => JSON.stringify(r)).join("\n") + (rows.length ? "\n" : ""));
    }
    if (fmt === "csv") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-knowledge-rules.csv"');
      return res.type("text/csv; charset=utf-8").send(buildKnowledgeRulesCsv(rows));
    }
    throw new HttpError(404, "规则导出格式不存在。");
  });

  app.get("/api/knowledge/rules/:id", (req, res) => {
    const rule = store.knowledgeRules.get(req.params.id);
    if (!rule) throw new HttpError(404, "分类规则不存在。");
    res.json(rule);
  });

  app.put("/api/knowledge/rules/:id", (req, res) => {
    res.json(store.reviewKnowledgeRule(req.params.id, req.body || {}));
  });

  app.put("/api/knowledge/rules/:id/spec", (req, res) => {
    res.json(store.updateRuleSpec(req.params.id, req.body || {}));
  });

  app.post("/api/knowledge/rules/:id/dry-run", (req, res) => {
    res.json(store.dryRunRule(req.params.id, req.body || {}));
  });

  app.put("/api/knowledge/settings", (req, res) => {
    const body = req.body || {};
    const interval = Number(body.interval_minutes || 60);
    const target = Number(body.pair_target || 100);
    if (!Number.isInteger(interval) || interval < 15 || interval > 525600 || !Number.isInteger(target) || target < 1 || target > 100000) {
      throw new HttpError(400, "整理间隔或覆盖目标超出允许范围。");
    }
    store.knowledgeSettings = {
      enabled: Boolean(body.enabled),
      interval_minutes: interval,
      pair_target: target,
      next_run: body.enabled ? new Date(Date.now() + interval * 60_000).toISOString() : null,
    };
    res.json(store.knowledgeSettings);
  });

  app.post("/api/knowledge/organize", (_req, res) => {
    res.json(store.organize(false));
  });

  app.post("/api/knowledge/coverage-plan", (req, res) => {
    const body = req.body || {};
    res.json(store.createCoveragePlan(String(body.pair || ""), Boolean(body.use_llm)));
  });

  app.post("/api/knowledge/source-plan", (req, res) => {
    res.json(store.createSourcePlan(Boolean(req.body?.use_llm)));
  });

  app.post("/api/knowledge/benchmark", (req, res) => {
    res.json(store.benchmark(req.body || {}));
  });

  app.post("/api/knowledge/blindspot-plan", (req, res) => {
    res.json(store.createBlindspotPlan(req.body || {}));
  });

  app.post("/api/knowledge/challenge-seeds", (req, res) => {
    const body = req.body || {};
    const fmt = String(body.format || "json").toLowerCase();
    if (fmt !== "json" && fmt !== "jsonl") throw new HttpError(400, "对抗种子输出格式仅支持 json 或 jsonl。");
    const payload = store.challengeSeeds(body);
    if (fmt === "jsonl") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-challenge-seeds.jsonl"');
      return res.type("application/x-ndjson").send(payload.jsonl);
    }
    res.json(payload);
  });

  app.post("/api/knowledge/semantic-eval", (req, res) => {
    const body = req.body || {};
    const mode = String(body.mode || "gemba_mqm").toLowerCase();
    if (mode !== "gemba_mqm" && mode !== "neural_qe") {
      throw new HttpError(400, "语义评测模式仅支持 gemba_mqm 或 neural_qe。");
    }
    if (mode === "neural_qe" && !String(body.qe_url || "").trim()) {
      throw new HttpError(400, "neural_qe 模式须提供本机或 HTTPS 神经 QE 服务地址（qe_url）。");
    }

    const limit = Math.max(1, Math.min(30, Number(body.limit || 10)));
    const items = store
      .queryKnowledgeItems({ pair: String(body.pair || ""), domain: String(body.domain || "") }, 1, limit)
      .items.filter((i) => i.source_text && i.translated_text);

    const activeDetectors = [...store.knowledgeRules.values()]
      .filter((r) => !r.stale && r.status !== "retired" && r.detector)
      .map((r) => r.detector!);

    const results = items.map((item) => {
      const detHit = activeDetectors.some((d) => evaluateDetector(d, item.source_text, item.translated_text));
      return {
        id: item.id,
        pair: item.pair,
        taxonomy_code: item.taxonomy_code,
        source_text: item.source_text,
        translated_text: item.translated_text,
        flagged: detHit,
        severity: detHit ? item.severity || "major" : "none",
        error_spans: item.error_spans || [],
        rationale: detHit
          ? "本地确定性检测轨命中风险特征；未配置外部裁判模型密钥，仅展示双轨基线诊断。"
          : "未配置外部语义裁判模型密钥；确定性规则未触发，建议人工复核语义一致性。",
      };
    });

    res.json({
      mode,
      evaluated: results.length,
      flagged: results.filter((r) => r.flagged).length,
      errors: [],
      results,
      dual_track: body.include_deterministic
        ? { evaluated: results.length, semantic_only_catches: 0 }
        : null,
      honesty: "当前未连接外部 LLM / 神经 QE 远端端点，结果仅反映本地双轨确定性基线，不自动判错或改写译文。",
    });
  });

  app.post("/api/knowledge/active-probe", (req, res) => {
    const body = req.body || {};
    const targets = Array.isArray(body.targets) ? body.targets : [];
    if (!targets.length) throw new HttpError(400, "请至少填写 1 个待探测模型。");
    const limit = Math.max(1, Math.min(20, Number(body.limit || 5)));
    const seeds = store.challengeSeeds({ pair: String(body.pair || ""), limit }).items;
    res.json({
      probed: seeds.length,
      flagged: 0,
      saved_count: 0,
      errors: targets.map((t: { model?: string }) => ({
        model: String(t.model || "unknown"),
        message: "当前未配置外部模型 API 密钥，跳过远端探针调用（不自动重试）。",
      })),
      results: seeds.map((s) => ({
        ...s,
        outputs: [],
        disagreement: { disagreement_score: 0, signals: [] },
      })),
      honesty: "主动多模型探针需先在「提取模型」中配置有效 API 密钥后方可执行外部翻译请求。",
    });
  });

  app.post("/api/media/extract-pdf", (req, res) => {
    const body = req.body || {};
    const filename = String(body.filename || "paper.pdf").split(/[\\/]/).pop() || "paper.pdf";
    const buf = Buffer.from(String(body.content_base64 || ""), "base64");
    const printable = buf.toString("latin1").replace(/[^\x20-\x7e\r\n]/g, " ").replace(/\s+/g, " ").slice(0, 2000);
    res.json({
      filename,
      extractor: "local-text-preview",
      page_count: 1,
      tables_found: 0,
      text: printable || "（未检测到可直接读取的纯文本流，请先将 PDF 转为 UTF-8 CSV/TSV 或纯文本。）",
      candidates: [],
      candidate_count: 0,
      honesty: "PDF 提取结果仅作本地审阅与线索预览，不自动写入案例库或知识库。",
    });
  });

  app.post("/api/media/ocr", (req, res) => {
    const body = req.body || {};
    const filename = String(body.filename || "screenshot.png").split(/[\\/]/).pop() || "screenshot.png";
    res.json({
      filename,
      extractor: "ocr-unavailable-notice",
      text: "当前云端轻量容器未安装本机 Tesseract OCR 引擎；如需解析截图，请配置支持多模态的视觉 API 或手动转录句对。",
      candidates: [],
      candidate_count: 0,
      honesty: "截图 OCR 结果仅作本地预览，不自动写入案例库或知识库。",
    });
  });

  app.post("/api/knowledge/import/preview", (req, res) => {
    const body = req.body || {};
    const filename = String(body.filename || "").trim();
    const contentBase64 = String(body.content_base64 || "");
    if (!filename || !contentBase64) throw new HttpError(400, "缺少文件名或文件内容。");
    res.json(store.previewImport(filename, Buffer.from(contentBase64, "base64")));
  });

  app.post("/api/knowledge/import/:id/commit", (req, res) => {
    res.json(store.commitImport(req.params.id));
  });

  app.get("/api/knowledge/export.:format", (req, res) => {
    const fmt = req.params.format;
    const rows = store.queryKnowledgeItems(queryParams(req, KNOWLEDGE_FILTERS), 1, 1000, true).items;
    if (fmt === "jsonl") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-knowledge.jsonl"');
      return res.type("application/x-ndjson").send(rows.map((r) => JSON.stringify(r)).join("\n") + (rows.length ? "\n" : ""));
    }
    if (fmt === "csv") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-knowledge.csv"');
      return res.type("text/csv; charset=utf-8").send(buildKnowledgeCsv(rows));
    }
    throw new HttpError(404, "知识导出格式不存在。");
  });

  // --- Case Exports ---

  app.get("/api/export/eval-pairs", (req, res) => {
    const filters = queryParams(req, CASE_FILTERS);
    const selected =
      !filters.status || filters.status === "verified"
        ? store.queryCases({ ...filters, status: "verified" }, 1, 0).items as CaseRecord[]
        : [];
    const lines = selected
      .filter((c) => normalized(c.corrected_text) && normalized(c.corrected_text) !== normalized(c.translated_text))
      .map((c) =>
        JSON.stringify({
          id: c.id,
          pair: `${c.source_lang}>${c.target_lang}`,
          domain: c.content_type,
          error_type: c.error_type,
          source_text: c.source_text,
          bad_translation: c.translated_text,
          good_translation: c.corrected_text,
        }),
      );
    res.setHeader("Content-Disposition", 'attachment; filename="translation-errors-eval-pairs.jsonl"');
    res.type("application/x-ndjson").send(lines.join("\n") + (lines.length ? "\n" : ""));
  });

  app.get("/api/export/:kind", (req, res) => {
    const kind = req.params.kind;
    if (!["jsonl", "csv", "training", "dpo"].includes(kind)) {
      throw new HttpError(404, "导出类型不存在。");
    }
    const filters = queryParams(req, CASE_FILTERS);
    const selected = store.queryCases(filters, 1, 0).items as CaseRecord[];

    if (kind === "jsonl") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-errors.jsonl"');
      return res.type("application/x-ndjson").send(selected.map((c) => JSON.stringify(c)).join("\n") + (selected.length ? "\n" : ""));
    }
    if (kind === "csv") {
      res.setHeader("Content-Disposition", 'attachment; filename="translation-errors.csv"');
      return res.type("text/csv; charset=utf-8").send(buildCasesCsv(selected));
    }

    const eligible = selected.filter(
      (c) =>
        c.status === "verified" &&
        c.source_lang !== "unknown" &&
        c.target_lang !== "unknown" &&
        normalized(c.corrected_text) &&
        normalized(c.corrected_text) !== normalized(c.translated_text),
    );

    // Filters must not remove an intermediate link to a reserved case.
    const reserved = new Set(partitionCases([...store.cases.values()]).testRows.map((c) => c.id));
    const trainRows = eligible.filter((c) => !reserved.has(c.id));
    const testRows = eligible.filter((c) => reserved.has(c.id));
    if (kind === "dpo") {
      const lines = trainRows.map((c) =>
        JSON.stringify({
          id: c.id,
          pair: `${c.source_lang}>${c.target_lang}`,
          prompt: `Translate (${c.source_lang} -> ${c.target_lang}): ${c.source_text}`,
          chosen: c.corrected_text,
          rejected: c.translated_text,
        }),
      );
      res.setHeader("Content-Disposition", 'attachment; filename="translation-errors-dpo.jsonl"');
      return res.type("application/x-ndjson").send(lines.join("\n") + (lines.length ? "\n" : ""));
    }

    const manifest = {
      version: VERSION,
      storage: "memory",
      demo: true,
      selected_total: selected.length,
      eligible_total: eligible.length,
      excluded_total: selected.length - eligible.length,
      train_count: trainRows.length,
      test_count: testRows.length,
      honesty: "临时演示含示例数据，仅供检查导出格式。关联同源文档或重复原文的案例随留出项进入测试集。",
    };
    const zipBuffer = buildZip([
      { name: "manifest.json", content: JSON.stringify(manifest, null, 2) + "\n" },
      { name: "train.jsonl", content: trainRows.map((c) => JSON.stringify(c)).join("\n") + (trainRows.length ? "\n" : "") },
      { name: "test.jsonl", content: testRows.map((c) => JSON.stringify(c)).join("\n") + (testRows.length ? "\n" : "") },
    ]);
    res.setHeader("Content-Disposition", 'attachment; filename="translation-errors-training.zip"');
    return res.type("application/zip").send(zipBuffer);
  });

  // --- Static Frontend Routes (Strict Whitelist) ---

  app.get("/", (_req, res) => {
    res.sendFile(path.join(webDir, "index.html"));
  });

  app.get("/assets/:name", (req, res) => {
    const name = req.params.name;
    if (!STATIC_ASSETS.has(name)) {
      return res.status(404).json({ detail: "资源不存在。" });
    }
    res.sendFile(path.join(webDir, name));
  });

  // Error middleware matching original FastAPI {"detail": "..."} contract
  app.use((err: unknown, _req: Request, res: Response, _next: NextFunction) => {
    if (err instanceof HttpError) {
      return res.status(err.status).json({ detail: err.message });
    }
    return res.status(400).json({ detail: "请求处理失败，请检查输入格式和文件大小。" });
  });

  return app;
}
