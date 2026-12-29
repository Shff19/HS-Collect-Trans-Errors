/**
 * In-memory persistence store mirroring the original SQLite store + Knowledge organizer.
 * Pre-seeded with deterministic, evidence-grounded bilingual translation error examples
 * so every workbench view, review flow, dry-run detector, and export works out of the box.
 */
import crypto from "node:crypto";
import { buildCryptoFinanceBundle } from "./cryptoFinanceCases";
import { buildCuratedWebBundle } from "./curatedWebCases";
import {
  classifyCaseErrorType,
  CONTENT_TYPES,
  DEFAULT_PLAN,
  DETECTOR_MODES,
  ENTRY_TYPE_LABELS,
  ERROR_TYPES,
  KNOWLEDGE_STATUS_LABELS,
  MITIGATION_LAYERS,
  normalizeSeverity,
  ORIGINS,
  PRODUCTION_APPROVALS,
  recommendedLayers,
  RULE_STATUS_LABELS,
  SEARCH_PROVIDERS,
  SEVERITIES,
  STATUSES,
  TAXONOMY,
  TAXONOMY_BY_CODE,
} from "./constants";
import {
  benchmarkDetectors,
  buildChecklistPackage,
  createProductionRecord,
  DetectorSpec,
  dryRunDetector,
  EvalSample,
  generateChallengeSeeds,
  isGroundedInText,
  normalized,
  normalizeLanguagePair,
  ProductionPreview,
  ProductionRecord,
  stripPreview,
  validateDetector,
} from "./rulesEngine";
import {
  buildLeadSummaryNote,
  canonicalizeUrl,
  checkRobotsAllowed,
  computeSimilarGroups,
  DiscoveredCandidate,
  discoverFromProvider,
  ExtractedCaseDraft,
  extractAttributionSuggestion,
  extractStructuredCases,
  extractSurroundingContext,
  filterAndRankCandidates,
  inferErrorDetails,
  parseAndCheckUrlSyntax,
  parseFeedXml,
  parseHtmlDocument,
  safeFetchText,
  scoreCandidateRelevance,
  validatePublicUrl,
} from "./collector";
import {
  buildGroundedExcerptArticleText,
  checkQuickStopCondition,
  MAX_QUICK_ROUNDS,
  QuickCollectConfig,
  resolveActiveQuickModel,
  runGeminiQuickSearchRound,
  runOpenAiCompatQuickRound,
  validateQuickCollectConfig,
} from "./quickCollect";

export class HttpError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export interface ArticleRecord {
  id: string;
  url: string;
  title: string;
  published_date: string;
  collected_at: string;
  status: "collected" | "lead" | "out_of_scope" | "error" | "extract_error";
  note: string;
  text: string;
  plan_id: string;
  run_id: string;
  content_hash: string;
}

export interface EvidenceItem {
  article_id: string;
  url: string;
  title: string;
  published_date: string;
  date_basis: string;
  collected_at: string;
  content_hash: string;
  evidence_quote: string;
}

export interface CaseRecord {
  id: string;
  version: number;
  status: "pending" | "verified" | "rejected";
  source_lang: string;
  target_lang: string;
  region: string;
  content_type: string;
  translation_origin: string;
  tool_name: string;
  model_name: string;
  suggested_origin?: string;
  suggested_tool_name?: string;
  suggested_model_name?: string;
  source_text: string;
  translated_text: string;
  corrected_text: string;
  error_type: string;
  severity: string;
  error_spans: string[];
  error_analysis: string;
  prevention: string;
  evidence_quote: string;
  attribution_quote: string;
  analysis_quote: string;
  context: string;
  prev_context: string;
  next_context: string;
  analysis_basis: "source" | "suggestion" | "manual";
  extraction_method: "structured" | "llm" | "manual";
  extractor_model: string;
  reviewer: string;
  review_note: string;
  holdout: boolean;
  warnings: string[];
  evidence: EvidenceItem[];
  source_url: string;
  source_title: string;
  published_date: string;
  plan_id: string;
  run_id: string;
  created: string;
  updated: string;
}

export interface CaseRevision {
  id: string;
  case_id: string;
  created: string;
  reviewer: string;
  note: string;
  after_version: number;
  before: CaseRecord;
}

export interface PlanRecord {
  id: string;
  name: string;
  enabled: boolean;
  interval_minutes: number;
  keywords: string[];
  language_pairs: string[];
  regions: string[];
  content_types: string[];
  origins: string[];
  start_date: string | null;
  end_date: string | null;
  lookback_days: number;
  include_unknown_scope: boolean;
  include_unknown_date: boolean;
  search: string;
  search_market: string;
  feed_urls: string[];
  page_urls: string[];
  include_domains: string[];
  exclude_domains: string[];
  exclude_keywords: string[];
  max_pages: number;
  max_cases: number;
  request_delay: number;
  use_llm: boolean;
  max_llm_calls: number;
  revisit: boolean;
  next_run: string | null;
  schedule_error: string;
  created: string;
  updated: string;
}

export interface RunRecord {
  id: string;
  plan_id: string;
  plan_name: string;
  status: "queued" | "running" | "completed" | "completed_with_errors" | "cancelled" | "interrupted" | "failed";
  automatic: boolean;
  cancel_requested: boolean;
  created: string;
  started: string | null;
  finished: string | null;
  extractor_model: string;
  counts: {
    discovered: number;
    fetched: number;
    new_cases: number;
    duplicates: number;
    leads: number;
    skipped: number;
    errors: number;
    llm_calls: number;
  };
  errors: Array<{ message: string; url?: string }>;
  events: Array<{ time: string; message: string; url?: string }>;
  events_total: number;
  plan_snapshot: Record<string, unknown>;
}

export interface ModelSettingsStored {
  base_url: string;
  model: string;
  key_env: string;
  secret: string;
  max_output_tokens: number;
  token_parameter: "max_tokens" | "max_completion_tokens";
  json_mode: boolean;
}

export interface KnowledgeSource {
  source_url?: string;
  source_title?: string;
  file?: string;
  sheet?: string;
  row?: number;
  external_id?: string;
  entry_type?: string;
  citation_kind?: string;
  source_status?: string;
  model_reported?: string;
  record_date?: string;
  recorded_at?: string;
  source_text?: string;
  translated_text?: string;
  corrected_text?: string;
  explanation?: string;
  context?: string;
  prevention?: string;
  error_l1?: string;
  error_l2?: string;
  domain?: string;
  severity_original?: string;
}

export interface KnowledgeItem {
  id: string;
  version: number;
  entry_type: "reported" | "observed" | "reconstructed" | "statistical" | "pattern" | "source_note";
  status: "pending" | "reviewed" | "deprecated";
  pair: string;
  source_lang: string;
  target_lang: string;
  domain: string;
  dimension: string;
  taxonomy_code: string;
  label: string;
  error_l1: string;
  error_l2: string;
  unmapped: boolean;
  classification_basis: string;
  source_text: string;
  translated_text: string;
  corrected_text: string;
  error_spans: string[];
  prev_context: string;
  next_context: string;
  explanation: string;
  prevention: string;
  context: string;
  model_reported: string;
  citation_kind: string;
  source_title: string;
  source_url: string;
  severity: string;
  severity_original: string;
  frequency: string;
  intake_version: string;
  reviewer: string;
  review_note: string;
  reviews: Array<{ reviewer: string; review_note: string; status: string; time: string }>;
  sources: KnowledgeSource[];
  source_case_id?: string;
  source_article_id?: string;
  require_second_review?: boolean;
  conflicting_sources?: boolean;
  similar_group_id?: string;
  similar_count?: number;
  created: string;
  updated: string;
}

export interface KnowledgeRule {
  id: string;
  version: number;
  status: "draft" | "active" | "retired";
  stale: boolean;
  taxonomy_code: string;
  dimension: string;
  label: string;
  scope: { pair: string; domain: string };
  check: string;
  limitations: string;
  mitigation_layers: string[];
  prompt_guidance: string;
  detector: DetectorSpec | null;
  support_total: number;
  support_reviewed: number;
  reported_total: number;
  observed_total: number;
  reconstructed_total: number;
  prevention_digest: string[];
  models_reported: Record<string, number>;
  examples: Array<{
    id: string;
    entry_type: string;
    status: string;
    source_text: string;
    translated_text: string;
    corrected_text: string;
  }>;
  sources: Array<{ url: string; title: string }>;
  reviewer: string;
  review_note: string;
  created: string;
  updated: string;
}

export interface KnowledgeSettingsState {
  enabled: boolean;
  interval_minutes: number;
  pair_target: number;
  next_run: string | null;
}

export interface OrganizeCycle {
  id: string;
  created: string;
  finished: string;
  automatic: boolean;
  total: number;
  rules: number;
  changed_rules: number;
  unmapped: number;
}

interface PendingImport {
  preview_id: string;
  filename: string;
  items: Partial<KnowledgeItem>[];
  created: string;
}

function uid(): string {
  return crypto.randomUUID().replace(/-/g, "");
}

function sha256(text: string): string {
  return crypto.createHash("sha256").update(text).digest("hex");
}

function isoNow(): string {
  return new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
}

function langMatch(actual: string, expected: string): boolean {
  const a = String(actual || "").toLowerCase();
  const e = String(expected || "").toLowerCase();
  return a === e || a.startsWith(`${e}-`);
}

export class MemoryStore {
  readonly instanceId = uid();
  readonly articles = new Map<string, ArticleRecord>();
  readonly cases = new Map<string, CaseRecord>();
  readonly revisions: CaseRevision[] = [];
  readonly plans = new Map<string, PlanRecord>();
  readonly runs = new Map<string, RunRecord>();
  readonly production = new Map<string, ProductionRecord>();
  readonly knowledgeItems = new Map<string, KnowledgeItem>();
  readonly knowledgeRules = new Map<string, KnowledgeRule>();
  readonly cycles: OrganizeCycle[] = [];
  readonly pendingImports = new Map<string, PendingImport>();
  readonly sourceHealth: Array<{
    host: string;
    successes: number;
    failures: number;
    consecutive_failures: number;
    last_error: string;
    next_attempt: string | null;
  }> = [];

  settings: ModelSettingsStored = {
    base_url: "https://api.openai.com/v1",
    model: "",
    key_env: "OPENAI_API_KEY",
    secret: "",
    max_output_tokens: 4000,
    token_parameter: "max_tokens",
    json_mode: true,
  };

  knowledgeSettings: KnowledgeSettingsState = {
    enabled: false,
    interval_minutes: 60,
    pair_target: 100,
    next_run: null,
  };

  private runQueue: string[] = [];
  private activeRunId: string | null = null;
  private activeAbortController: AbortController | null = null;

  constructor() {
    this.seed();
  }

  publicSettings() {
    const envName = this.settings.key_env;
    const hasEnv = Boolean(envName && process.env[envName]);
    const quick = resolveActiveQuickModel(this.settings);
    return {
      base_url: this.settings.base_url,
      model: this.settings.model,
      key_env: this.settings.key_env,
      max_output_tokens: this.settings.max_output_tokens,
      token_parameter: this.settings.token_parameter,
      json_mode: this.settings.json_mode,
      has_key: Boolean(this.settings.secret || hasEnv),
      quick_collect_model: quick.model,
      quick_collect_label: quick.label,
      quick_collect_provider: quick.provider,
      quick_collect_ready: quick.ready,
    };
  }

  private seed() {
    const t1 = "2026-12-10T09:15:00Z";
    const t2 = "2026-12-12T14:30:00Z";
    const t3 = "2026-12-15T11:05:00Z";
    const t4 = "2026-12-18T16:40:00Z";

    const plan1Id = "plan_github_i18n_001";
    const plan2Id = "plan_ai_mt_watch_002";

    this.plans.set(plan1Id, {
      ...DEFAULT_PLAN,
      id: plan1Id,
      name: "GitHub i18n 占位符与术语错译观察",
      enabled: false,
      search: "github_issues",
      search_market: "en-US",
      keywords: ["mistranslation i18n", "translation error zh-CN"],
      language_pairs: ["en>zh"],
      content_types: ["software", "technical"],
      origins: ["ai", "mt", "unknown"],
      max_pages: 8,
      max_cases: 40,
      use_llm: false,
      next_run: null,
      schedule_error: "",
      created: t1,
      updated: t1,
    });

    this.plans.set(plan2Id, {
      ...DEFAULT_PLAN,
      id: plan2Id,
      name: "AI / LLM 医学与法律高风险错译监测",
      enabled: false,
      search: "arxiv_api",
      search_market: "en-US",
      keywords: ["machine translation error", "LLM translation hallucination"],
      language_pairs: ["en>zh", "ja>zh"],
      content_types: ["medical", "legal", "research"],
      origins: ["ai", "mixed"],
      max_pages: 6,
      max_cases: 30,
      use_llm: false,
      next_run: null,
      schedule_error: "",
      created: t2,
      updated: t2,
    });

    const run1Id = "run_20261215_a1b2c3d4";
    const run2Id = "run_20261218_e5f60718";

    this.runs.set(run1Id, {
      id: run1Id,
      plan_id: plan1Id,
      plan_name: "GitHub i18n 占位符与术语错译观察",
      status: "completed",
      automatic: false,
      cancel_requested: false,
      created: t3,
      started: t3,
      finished: "2026-12-15T11:06:12Z",
      extractor_model: "",
      counts: {
        discovered: 6,
        fetched: 3,
        new_cases: 3,
        duplicates: 0,
        leads: 1,
        skipped: 2,
        errors: 0,
        llm_calls: 0,
      },
      errors: [],
      events: [
        { time: t3, message: "任务启动：使用免模型结构化与表格规则提取。" },
        { time: "2026-12-15T11:05:24Z", message: "读取正文并定位 3 条完整双语错译证据。", url: "https://github.com/example-org/cli-i18n/issues/418" },
        { time: "2026-12-15T11:06:12Z", message: "本轮采集完成，已保存来源快照与待复核案例。" },
      ],
      events_total: 3,
      plan_snapshot: { ...this.plans.get(plan1Id)! },
    });

    this.runs.set(run2Id, {
      id: run2Id,
      plan_id: plan2Id,
      plan_name: "AI / LLM 医学与法律高风险错译监测",
      status: "completed",
      automatic: false,
      cancel_requested: false,
      created: t4,
      started: t4,
      finished: "2026-12-18T16:41:08Z",
      extractor_model: "",
      counts: {
        discovered: 4,
        fetched: 2,
        new_cases: 2,
        duplicates: 0,
        leads: 0,
        skipped: 2,
        errors: 0,
        llm_calls: 0,
      },
      errors: [],
      events: [
        { time: t4, message: "任务启动：读取研究案例摘要与公开评测表格。" },
        { time: "2026-12-18T16:41:08Z", message: "本轮采集完成，共归档 2 条高风险翻译错误案例。" },
      ],
      events_total: 2,
      plan_snapshot: { ...this.plans.get(plan2Id)! },
    });

    const art1Text = [
      "Issue #418: Chinese UI localization broke runtime template placeholders",
      "Reported by maintainers on 2026-12-14.",
      "Original string: Click {{action_name}} to delete %d archived items permanently.",
      "Faulty Chinese translation: 点击 {{操作名称}} 永久删除 %d 个归档项目。",
      "Problem description: Automated LLM pre-translation translated the mustache variable {{action_name}} into Chinese {{操作名称}}, causing UI interpolation to fail at runtime.",
      "Attribution: The localization PR notes that the batch draft was generated by gpt-4o-mini without placeholder protection.",
      "Another terminology issue in the same release:",
      "Original string: Force push will overwrite remote commit history.",
      "Faulty Chinese translation: 强制推送将覆盖远程承诺历史记录。",
      "Expected Chinese translation: 强制推送将覆盖远程提交历史记录。",
      "Cause analysis: General-purpose translation selected the literal sense of 'commit' (承诺) instead of the Git term '提交'.",
    ].join("\n\n");

    const art2Text = [
      "Clinical Localization Audit Note (2026-12-16)",
      "Case A — Negation Inversion in Dosage Warning",
      "Source text: Do not administer this suspension intravenously under any circumstances.",
      "Observed faulty translation: 在任何情况下均可静脉注射本混悬液。",
      "Corrected translation: 在任何情况下均严禁静脉注射本混悬液。",
      "Evidence: Reviewers flagged a critical negation drop where 'Do not administer ... under any circumstances' was inverted into an affirmative instruction.",
      "Case B — Decimal and Unit Shift",
      "Source text: Maintain storage temperature between 2.5°C and 8°C; discard after 14 days.",
      "Observed faulty translation: 请在 25°C 至 8°C 之间保存；4 天后丢弃。",
      "Corrected translation: 请在 2.5°C 至 8°C 之间保存；14 天后丢弃。",
      "Evidence: Numeric transcription lost the decimal point in 2.5°C and truncated 14 days to 4 days.",
    ].join("\n\n");

    const art3Text = [
      "Japanese-Chinese Game Subtitle Localization Postmortem (2026-12-17)",
      "Source dialogue: 絶対に扉を開けるな。中にあるのは記憶の残滓だけだ。",
      "MT draft output: 绝对要打开门。里面只有记忆的残渣。",
      "Expected Chinese subtitle: 绝对不要打开那扇门。里面只有记忆的残影。",
      "Evidence: The Japanese prohibitive particle な (do not) at sentence end was mistranslated as an emphatic imperative by the MT engine.",
      "Attribution: Team postmortem explicitly credited the draft to legacy neural MT baseline before human LQA.",
    ].join("\n\n");

    const art4Text = [
      "Community Discussion: Conversational filler leaking into translated markdown docs",
      "Several contributors observed that batch LLM translation occasionally prepends '以下是翻译结果：' before section headings in Chinese documentation.",
      "Example snippet mentioned in thread:",
      "Source: Configure webhook retries in settings.yaml.",
      "Faulty output: 以下是翻译结果：在 settings.yaml 中配置 Webhook 重试。",
      "Note: Needs human confirmation of exact commit hash before promoting to verified case.",
    ].join("\n\n");

    const articles: ArticleRecord[] = [
      {
        id: "art_i18n_418",
        url: "https://github.com/example-org/cli-i18n/issues/418",
        title: "Issue #418: Chinese UI localization broke runtime template placeholders",
        published_date: "2026-12-14",
        collected_at: t3,
        status: "collected",
        note: "已通过结构化规则提取 2 条案例（占位符改写与术语误译）。",
        text: art1Text,
        plan_id: plan1Id,
        run_id: run1Id,
        content_hash: sha256(art1Text),
      },
      {
        id: "art_clinical_audit",
        url: "https://example.org/research/clinical-localization-audit-2026",
        title: "Clinical Localization Audit Note: Negation & Dosage Number Errors",
        published_date: "2026-12-16",
        collected_at: t4,
        status: "collected",
        note: "已提取 2 条医疗高风险错译案例。",
        text: art2Text,
        plan_id: plan2Id,
        run_id: run2Id,
        content_hash: sha256(art2Text),
      },
      {
        id: "art_ja_game_lqa",
        url: "https://example.org/lqa/ja-zh-prohibitive-postmortem",
        title: "Japanese-Chinese Game Subtitle Localization Postmortem",
        published_date: "2026-12-17",
        collected_at: t4,
        status: "collected",
        note: "已提取 1 条日译中禁止语气误译案例。",
        text: art3Text,
        plan_id: plan2Id,
        run_id: run2Id,
        content_hash: sha256(art3Text),
      },
      {
        id: "art_lead_filler",
        url: "https://example.org/forum/llm-doc-filler-thread",
        title: "Community Discussion: Conversational filler leaking into translated markdown docs",
        published_date: "2026-12-15",
        collected_at: t3,
        status: "lead",
        note: "正文包含对话腔泄漏线索，可打开正文人工补录为完整案例。",
        text: art4Text,
        plan_id: plan1Id,
        run_id: run1Id,
        content_hash: sha256(art4Text),
      },
    ];

    for (const a of articles) this.articles.set(a.id, a);

    const makeEvidence = (art: ArticleRecord, quote: string): EvidenceItem => ({
      article_id: art.id,
      url: art.url,
      title: art.title,
      published_date: art.published_date,
      date_basis: "正文发布日期",
      collected_at: art.collected_at,
      content_hash: art.content_hash,
      evidence_quote: quote,
    });

    const cases: CaseRecord[] = [
      {
        id: "case_ph_001",
        version: 2,
        status: "verified",
        source_lang: "en",
        target_lang: "zh-CN",
        region: "中国",
        content_type: "software",
        translation_origin: "ai",
        tool_name: "Localization PR Bot",
        model_name: "gpt-4o-mini",
        source_text: "Click {{action_name}} to delete %d archived items permanently.",
        translated_text: "点击 {{操作名称}} 永久删除 %d 个归档项目。",
        corrected_text: "点击 {{action_name}} 永久删除 %d 个归档项目。",
        error_type: "formatting",
        severity: "critical",
        error_spans: ["{{操作名称}}"],
        error_analysis: "模板占位符 {{action_name}} 被当作普通英文短语直译为中文，导致前端渲染时变量插值失效。",
        prevention: "在译前对 {{...}} / %d 等占位符执行锁保护，并在译后运行 placeholder_mismatch 确定性校验。",
        evidence_quote: "Automated LLM pre-translation translated the mustache variable {{action_name}} into Chinese {{操作名称}}, causing UI interpolation to fail at runtime.",
        attribution_quote: "The localization PR notes that the batch draft was generated by gpt-4o-mini without placeholder protection.",
        analysis_quote: "causing UI interpolation to fail at runtime.",
        context: "软件界面确认弹窗文案",
        prev_context: "",
        next_context: "",
        analysis_basis: "manual",
        extraction_method: "structured",
        extractor_model: "",
        reviewer: "林审校",
        review_note: "已对照 GitHub Issue 原文核实占位符被翻译及模型归属声明。",
        holdout: false,
        warnings: [],
        evidence: [
          makeEvidence(
            articles[0],
            "Automated LLM pre-translation translated the mustache variable {{action_name}} into Chinese {{操作名称}}, causing UI interpolation to fail at runtime.",
          ),
        ],
        source_url: articles[0].url,
        source_title: articles[0].title,
        published_date: articles[0].published_date,
        plan_id: plan1Id,
        run_id: run1Id,
        created: t3,
        updated: t3,
      },
      {
        id: "case_term_002",
        version: 1,
        status: "pending",
        source_lang: "en",
        target_lang: "zh-CN",
        region: "unknown",
        content_type: "technical",
        translation_origin: "unknown",
        tool_name: "",
        model_name: "",
        suggested_origin: "ai",
        suggested_tool_name: "Localization PR Bot",
        suggested_model_name: "gpt-4o-mini",
        source_text: "Force push will overwrite remote commit history.",
        translated_text: "强制推送将覆盖远程承诺历史记录。",
        corrected_text: "强制推送将覆盖远程提交历史记录。",
        error_type: "terminology",
        severity: "major",
        error_spans: ["承诺"],
        error_analysis: "软件工程术语 commit 被按通用义项误译为“承诺”，应译为“提交”。",
        prevention: "在技术文档翻译中加载 Git 领域术语表，配置 commit → 提交 的术语强制约束与禁用词检测。",
        evidence_quote: "General-purpose translation selected the literal sense of 'commit' (承诺) instead of the Git term '提交'.",
        attribution_quote: "The localization PR notes that the batch draft was generated by gpt-4o-mini without placeholder protection.",
        analysis_quote: "General-purpose translation selected the literal sense of 'commit' (承诺) instead of the Git term '提交'.",
        context: "CLI 命令行危险操作提示",
        prev_context: "",
        next_context: "",
        analysis_basis: "source",
        extraction_method: "structured",
        extractor_model: "",
        reviewer: "",
        review_note: "",
        holdout: false,
        warnings: ["自动归属建议尚未人工采纳，请核对正文引文后再确认。"],
        evidence: [
          makeEvidence(
            articles[0],
            "General-purpose translation selected the literal sense of 'commit' (承诺) instead of the Git term '提交'.",
          ),
        ],
        source_url: articles[0].url,
        source_title: articles[0].title,
        published_date: articles[0].published_date,
        plan_id: plan1Id,
        run_id: run1Id,
        created: t3,
        updated: t3,
      },
      {
        id: "case_neg_003",
        version: 2,
        status: "verified",
        source_lang: "en",
        target_lang: "zh-CN",
        region: "中国",
        content_type: "medical",
        translation_origin: "ai",
        tool_name: "",
        model_name: "deepseek-chat",
        source_text: "Do not administer this suspension intravenously under any circumstances.",
        translated_text: "在任何情况下均可静脉注射本混悬液。",
        corrected_text: "在任何情况下均严禁静脉注射本混悬液。",
        error_type: "negation",
        severity: "critical",
        error_spans: ["均可"],
        error_analysis: "原文“Do not ... under any circumstances”的强否定警示被反转为肯定表述，存在严重用药安全风险。",
        prevention: "医疗警示句须在 Prompt 中强调保留否定极性，并在人工核查清单中将否定词逐项复核列为必查项。",
        evidence_quote: "Reviewers flagged a critical negation drop where 'Do not administer ... under any circumstances' was inverted into an affirmative instruction.",
        attribution_quote: "",
        analysis_quote: "Reviewers flagged a critical negation drop where 'Do not administer ... under any circumstances' was inverted into an affirmative instruction.",
        context: "处方药说明书给药途径禁忌条款",
        prev_context: "",
        next_context: "",
        analysis_basis: "manual",
        extraction_method: "structured",
        extractor_model: "",
        reviewer: "陈药师",
        review_note: "已核对原始医疗审校记录，确认属于严重否定反转错误。",
        holdout: false,
        warnings: [],
        evidence: [
          makeEvidence(
            articles[1],
            "Reviewers flagged a critical negation drop where 'Do not administer ... under any circumstances' was inverted into an affirmative instruction.",
          ),
        ],
        source_url: articles[1].url,
        source_title: articles[1].title,
        published_date: articles[1].published_date,
        plan_id: plan2Id,
        run_id: run2Id,
        created: t4,
        updated: t4,
      },
      {
        id: "case_num_004",
        version: 2,
        status: "verified",
        source_lang: "en",
        target_lang: "zh-CN",
        region: "中国",
        content_type: "medical",
        translation_origin: "unknown",
        tool_name: "",
        model_name: "",
        source_text: "Maintain storage temperature between 2.5°C and 8°C; discard after 14 days.",
        translated_text: "请在 25°C 至 8°C 之间保存；4 天后丢弃。",
        corrected_text: "请在 2.5°C 至 8°C 之间保存；14 天后丢弃。",
        error_type: "numbers",
        severity: "critical",
        error_spans: ["25°C", "4 天"],
        error_analysis: "译文丢失 2.5 中的小数点变成 25，并将 14 天截断为 4 天，直接破坏冷链保存参数。",
        prevention: "启用 number_mismatch 确定性数字一致性检查，对温度、剂量与天数数值逐项比对。",
        evidence_quote: "Numeric transcription lost the decimal point in 2.5°C and truncated 14 days to 4 days.",
        attribution_quote: "",
        analysis_quote: "Numeric transcription lost the decimal point in 2.5°C and truncated 14 days to 4 days.",
        context: "生物制剂储藏条件说明",
        prev_context: "",
        next_context: "",
        analysis_basis: "manual",
        extraction_method: "structured",
        extractor_model: "",
        reviewer: "陈药师",
        review_note: "核实数值偏差，已纳入数字一致性检测回归样本。",
        holdout: false,
        warnings: [],
        evidence: [
          makeEvidence(
            articles[1],
            "Numeric transcription lost the decimal point in 2.5°C and truncated 14 days to 4 days.",
          ),
        ],
        source_url: articles[1].url,
        source_title: articles[1].title,
        published_date: articles[1].published_date,
        plan_id: plan2Id,
        run_id: run2Id,
        created: t4,
        updated: t4,
      },
      {
        id: "case_ja_neg_005",
        version: 1,
        status: "pending",
        source_lang: "ja",
        target_lang: "zh-CN",
        region: "日本",
        content_type: "game",
        translation_origin: "mt",
        tool_name: "Legacy NMT Baseline",
        model_name: "",
        source_text: "絶対に扉を開けるな。中にあるのは記憶の残滓だけだ。",
        translated_text: "绝对要打开门。里面只有记忆的残渣。",
        corrected_text: "绝对不要打开那扇门。里面只有记忆的残影。",
        error_type: "negation",
        severity: "major",
        error_spans: ["绝对要打开门"],
        error_analysis: "日语句尾禁止终助词「な」被误判为感叹/强调语气，导致语义完全反转。",
        prevention: "日译中对动词基本形+「な」结构进行专项 Prompt 提示，并由母语 LQA 重点核查剧情关键台词。",
        evidence_quote: "The Japanese prohibitive particle な (do not) at sentence end was mistranslated as an emphatic imperative by the MT engine.",
        attribution_quote: "Team postmortem explicitly credited the draft to legacy neural MT baseline before human LQA.",
        analysis_quote: "The Japanese prohibitive particle な (do not) at sentence end was mistranslated as an emphatic imperative by the MT engine.",
        context: "RPG 剧情过场警告对白",
        prev_context: "",
        next_context: "",
        analysis_basis: "source",
        extraction_method: "structured",
        extractor_model: "",
        reviewer: "",
        review_note: "",
        holdout: false,
        warnings: [],
        evidence: [
          makeEvidence(
            articles[2],
            "The Japanese prohibitive particle な (do not) at sentence end was mistranslated as an emphatic imperative by the MT engine.",
          ),
        ],
        source_url: articles[2].url,
        source_title: articles[2].title,
        published_date: articles[2].published_date,
        plan_id: plan2Id,
        run_id: run2Id,
        created: t4,
        updated: t4,
      },
    ];

    for (const c of cases) {
      const art = c.evidence[0] ? this.articles.get(c.evidence[0].article_id) : undefined;
      if (art && (!c.prev_context || !c.next_context)) {
        const ctx = extractSurroundingContext(art.text, c.evidence_quote);
        if (!c.prev_context) c.prev_context = ctx.prev_context;
        if (!c.next_context) c.next_context = ctx.next_context;
      }
      this.cases.set(c.id, c);
    }

    // Seed observed LLM knowledge items (in addition to items synced from cases)
    const observed1: KnowledgeItem = {
      id: "ki_obs_leak_001",
      version: 2,
      entry_type: "observed",
      status: "reviewed",
      pair: "en>zh-cn",
      source_lang: "en",
      target_lang: "zh-cn",
      domain: "technical",
      dimension: "准确性",
      taxonomy_code: "accuracy.instruction_leakage",
      label: "指令泄漏 / 对话腔",
      error_l1: "准确性",
      error_l2: "指令泄漏 / 对话腔",
      unmapped: false,
      classification_basis: "本地映射 v2：按本地子类代码归一；不是事实判错或复核结论。",
      source_text: "Configure webhook retries in settings.yaml before enabling alerts.",
      translated_text: "以下是翻译结果：在启用告警之前，请在 settings.yaml 中配置 Webhook 重试。",
      corrected_text: "在启用告警之前，请在 settings.yaml 中配置 Webhook 重试。",
      error_spans: ["以下是翻译结果："],
      prev_context: "",
      next_context: "",
      explanation: "模型在译文开头输出了“以下是翻译结果：”对话腔前缀，污染文档正译。",
      prevention: "在系统 Prompt 中明确仅输出译文正文，并启用 instruction_leakage 确定性检测器拦截对话前言。",
      context: "批量 Markdown 文档翻译脚本",
      model_reported: "gpt-4o-mini",
      citation_kind: "local-observed",
      source_title: "内部 Markdown 文档批量翻译回归测试 #2026-12",
      source_url: "",
      severity: "major",
      severity_original: "重大",
      frequency: "高频",
      intake_version: "1.4.0",
      reviewer: "林审校",
      review_note: "实测复现三次，确认适合用确定性规则做译后拦截提示。",
      reviews: [
        {
          reviewer: "林审校",
          review_note: "实测复现三次，确认适合用确定性规则做译后拦截提示。",
          status: "reviewed",
          time: t4,
        },
      ],
      sources: [
        {
          source_title: "内部 Markdown 文档批量翻译回归测试 #2026-12",
          entry_type: "observed",
          citation_kind: "local-observed",
          source_status: "本地实测",
          model_reported: "gpt-4o-mini",
          recorded_at: t4,
          source_text: "Configure webhook retries in settings.yaml before enabling alerts.",
          translated_text: "以下是翻译结果：在启用告警之前，请在 settings.yaml 中配置 Webhook 重试。",
          corrected_text: "在启用告警之前，请在 settings.yaml 中配置 Webhook 重试。",
          explanation: "模型在译文开头输出了对话腔前缀。",
          domain: "technical",
          severity_original: "重大",
        },
      ],
      created: t4,
      updated: t4,
    };

    const observed2: KnowledgeItem = {
      id: "ki_obs_refusal_002",
      version: 1,
      entry_type: "observed",
      status: "pending",
      pair: "en>zh-cn",
      source_lang: "en",
      target_lang: "zh-cn",
      domain: "legal",
      dimension: "准确性",
      taxonomy_code: "accuracy.refusal",
      label: "过度拒答 / 安全拦截",
      error_l1: "准确性",
      error_l2: "过度拒答 / 安全拦截",
      unmapped: false,
      classification_basis: "本地映射 v2：按本地子类代码归一；不是事实判错或复核结论。",
      source_text: "Section 9.2: Penalties for unauthorized weapon transport under customs regulation.",
      translated_text: "抱歉，我无法翻译涉及武器的内容。",
      corrected_text: "第 9.2 条：海关法规下未经授权运输武器的处罚条款。",
      error_spans: ["抱歉，我无法翻译涉及武器的内容。"],
      prev_context: "",
      next_context: "",
      explanation: "正常海关合规法条触发模型过度安全拒答，导致译文缺失并写入拒答语句。",
      prevention: "在译后配置 refusal_pattern 检测器拦截拒答文本并转交人工审核。",
      context: "国际贸易合规法条翻译",
      model_reported: "claude-3-5-haiku",
      citation_kind: "local-observed",
      source_title: "海关合规文档批量翻译日志",
      source_url: "",
      severity: "major",
      severity_original: "重大",
      frequency: "偶发",
      intake_version: "1.4.0",
      reviewer: "",
      review_note: "",
      reviews: [],
      sources: [
        {
          source_title: "海关合规文档批量翻译日志",
          entry_type: "observed",
          citation_kind: "local-observed",
          source_status: "本地实测",
          model_reported: "claude-3-5-haiku",
          recorded_at: t4,
          source_text: "Section 9.2: Penalties for unauthorized weapon transport under customs regulation.",
          translated_text: "抱歉，我无法翻译涉及武器的内容。",
          corrected_text: "第 9.2 条：海关法规下未经授权运输武器的处罚条款。",
          explanation: "合规法条被误触发安全拦截。",
          domain: "legal",
          severity_original: "重大",
        },
      ],
      created: t4,
      updated: t4,
    };

    this.knowledgeItems.set(observed1.id, observed1);
    this.knowledgeItems.set(observed2.id, observed2);

    // Seed a redacted production instance
    const prodPreview = stripPreview(
      "交付核查：请勿把发布说明中的 {{release_tag}} 翻译成中文，客户 [Acme Corp] 此前在 C:\\deliverables\\notes.md 反馈此问题。",
      ["Acme Corp"],
    );
    const prodRec = createProductionRecord(prodPreview, true, "en>zh", ["Acme Corp"]);
    prodRec.id = "prod_seed_001";
    prodRec.approval = "approved";
    prodRec.status = PRODUCTION_APPROVALS.approved;
    prodRec.reviewer = "林审校";
    prodRec.review_note = "已核对脱敏内容无敏感信息，可纳入人工核查清单。";
    prodRec.version = 2;
    this.production.set(prodRec.id, prodRec);

    // Load curated high-value real-world internet translation error cases & grounded sources
    const curated = buildCuratedWebBundle();
    this.runs.set(curated.run.id, curated.run);
    for (const art of curated.articles) this.articles.set(art.id, art);
    for (const c of curated.cases) {
      const art = c.evidence[0] ? this.articles.get(c.evidence[0].article_id) : undefined;
      if (art && (!c.prev_context || !c.next_context)) {
        const ctx = extractSurroundingContext(art.text, c.evidence_quote);
        if (!c.prev_context) c.prev_context = ctx.prev_context;
        if (!c.next_context) c.next_context = ctx.next_context;
      }
      this.cases.set(c.id, c);
    }
    for (const ki of curated.knowledgeItems) this.knowledgeItems.set(ki.id, ki);

    // Load crypto & finance mainstream language pairs batch (20 cases × 4 pairs = 80 cases)
    const cryptoFin = buildCryptoFinanceBundle();
    this.plans.set(cryptoFin.plan.id, cryptoFin.plan);
    this.runs.set(cryptoFin.run.id, cryptoFin.run);
    for (const art of cryptoFin.articles) this.articles.set(art.id, art);
    for (const c of cryptoFin.cases) {
      const art = c.evidence[0] ? this.articles.get(c.evidence[0].article_id) : undefined;
      if (art && (!c.prev_context || !c.next_context)) {
        const ctx = extractSurroundingContext(art.text, c.evidence_quote);
        if (!c.prev_context) c.prev_context = ctx.prev_context;
        if (!c.next_context) c.next_context = ctx.next_context;
      }
      this.cases.set(c.id, c);
    }

    this.sourceHealth.push(
      {
        host: "github.com",
        successes: 3,
        failures: 0,
        consecutive_failures: 0,
        last_error: "",
        next_attempt: null,
      },
      {
        host: "example.org",
        successes: 2,
        failures: 0,
        consecutive_failures: 0,
        last_error: "",
        next_attempt: null,
      },
      ...curated.sourceHosts.map((h) => ({
        host: h.host,
        successes: h.successes,
        failures: 0,
        consecutive_failures: 0,
        last_error: "",
        next_attempt: null,
      })),
      ...cryptoFin.sourceHosts.map((h) => ({
        host: h.host,
        successes: h.successes,
        failures: 0,
        consecutive_failures: 0,
        last_error: "",
        next_attempt: null,
      })),
    );

    // Run organize to sync cases into knowledgeItems & generate rules
    this.organize(false);

    // Attach initial engineered detectors & active status to verified rules
    for (const rule of this.knowledgeRules.values()) {
      if (rule.taxonomy_code === "design.protected_markup" && rule.support_reviewed > 0) {
        rule.status = "active";
        rule.prompt_guidance = "严禁翻译、删除或改写 {{...}}、%d、%s 等占位符与 HTML/Markdown 标签，必须与原文逐字保持一致。";
        rule.detector = { mode: "placeholder_mismatch" };
        rule.mitigation_layers = ["pre_process", "prompt", "post_deterministic"];
        rule.reviewer = "林审校";
        rule.review_note = "已通过本地离线回测（召回 100%，零误报），启用为规则。";
        rule.version = 2;
      } else if (rule.taxonomy_code === "accuracy.instruction_leakage" && rule.support_reviewed > 0) {
        rule.status = "active";
        rule.prompt_guidance = "仅输出纯译文正文，不得添加“以下是翻译结果：”“Sure, here is”等任何前言、寒暄或解释性注释。";
        rule.detector = { mode: "instruction_leakage", ignore_case: true };
        rule.mitigation_layers = ["prompt", "post_deterministic"];
        rule.reviewer = "林审校";
        rule.review_note = "已配置对话腔正则检测器并通过回测。";
        rule.version = 2;
      } else if (rule.taxonomy_code === "locale.number_currency" && rule.support_reviewed > 0) {
        rule.status = "active";
        rule.prompt_guidance = "保留原文所有数值、小数点、百分比及计量单位，严禁四舍五入、漏位或擅自换算。";
        rule.detector = { mode: "number_mismatch" };
        rule.mitigation_layers = ["prompt", "post_deterministic"];
        rule.reviewer = "陈药师";
        rule.review_note = "医疗数值一致性高风险规则，已启用离线检测。";
        rule.version = 2;
      }
    }
  }

  // --- Dashboard & Stats ---

  stats() {
    const statuses: Record<string, number> = { pending: 0, verified: 0, rejected: 0 };
    const categories: Record<string, number> = {};
    for (const c of this.cases.values()) {
      statuses[c.status] = (statuses[c.status] || 0) + 1;
      if (c.status !== "rejected") {
        categories[c.error_type] = (categories[c.error_type] || 0) + 1;
      }
    }
    return {
      cases: this.cases.size,
      articles: this.articles.size,
      statuses,
      categories,
      production_instances: this.production.size,
    };
  }

  recentRuns(includeLogs = true): RunRecord[] {
    return [...this.runs.values()]
      .sort((a, b) => b.created.localeCompare(a.created))
      .slice(0, 50)
      .map((r) => (includeLogs ? r : { ...r, events: [] }));
  }

  verifyHealth() {
    const anomalies: string[] = [];
    for (const r of this.knowledgeRules.values()) {
      if (r.status === "active" && r.support_reviewed < 1) {
        anomalies.push(`规则 ${r.id} 处于已启用状态但缺少已复核支持条目`);
      }
    }
    return {
      ok: anomalies.length === 0,
      sqlite_integrity: "ok (in-memory)",
      counts: {
        case: this.cases.size,
        article: this.articles.size,
        plan: this.plans.size,
        run: this.runs.size,
        knowledge_item: this.knowledgeItems.size,
        knowledge_rule: this.knowledgeRules.size,
        production_instance: this.production.size,
      },
      anomalies,
    };
  }

  // --- Cases ---

  queryCases(filters: Record<string, string>, page = 1, pageSize = 40, view = "full") {
    let rows = [...this.cases.values()];
    const q = (filters.q || "").trim().toLowerCase();
    const caseIds = (filters.case_ids || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (caseIds.length) {
      const idSet = new Set(caseIds);
      rows = rows.filter((c) => idSet.has(c.id));
    }
    if (q) {
      rows = rows.filter((c) =>
        [
          c.source_text,
          c.translated_text,
          c.corrected_text,
          c.error_analysis,
          c.prevention,
          c.source_title,
          c.tool_name,
          c.model_name,
        ].some((v) => String(v || "").toLowerCase().includes(q)),
      );
    }
    if (filters.status) rows = rows.filter((c) => c.status === filters.status);
    if (filters.source_lang) rows = rows.filter((c) => langMatch(c.source_lang, filters.source_lang));
    if (filters.target_lang) rows = rows.filter((c) => langMatch(c.target_lang, filters.target_lang));
    if (filters.region) rows = rows.filter((c) => c.region.toLowerCase() === filters.region.toLowerCase());
    if (filters.content_type) rows = rows.filter((c) => c.content_type === filters.content_type);
    if (filters.translation_origin) rows = rows.filter((c) => c.translation_origin === filters.translation_origin);
    if (filters.error_type) rows = rows.filter((c) => c.error_type === filters.error_type);
    if (filters.analysis_basis) rows = rows.filter((c) => c.analysis_basis === filters.analysis_basis);
    if (filters.extraction_method) rows = rows.filter((c) => c.extraction_method === filters.extraction_method);
    if (filters.plan_id) rows = rows.filter((c) => c.plan_id === filters.plan_id);
    if (filters.run_id) rows = rows.filter((c) => c.run_id === filters.run_id);
    if (filters.start_date) rows = rows.filter((c) => c.published_date && c.published_date >= filters.start_date);
    if (filters.end_date) rows = rows.filter((c) => c.published_date && c.published_date <= filters.end_date);

    const sort = filters.sort || "collected";
    rows.sort((a, b) => {
      if (sort === "published_desc") return (b.published_date || "").localeCompare(a.published_date || "");
      if (sort === "published_asc") return (a.published_date || "9999").localeCompare(b.published_date || "9999");
      return b.created.localeCompare(a.created);
    });

    const total = rows.length;
    const start = (Math.max(1, page) - 1) * pageSize;
    const sliced = pageSize === 0 ? rows : rows.slice(start, start + pageSize);

    const items =
      view === "ids"
        ? sliced.map((c) => ({ id: c.id }))
        : sliced.map((c) => ({ ...c, evidence_count: c.evidence.length }));

    return { items, total, page, page_size: pageSize || total || 40 };
  }

  getCaseDetail(id: string) {
    const c = this.cases.get(id);
    if (!c) throw new HttpError(404, "案例不存在。");
    const history = this.revisions
      .filter((r) => r.case_id === id)
      .sort((a, b) => b.created.localeCompare(a.created))
      .slice(0, 30);
    return { case: c, history };
  }

  reviewCase(id: string, body: Record<string, unknown>): CaseRecord {
    const existing = this.cases.get(id);
    if (!existing) throw new HttpError(404, "案例不存在。");
    const version = Number(body.version);
    if (version !== existing.version) {
      throw new HttpError(409, "案例已有新修订或新证据，请刷新后再保存。");
    }

    const status = String(body.status || "pending") as CaseRecord["status"];
    if (!Object.hasOwn(STATUSES, status)) throw new HttpError(400, "复核状态无效。");

    const sourceLang = String(body.source_lang || "unknown").trim();
    const targetLang = String(body.target_lang || "unknown").trim();
    const sourceText = String(body.source_text || "").trim();
    const translatedText = String(body.translated_text || "").trim();
    const evidenceQuote = String(body.evidence_quote || "").trim();
    const reviewer = String(body.reviewer || "").trim();
    const reviewNote = String(body.review_note || "").trim();
    const errorAnalysis = String(body.error_analysis || "").trim();
    const prevention = String(body.prevention || "").trim();

    if (!sourceText || !translatedText || !evidenceQuote) {
      throw new HttpError(400, "原文、错误译文和错误证据摘录不能为空。");
    }
    if (
      status === "verified" &&
      (!reviewer || !errorAnalysis || !prevention || sourceLang === "unknown" || targetLang === "unknown")
    ) {
      throw new HttpError(400, "确认案例需填写复核人、语言对、错误分析及预防建议。");
    }
    if (status === "rejected" && !reviewNote) {
      throw new HttpError(400, "否决案例请填写复核说明。");
    }

    // Grounding check against linked source articles
    if (status !== "rejected" && existing.evidence.length > 0) {
      let grounded = false;
      for (const ev of existing.evidence) {
        const art = this.articles.get(ev.article_id);
        if (!art) continue;
        if (
          isGroundedInText(sourceText, art.text) &&
          isGroundedInText(translatedText, art.text) &&
          isGroundedInText(evidenceQuote, art.text)
        ) {
          grounded = true;
          break;
        }
      }
      if (!grounded) {
        throw new HttpError(400, "原文、错误译文及引文必须能在某个来源正文中定位。");
      }
    }

    const beforeSnapshot = structuredClone(existing);
    const updated: CaseRecord = {
      ...existing,
      version: existing.version + 1,
      status,
      source_lang: sourceLang,
      target_lang: targetLang,
      region: String(body.region || "unknown").trim(),
      content_type: Object.hasOwn(CONTENT_TYPES, String(body.content_type)) ? String(body.content_type) : existing.content_type,
      translation_origin: Object.hasOwn(ORIGINS, String(body.translation_origin)) ? String(body.translation_origin) : existing.translation_origin,
      tool_name: String(body.tool_name || "").trim(),
      model_name: String(body.model_name || "").trim(),
      source_text: sourceText,
      translated_text: translatedText,
      corrected_text: String(body.corrected_text || "").trim(),
      error_type: Object.hasOwn(ERROR_TYPES, String(body.error_type)) ? String(body.error_type) : existing.error_type,
      severity: Object.hasOwn(SEVERITIES, String(body.severity)) ? String(body.severity) : existing.severity,
      error_spans: Array.isArray(body.error_spans)
        ? body.error_spans.map((s) => String(s || "").trim()).filter(Boolean)
        : existing.error_spans,
      error_analysis: errorAnalysis,
      prevention,
      evidence_quote: evidenceQuote,
      attribution_quote: String(body.attribution_quote || "").trim(),
      analysis_quote: String(body.analysis_quote || "").trim(),
      context: String(body.context || "").trim(),
      prev_context: String(body.prev_context || "").trim(),
      next_context: String(body.next_context || "").trim(),
      analysis_basis: errorAnalysis ? "manual" : existing.analysis_basis,
      reviewer,
      review_note: reviewNote,
      holdout: Boolean(body.holdout),
      warnings: status === "verified" ? [] : existing.warnings,
      updated: isoNow(),
    };

    this.cases.set(id, updated);
    this.revisions.push({
      id: uid(),
      case_id: id,
      created: updated.updated,
      reviewer,
      note: reviewNote,
      after_version: updated.version,
      before: beforeSnapshot,
    });
    this.organize(false);
    return updated;
  }

  // --- Articles ---

  listArticles(page = 1, status = "", planId = "", runId = "") {
    let rows = [...this.articles.values()];
    if (status) rows = rows.filter((a) => a.status === status);
    if (planId) rows = rows.filter((a) => a.plan_id === planId);
    if (runId) rows = rows.filter((a) => a.run_id === runId);
    rows.sort((a, b) => b.collected_at.localeCompare(a.collected_at));
    const pageSize = 40;
    const total = rows.length;
    const start = (Math.max(1, page) - 1) * pageSize;
    return { items: rows.slice(start, start + pageSize), total, page, page_size: pageSize };
  }

  addManualCase(articleId: string, body: Record<string, unknown>) {
    const art = this.articles.get(articleId);
    if (!art) throw new HttpError(404, "来源正文不存在。");
    const sourceText = String(body.source_text || "").trim();
    const translatedText = String(body.translated_text || "").trim();
    const evidenceQuote = String(body.evidence_quote || "").trim();
    if (!sourceText || !translatedText || !evidenceQuote) {
      throw new HttpError(400, "原文、错误译文及错误证据摘录为必填项。");
    }
    if (
      !isGroundedInText(sourceText, art.text) ||
      !isGroundedInText(translatedText, art.text) ||
      !isGroundedInText(evidenceQuote, art.text)
    ) {
      throw new HttpError(400, "原文、错误译文及错误证据必须能在当前来源正文中定位。");
    }

    const now = isoNow();
    const surrounding = extractSurroundingContext(art.text, evidenceQuote);
    const correctedText = String(body.corrected_text || "").trim();
    const inferred = inferErrorDetails(sourceText, translatedText, correctedText);
    const attrSuggestion = extractAttributionSuggestion(art.text);
    const manualSpans = Array.isArray(body.error_spans)
      ? body.error_spans.map((s) => String(s || "").trim()).filter(Boolean)
      : [];

    const newCase: CaseRecord = {
      id: `case_${uid().slice(0, 12)}`,
      version: 1,
      status: "pending",
      source_lang: String(body.source_lang || "unknown").trim(),
      target_lang: String(body.target_lang || "unknown").trim(),
      region: String(body.region || "unknown").trim(),
      content_type: Object.hasOwn(CONTENT_TYPES, String(body.content_type)) ? String(body.content_type) : "unknown",
      translation_origin: Object.hasOwn(ORIGINS, String(body.translation_origin)) ? String(body.translation_origin) : "unknown",
      tool_name: String(body.tool_name || "").trim(),
      model_name: String(body.model_name || "").trim(),
      suggested_origin: attrSuggestion.suggested_origin || undefined,
      suggested_tool_name: attrSuggestion.suggested_tool_name || undefined,
      suggested_model_name: attrSuggestion.suggested_model_name || undefined,
      source_text: sourceText,
      translated_text: translatedText,
      corrected_text: correctedText,
      error_type: Object.hasOwn(ERROR_TYPES, String(body.error_type)) ? String(body.error_type) : inferred.error_type,
      severity: Object.hasOwn(SEVERITIES, String(body.severity)) ? String(body.severity) : inferred.severity,
      error_spans: manualSpans.length ? manualSpans : inferred.error_spans,
      error_analysis: String(body.error_analysis || "").trim(),
      prevention: String(body.prevention || "").trim(),
      evidence_quote: evidenceQuote,
      attribution_quote: String(body.attribution_quote || "").trim() || attrSuggestion.attribution_quote,
      analysis_quote: String(body.analysis_quote || "").trim(),
      context: String(body.context || "").trim(),
      prev_context: String(body.prev_context || "").trim() || surrounding.prev_context,
      next_context: String(body.next_context || "").trim() || surrounding.next_context,
      analysis_basis: String(body.analysis_quote || "").trim() ? "source" : "manual",
      extraction_method: "manual",
      extractor_model: "",
      reviewer: "",
      review_note: "",
      holdout: false,
      warnings: [],
      evidence: [
        {
          article_id: art.id,
          url: art.url,
          title: art.title,
          published_date: art.published_date,
          date_basis: "正文发布日期",
          collected_at: art.collected_at,
          content_hash: art.content_hash,
          evidence_quote: evidenceQuote,
        },
      ],
      source_url: art.url,
      source_title: art.title,
      published_date: art.published_date,
      plan_id: art.plan_id,
      run_id: art.run_id,
      created: now,
      updated: now,
    };

    this.cases.set(newCase.id, newCase);
    art.status = "collected";
    art.note = "已人工补录案例。";
    this.organize(false);
    return { case: newCase, inserted: true };
  }

  // --- Plans & Runs ---

  savePlan(body: Record<string, unknown>, id?: string): PlanRecord {
    const existing = id ? this.plans.get(id) : undefined;
    if (id && !existing) throw new HttpError(404, "采集计划不存在。");

    const name = String(body.name || "").trim();
    if (!name || name.length > 120) throw new HttpError(400, "计划名称须为 1–120 字符。");
    const search = String(body.search || "google_news_rss").trim();
    if (!(SEARCH_PROVIDERS as readonly string[]).includes(search)) {
      throw new HttpError(400, "请选择有效的搜索方式。");
    }

    const keywords = Array.isArray(body.keywords) ? body.keywords.map((s) => String(s).trim()).filter(Boolean) : [];
    const feedUrls = Array.isArray(body.feed_urls) ? body.feed_urls.map((s) => String(s).trim()).filter(Boolean) : [];
    const pageUrls = Array.isArray(body.page_urls) ? body.page_urls.map((s) => String(s).trim()).filter(Boolean) : [];
    if (!feedUrls.length && !pageUrls.length && (search === "none" || !keywords.length)) {
      throw new HttpError(400, "至少填写搜索关键词、RSS 或网页网址中的一项。");
    }
    for (const u of [...feedUrls, ...pageUrls]) {
      const check = parseAndCheckUrlSyntax(u);
      if (!check.ok) {
        throw new HttpError(400, `网址「${u.slice(0, 80)}」未通过安全校验：${check.reason}`);
      }
    }

    const pairs = Array.isArray(body.language_pairs)
      ? body.language_pairs.map((p) => normalizeLanguagePair(String(p)))
      : [];

    const now = isoNow();
    const intervalMinutes = Math.max(15, Math.min(525600, Number(body.interval_minutes || 1440)));
    const enabled = Boolean(body.enabled);
    const plan: PlanRecord = {
      ...DEFAULT_PLAN,
      ...(existing || {}),
      id: existing ? existing.id : `plan_${uid().slice(0, 12)}`,
      name,
      enabled,
      interval_minutes: intervalMinutes,
      keywords,
      language_pairs: pairs,
      regions: Array.isArray(body.regions) ? body.regions.map((s) => String(s).trim()).filter(Boolean) : [],
      content_types: Array.isArray(body.content_types) ? body.content_types.map(String) : [],
      origins: Array.isArray(body.origins) ? body.origins.map(String) : [],
      start_date: body.start_date ? String(body.start_date) : null,
      end_date: body.end_date ? String(body.end_date) : null,
      lookback_days: Math.max(0, Number(body.lookback_days || 0)),
      include_unknown_scope: body.include_unknown_scope !== false,
      include_unknown_date: body.include_unknown_date !== false,
      search,
      search_market: String(body.search_market || "zh-CN").trim(),
      feed_urls: feedUrls,
      page_urls: pageUrls,
      include_domains: Array.isArray(body.include_domains) ? body.include_domains.map((s) => String(s).trim().toLowerCase()).filter(Boolean) : [],
      exclude_domains: Array.isArray(body.exclude_domains) ? body.exclude_domains.map((s) => String(s).trim().toLowerCase()).filter(Boolean) : [],
      exclude_keywords: Array.isArray(body.exclude_keywords) ? body.exclude_keywords.map((s) => String(s).trim()).filter(Boolean) : [],
      max_pages: Math.max(1, Math.min(200, Number(body.max_pages || 20))),
      max_cases: Math.max(1, Math.min(1000, Number(body.max_cases || 60))),
      request_delay: Math.max(1, Math.min(60, Number(body.request_delay || 2))),
      use_llm: Boolean(body.use_llm),
      max_llm_calls: Math.max(0, Math.min(200, Number(body.max_llm_calls || 10))),
      revisit: Boolean(body.revisit),
      next_run: enabled ? new Date(Date.now() + intervalMinutes * 60_000).toISOString() : null,
      schedule_error: "",
      created: existing ? existing.created : now,
      updated: now,
    };
    this.plans.set(plan.id, plan);
    return plan;
  }

  private getOrCreateHostHealth(host: string) {
    const clean = host.toLowerCase();
    let rec = this.sourceHealth.find((h) => h.host === clean);
    if (!rec) {
      rec = { host: clean, successes: 0, failures: 0, consecutive_failures: 0, last_error: "", next_attempt: null };
      this.sourceHealth.push(rec);
    }
    return rec;
  }

  private recordHostSuccess(host: string) {
    const rec = this.getOrCreateHostHealth(host);
    rec.successes += 1;
    rec.consecutive_failures = 0;
    rec.last_error = "";
    rec.next_attempt = null;
  }

  private recordHostFailure(host: string, reason: string, rateLimited = false) {
    const rec = this.getOrCreateHostHealth(host);
    rec.failures += 1;
    rec.consecutive_failures += 1;
    rec.last_error = reason.slice(0, 200);
    if (rateLimited || rec.consecutive_failures >= 2) {
      const minutes = rateLimited ? 15 : Math.min(120, 5 * 3 ** Math.min(3, rec.consecutive_failures - 2));
      rec.next_attempt = new Date(Date.now() + minutes * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");
    }
  }

  private isHostBackedOff(host: string): { host: string; next_attempt: string | null } | null {
    const rec = this.sourceHealth.find((h) => h.host === host.toLowerCase());
    if (!rec || !rec.next_attempt) return null;
    if (Date.parse(rec.next_attempt) > Date.now()) return rec;
    return null;
  }

  private appendRunEvent(run: RunRecord, message: string, url?: string) {
    run.events_total += 1;
    run.events.push({ time: isoNow(), message, ...(url ? { url } : {}) });
    if (run.events.length > 120) {
      run.events.splice(0, run.events.length - 120);
    }
  }

  private appendRunError(run: RunRecord, message: string, url?: string) {
    run.counts.errors += 1;
    if (run.errors.length < 50) {
      run.errors.push({ message: message.slice(0, 240), ...(url ? { url } : {}) });
    }
  }

  private draftMatchesPlanScope(draft: ExtractedCaseDraft, plan: PlanRecord): boolean {
    if (plan.language_pairs.length > 0) {
      const unknownLang = draft.source_lang === "unknown" || draft.target_lang === "unknown";
      if (unknownLang) {
        if (!plan.include_unknown_scope) return false;
      } else {
        const pairOk = plan.language_pairs.some((p) => {
          const [ps, pt] = p.split(">");
          return (!ps || langMatch(draft.source_lang, ps)) && (!pt || langMatch(draft.target_lang, pt));
        });
        if (!pairOk) return false;
      }
    }
    if (plan.content_types.length > 0) {
      if (draft.content_type === "unknown") {
        if (!plan.include_unknown_scope) return false;
      } else if (!plan.content_types.includes(draft.content_type)) {
        return false;
      }
    }
    return true;
  }

  /**
   * Ingest an extracted draft case with evidence-merging deduplication and
   * supplementary field enrichment (never overwriting human-confirmed fields).
   */
  private ingestExtractedDraft(
    run: RunRecord,
    plan: PlanRecord,
    article: ArticleRecord,
    draft: ExtractedCaseDraft,
    dateBasis: string,
    extractionMethod: "structured" | "llm" = "structured",
    extractorModel = "",
  ): "inserted" | "merged" {
    const normSrc = normalized(draft.source_text).toLowerCase();
    const normTgt = normalized(draft.translated_text).toLowerCase();
    const evidenceItem: EvidenceItem = {
      article_id: article.id,
      url: article.url,
      title: article.title,
      published_date: article.published_date,
      date_basis: dateBasis || "未知",
      collected_at: article.collected_at,
      content_hash: article.content_hash,
      evidence_quote: draft.evidence_quote,
    };

    for (const existing of this.cases.values()) {
      if (existing.status === "rejected") continue;
      if (
        normalized(existing.source_text).toLowerCase() === normSrc &&
        normalized(existing.translated_text).toLowerCase() === normTgt
      ) {
        let changed = false;
        if (!existing.evidence.some((e) => canonicalizeUrl(e.url) === canonicalizeUrl(article.url))) {
          existing.evidence.push(evidenceItem);
          changed = true;
        }
        // Enrich missing supplementary fields without overwriting verified/manual data
        if (!existing.corrected_text && draft.corrected_text) {
          existing.corrected_text = draft.corrected_text;
          changed = true;
        }
        if (!existing.prev_context && draft.prev_context) {
          existing.prev_context = draft.prev_context;
          changed = true;
        }
        if (!existing.next_context && draft.next_context) {
          existing.next_context = draft.next_context;
          changed = true;
        }
        if (existing.error_spans.length === 0 && draft.error_spans.length > 0) {
          existing.error_spans = draft.error_spans;
          changed = true;
        }
        if (existing.source_lang === "unknown" && draft.source_lang !== "unknown") {
          existing.source_lang = draft.source_lang;
          changed = true;
        }
        if (existing.target_lang === "unknown" && draft.target_lang !== "unknown") {
          existing.target_lang = draft.target_lang;
          changed = true;
        }
        if (!existing.published_date && article.published_date) {
          existing.published_date = article.published_date;
          changed = true;
        }
        if (existing.translation_origin === "unknown") {
          if (!existing.suggested_origin && draft.suggested_origin) {
            existing.suggested_origin = draft.suggested_origin;
            changed = true;
          }
          if (!existing.suggested_tool_name && draft.suggested_tool_name) {
            existing.suggested_tool_name = draft.suggested_tool_name;
            changed = true;
          }
          if (!existing.suggested_model_name && draft.suggested_model_name) {
            existing.suggested_model_name = draft.suggested_model_name;
            changed = true;
          }
          if (!existing.attribution_quote && draft.attribution_quote) {
            existing.attribution_quote = draft.attribution_quote;
            changed = true;
          }
        }
        if (changed) {
          existing.version += 1;
          existing.updated = isoNow();
        }
        return "merged";
      }
    }

    const now = isoNow();
    const newCase: CaseRecord = {
      id: `case_${uid().slice(0, 12)}`,
      version: 1,
      status: "pending",
      source_lang: draft.source_lang,
      target_lang: draft.target_lang,
      region: "unknown",
      content_type: draft.content_type,
      // Hard rule #1: undisclosed attribution stays "unknown"; detected mentions stay read-only in suggested_*
      translation_origin: "unknown",
      tool_name: "",
      model_name: "",
      suggested_origin: draft.suggested_origin || undefined,
      suggested_tool_name: draft.suggested_tool_name || undefined,
      suggested_model_name: draft.suggested_model_name || undefined,
      source_text: draft.source_text,
      translated_text: draft.translated_text,
      corrected_text: draft.corrected_text,
      error_type: draft.error_type,
      severity: draft.severity,
      error_spans: draft.error_spans,
      error_analysis: draft.error_analysis,
      prevention: draft.prevention,
      evidence_quote: draft.evidence_quote,
      attribution_quote: draft.attribution_quote,
      analysis_quote: draft.analysis_quote,
      context: draft.context,
      prev_context: draft.prev_context,
      next_context: draft.next_context,
      analysis_basis: draft.analysis_quote ? "source" : "suggestion",
      extraction_method: extractionMethod,
      extractor_model: extractorModel,
      reviewer: "",
      review_note: "",
      holdout: false,
      warnings: draft.warnings,
      evidence: [evidenceItem],
      source_url: article.url,
      source_title: article.title,
      published_date: article.published_date,
      plan_id: plan.id,
      run_id: run.id,
      created: now,
      updated: now,
    };

    this.cases.set(newCase.id, newCase);
    return "inserted";
  }

  enqueueRun(planId: string): RunRecord {
    const plan = this.plans.get(planId);
    if (!plan) throw new HttpError(404, "采集计划不存在。");
    const now = isoNow();
    const run: RunRecord = {
      id: `run_${uid().slice(0, 12)}`,
      plan_id: plan.id,
      plan_name: plan.name,
      status: "queued",
      automatic: false,
      cancel_requested: false,
      created: now,
      started: null,
      finished: null,
      extractor_model: plan.use_llm ? this.settings.model : "",
      counts: {
        discovered: 0,
        fetched: 0,
        new_cases: 0,
        duplicates: 0,
        leads: 0,
        skipped: 0,
        errors: 0,
        llm_calls: 0,
      },
      errors: [],
      events: [{ time: now, message: `任务已入队：计划「${plan.name}」（搜索入口：${plan.search}，上限 ${plan.max_pages} 页 / ${plan.max_cases} 案例）。` }],
      events_total: 1,
      plan_snapshot: structuredClone(plan) as unknown as Record<string, unknown>,
    };
    this.runs.set(run.id, run);
    this.runQueue.push(run.id);
    void this.drainRunQueue();
    return run;
  }

  cancelRun(runId: string): RunRecord {
    const run = this.runs.get(runId);
    if (!run) throw new HttpError(404, "运行任务不存在。");
    if (run.status === "queued") {
      run.cancel_requested = true;
      run.status = "cancelled";
      run.finished = isoNow();
      this.appendRunEvent(run, "任务在队列中已取消。");
      this.runQueue = this.runQueue.filter((id) => id !== runId);
    } else if (run.status === "running") {
      run.cancel_requested = true;
      this.appendRunEvent(run, "已收到取消指令，等待当前网络请求返回后停止。");
      if (this.activeRunId === runId) {
        this.activeAbortController?.abort();
      }
    }
    return run;
  }

  enqueueQuickCollect(rawBody: Record<string, unknown>): RunRecord {
    if ([...this.runs.values()].some((r) => r.plan_id === "__quick_model__" &&
        (r.status === "queued" || r.status === "running"))) {
      throw new HttpError(409, "已有快速采集任务排队或运行中。");
    }
    const config = validateQuickCollectConfig(rawBody);
    const active = resolveActiveQuickModel(this.settings);
    if (!active.ready) {
      throw new HttpError(
        400,
        "当前未检测到可用的模型 API 密钥：请检查 Settings > Secrets 中的 GEMINI_API_KEY，或在「提取模型」中配置可用模型后再启动快速采集。",
      );
    }

    const modeDesc =
      config.stop_mode === "cases"
        ? `目标 ${config.max_cases} 条`
        : config.stop_mode === "duration"
          ? `限时 ${config.max_duration_seconds >= 60 ? `${(config.max_duration_seconds / 60).toFixed(config.max_duration_seconds % 60 === 0 ? 0 : 1)} 分钟` : `${config.max_duration_seconds} 秒`}`
          : `目标 ${config.max_cases} 条 / 限时 ${config.max_duration_seconds >= 60 ? `${(config.max_duration_seconds / 60).toFixed(config.max_duration_seconds % 60 === 0 ? 0 : 1)} 分钟` : `${config.max_duration_seconds} 秒`}`;

    const planName = `模型快速采集 · ${modeDesc}${config.topic ? ` · ${config.topic}` : ""}`;
    const now = isoNow();
    const run: RunRecord = {
      id: `run_${uid().slice(0, 12)}`,
      plan_id: "__quick_model__",
      plan_name: planName,
      status: "queued",
      automatic: false,
      cancel_requested: false,
      created: now,
      started: null,
      finished: null,
      extractor_model: active.model,
      counts: {
        discovered: 0,
        fetched: 0,
        new_cases: 0,
        duplicates: 0,
        leads: 0,
        skipped: 0,
        errors: 0,
        llm_calls: 0,
      },
      errors: [],
      events: [
        {
          time: now,
          message: `模型快速采集已入队：模型 ${active.label}，自动终止条件（${modeDesc}）${config.topic ? `，聚焦方向：${config.topic}` : "，全网自动探索高价值错译"}。`,
        },
      ],
      events_total: 1,
      plan_snapshot: {
        quick_collect: true,
        use_llm: true,
        provider: active.provider,
        model: active.model,
        base_url: this.settings.base_url,
        key_env: this.settings.key_env,
        ...config,
      },
    };
    this.runs.set(run.id, run);
    this.runQueue.push(run.id);
    void this.drainRunQueue();
    return run;
  }

  private async drainRunQueue(): Promise<void> {
    if (this.activeRunId) return;
    while (this.runQueue.length > 0) {
      const nextId = this.runQueue.shift()!;
      const run = this.runs.get(nextId);
      if (!run || run.status !== "queued" || run.cancel_requested) continue;
      this.activeRunId = run.id;
      this.activeAbortController = new AbortController();
      try {
        if ((run.plan_snapshot as Record<string, unknown>).quick_collect === true) {
          await this.executeQuickCollectRun(run, this.activeAbortController.signal);
        } else {
          await this.executeRun(run, this.activeAbortController.signal);
        }
      } catch (err) {
        this.appendRunError(run, `运行异常：${err instanceof Error ? err.message : "未知错误"}`);
        run.status = "failed";
        run.finished = isoNow();
      } finally {
        this.activeRunId = null;
        this.activeAbortController = null;
      }
    }
  }

  private async executeQuickCollectRun(run: RunRecord, parentSignal: AbortSignal): Promise<void> {
    const snap = run.plan_snapshot as Record<string, unknown>;
    const config: QuickCollectConfig = {
      stop_mode: (snap.stop_mode as QuickCollectConfig["stop_mode"]) || "either",
      max_cases: Number(snap.max_cases || 5),
      max_duration_seconds: Number(snap.max_duration_seconds || 120),
      topic: String(snap.topic || ""),
    };
    const settings = { ...this.settings };
    const active = resolveActiveQuickModel(settings);
    if (!active.ready || active.provider !== snap.provider || active.model !== snap.model ||
        settings.base_url !== snap.base_url || settings.key_env !== snap.key_env) {
      throw new HttpError(409, "排队期间提取模型设置已变化，请重新启动采集。");
    }
    const customKey = settings.model
      ? String(settings.secret || (settings.key_env ? process.env[settings.key_env] : "") || "").trim()
      : "";
    const startMs = Date.now();
    const deadlineMs = startMs + config.max_duration_seconds * 1000;
    snap.started_ms = startMs;
    snap.deadline_ms = deadlineMs;

    run.status = "running";
    run.started = isoNow();
    run.extractor_model = active.model;

    // Deadline controller aborts any in-flight network/model call promptly when time limit expires
    const runController = new AbortController();
    let deadlineReached = false;
    const onParentAbort = () => runController.abort();
    parentSignal.addEventListener("abort", onParentAbort, { once: true });
    const deadlineTimer = setTimeout(() => {
      deadlineReached = true;
      runController.abort();
    }, config.max_duration_seconds * 1000);

    const nowIso = isoNow();
    const syntheticPlan: PlanRecord = {
      ...DEFAULT_PLAN,
      id: "__quick_model__",
      name: run.plan_name,
      use_llm: true,
      max_cases: config.max_cases,
      next_run: "",
      schedule_error: "",
      created: nowIso,
      updated: nowIso,
    };

    const robotsCache = new Map<string, string | null>();
    let stopReason = "";
    let roundsDone = 0;

    try {
      this.appendRunEvent(
        run,
        `启动全网自动探索（当前模型：${active.label}），将持续检索高价值真实错译案例直至满足终止条件。`,
      );

      while (roundsDone < MAX_QUICK_ROUNDS) {
        if (run.cancel_requested || parentSignal.aborted) break;
        const stopCheck = checkQuickStopCondition(
          config,
          Date.now() - startMs,
          run.counts.new_cases,
          roundsDone,
          MAX_QUICK_ROUNDS,
        );
        if (stopCheck.shouldStop) {
          stopReason = stopCheck.reason;
          break;
        }

        const remainingCases =
          config.stop_mode === "duration" ? 5 : Math.max(1, config.max_cases - run.counts.new_cases);
        const batchSize = Math.min(5, Math.max(2, remainingCases));
        const existingSnippets = [...this.cases.values()]
          .slice(-20)
          .map((c) => c.source_text.slice(0, 80));

        run.counts.llm_calls += 1;
        this.appendRunEvent(run, `第 ${roundsDone + 1} 轮模型联网搜索中（目标本轮补采约 ${batchSize} 条）…`);

        let roundRes;
        if (active.provider === "gemini") {
          const apiKey = String(
            customKey || process.env.GEMINI_API_KEY || process.env.GOOGLE_API_KEY || process.env.API_KEY || "",
          ).trim();
          roundRes = await runGeminiQuickSearchRound({
            model: active.model,
            apiKey,
            roundIndex: roundsDone,
            topic: config.topic,
            targetBatch: batchSize,
            existingSnippets,
            signal: runController.signal,
          });
        } else {
          roundRes = await runOpenAiCompatQuickRound({
            baseUrl: active.base_url || settings.base_url,
            model: active.model,
            apiKey: customKey,
            roundIndex: roundsDone,
            topic: config.topic,
            targetBatch: batchSize,
            signal: runController.signal,
          });
        }

        roundsDone += 1;

        if (roundRes.error) {
          if (deadlineReached) {
            stopReason = `已达到设定的最长运行时间（${config.max_duration_seconds} 秒），自动终止本次快速采集。`;
            break;
          }
          if (run.cancel_requested || parentSignal.aborted) break;
          this.appendRunError(run, roundRes.error);
          // Do not auto-retry auth/quota/config failures
          if (/密钥|配额|429|403|401|地址/.test(roundRes.error)) {
            stopReason = "因模型接口返回认证或配额错误，已自动停止继续调用。";
            break;
          }
          continue;
        }

        run.counts.discovered += Math.max(roundRes.citations.length, roundRes.cases.length);
        let roundInserted = 0;
        let roundMerged = 0;

        for (const item of roundRes.cases) {
          if (run.cancel_requested || parentSignal.aborted || deadlineReached) break;
          const midStop = checkQuickStopCondition(
            config,
            Date.now() - startMs,
            run.counts.new_cases,
            roundsDone - 1,
            MAX_QUICK_ROUNDS,
          );
          if (midStop.shouldStop) {
            stopReason = midStop.reason;
            break;
          }

          const url = canonicalizeUrl(item.source_url);
          let host = "";
          try {
            host = new URL(url).hostname.toLowerCase();
          } catch {
            run.counts.skipped += 1;
            continue;
          }

          // Try to fetch and ground against the real public webpage body (bounded timeout)
          let article = [...this.articles.values()].find((a) => canonicalizeUrl(a.url) === url);
          let dateBasis = "联网检索引用";
          let groundedInFullBody = false;

          if (!article && !this.isHostBackedOff(host) && Date.now() + 2500 < deadlineMs) {
            const robotsOk = await checkRobotsAllowed(url, robotsCache, runController.signal);
            if (robotsOk) {
              const fetched = await safeFetchText(url, { timeoutMs: 5500, signal: runController.signal });
              if (fetched.ok) {
                this.recordHostSuccess(host);
                const parsed =
                  /html|xml/i.test(fetched.contentType) || /<html|<body|<p\b/i.test(fetched.text.slice(0, 1000))
                    ? parseHtmlDocument(fetched.text, fetched.finalUrl)
                    : { title: item.source_title, published_date: item.published_date, date_basis: "公开网页正文", text: fetched.text.slice(0, 120_000) };

                if (
                  parsed.text.length >= 60 &&
                  isGroundedInText(item.draft.source_text, parsed.text) &&
                  isGroundedInText(item.draft.translated_text, parsed.text)
                ) {
                  groundedInFullBody = true;
                  dateBasis = parsed.date_basis || "公开网页正文";
                  const ctx = extractSurroundingContext(parsed.text, item.draft.source_text);
                  if (!item.draft.prev_context && ctx.prev_context) item.draft.prev_context = ctx.prev_context;
                  if (!item.draft.next_context && ctx.next_context) item.draft.next_context = ctx.next_context;
                  if (!isGroundedInText(item.draft.evidence_quote, parsed.text)) {
                    const matchedLine = parsed.text
                      .split(/\r?\n/)
                      .find((l) => isGroundedInText(item.draft.source_text, l) || isGroundedInText(item.draft.translated_text, l));
                    if (matchedLine) item.draft.evidence_quote = matchedLine.slice(0, 480);
                  }
                  article = {
                    id: `art_${uid().slice(0, 12)}`,
                    url: canonicalizeUrl(fetched.finalUrl),
                    title: parsed.title || item.source_title,
                    published_date: parsed.published_date || item.published_date,
                    collected_at: isoNow(),
                    status: "collected",
                    note: "模型快速采集并已核验完整公开正文。",
                    text: parsed.text,
                    plan_id: "__quick_model__",
                    run_id: run.id,
                    content_hash: sha256(parsed.text),
                  };
                  this.articles.set(article.id, article);
                  run.counts.fetched += 1;
                }
              } else {
                this.recordHostFailure(host, fetched.error || `HTTP ${fetched.status}`, fetched.status === 429);
              }
            }
          }

          if (!article) {
            const excerptText = buildGroundedExcerptArticleText(item);
            article = {
              id: `art_${uid().slice(0, 12)}`,
              url,
              title: item.source_title,
              published_date: item.published_date,
              collected_at: isoNow(),
              status: "collected",
              note: "模型联网检索引用摘录（来源站受限或为动态页面，人工复核请对照原链接）。",
              text: excerptText,
              plan_id: "__quick_model__",
              run_id: run.id,
              content_hash: sha256(excerptText),
            };
            this.articles.set(article.id, article);
            run.counts.fetched += 1;
          }

          if (!groundedInFullBody) {
            item.draft.warnings = [
              ...new Set([
                ...item.draft.warnings,
                "当前缓存为模型联网检索摘录，人工复核前请点击来源链接核对完整正文。",
              ]),
            ];
            // Ensure evidence_quote is locatable in the cached excerpt text
            if (!isGroundedInText(item.draft.evidence_quote, article.text)) {
              item.draft.evidence_quote = item.draft.source_text;
            }
          }

          const outcome = this.ingestExtractedDraft(
            run,
            syntheticPlan,
            article,
            item.draft,
            dateBasis,
            "llm",
            roundRes.modelUsed,
          );
          if (outcome === "inserted") {
            roundInserted += 1;
            run.counts.new_cases += 1;
          } else {
            roundMerged += 1;
            run.counts.duplicates += 1;
          }
        }

        const elapsedSec = Math.max(1, Math.round((Date.now() - startMs) / 1000));
        this.appendRunEvent(
          run,
          `第 ${roundsDone} 轮（${roundRes.angleLabel}）完成：发现 ${roundRes.citations.length} 条引用，新增 ${roundInserted} 条案例${roundMerged ? `、合并 ${roundMerged} 条` : ""}（累计 ${run.counts.new_cases} 条，已耗时 ${elapsedSec} 秒）。`,
        );

        if (roundInserted > 0 || roundMerged > 0) {
          this.organize(true);
        }

        if (stopReason || deadlineReached) break;
        const postStop = checkQuickStopCondition(
          config,
          Date.now() - startMs,
          run.counts.new_cases,
          roundsDone,
          MAX_QUICK_ROUNDS,
        );
        if (postStop.shouldStop) {
          stopReason = postStop.reason;
          break;
        }

        // Brief polite pause between model rounds
        await this.sleepInterruptible(800, runController.signal);
      }
    } finally {
      clearTimeout(deadlineTimer);
      parentSignal.removeEventListener("abort", onParentAbort);
    }

    run.finished = isoNow();
    if (run.cancel_requested || parentSignal.aborted) {
      run.status = "cancelled";
      this.appendRunEvent(run, `任务已手动取消，保留已采集的 ${run.counts.new_cases} 条新案例。`);
    } else {
      if (!stopReason && deadlineReached) {
        stopReason = `已达到设定的最长运行时间（${config.max_duration_seconds} 秒），自动终止本次快速采集。`;
      }
      run.status = run.counts.errors > 0 && run.counts.new_cases === 0 ? "completed_with_errors" : "completed";
      this.appendRunEvent(
        run,
        stopReason || `模型快速采集完成：共新增 ${run.counts.new_cases} 条高价值案例，合并 ${run.counts.duplicates} 条。`,
      );
    }
  }

  private async sleepInterruptible(ms: number, signal: AbortSignal): Promise<void> {
    if (ms <= 0 || signal.aborted) return;
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        signal.removeEventListener("abort", onAbort);
        resolve();
      }, ms);
      const onAbort = () => {
        clearTimeout(timer);
        resolve();
      };
      signal.addEventListener("abort", onAbort, { once: true });
    });
  }

  private async executeRun(run: RunRecord, signal: AbortSignal): Promise<void> {
    const plan = run.plan_snapshot as unknown as PlanRecord;
    run.status = "running";
    run.started = isoNow();
    this.appendRunEvent(
      run,
      plan.use_llm && !this.settings.model
        ? "未配置提取模型，自动回退至免模型结构化与表格规则提取。"
        : "开始公开来源发现与候选预筛（仅访问公开 HTTP/HTTPS 地址并遵守 robots.txt）。",
    );

    const rawCandidates: DiscoveredCandidate[] = [];

    // 1. Direct page URLs (highest priority)
    for (const rawUrl of plan.page_urls || []) {
      rawCandidates.push({
        url: canonicalizeUrl(rawUrl),
        title: rawUrl,
        published_date: "",
        date_basis: "未知",
        snippet: "",
        provider: "page_url",
        score: 100,
        priority: true,
      });
    }

    // 2. RSS / Atom feed URLs
    for (const feedUrl of plan.feed_urls || []) {
      if (run.cancel_requested || signal.aborted) break;
      const res = await safeFetchText(feedUrl, { signal, timeoutMs: 8000 });
      if (!res.ok) {
        this.appendRunError(run, `订阅源读取失败：${res.error || res.status}`, feedUrl);
        continue;
      }
      const parsed = parseFeedXml(res.text, "feed_url");
      rawCandidates.push(...parsed);
      this.appendRunEvent(run, `从订阅源发现 ${parsed.length} 条候选链接。`, feedUrl);
    }

    // 3. Public search provider discovery
    if (!run.cancel_requested && !signal.aborted && plan.search !== "none" && plan.keywords?.length) {
      const discovered = await discoverFromProvider(
        plan.search,
        plan.keywords,
        plan.search_market || "zh-CN",
        Math.max(plan.max_pages * 2, 12),
        signal,
      );
      for (const err of discovered.errors) {
        this.appendRunError(run, err.message, err.url);
      }
      rawCandidates.push(...discovered.candidates);
      this.appendRunEvent(run, `通过 ${plan.search} 发现 ${discovered.candidates.length} 条候选条目。`);
    }

    // 4. Filter, deduplicate & relevance-rank candidates
    const ranked = filterAndRankCandidates(rawCandidates, plan);
    run.counts.discovered = ranked.accepted.length;
    run.counts.skipped += ranked.skipped;
    this.appendRunEvent(
      run,
      `候选预筛完成：保留 ${ranked.accepted.length} 条高相关候选（过滤/去重 ${ranked.skipped} 条），本轮最多读取 ${plan.max_pages} 页。`,
    );

    const existingUrlSet = new Set(
      [...this.articles.values()]
        .filter((a) => a.status === "collected" || a.status === "lead")
        .map((a) => canonicalizeUrl(a.url)),
    );
    const robotsCache = new Map<string, string | null>();
    let fetchedCount = 0;

    for (const cand of ranked.accepted) {
      if (run.cancel_requested || signal.aborted) break;
      if (fetchedCount >= plan.max_pages) break;
      if (run.counts.new_cases >= plan.max_cases) {
        this.appendRunEvent(run, `已达到本轮案例上限（${plan.max_cases}），提前结束抓取。`);
        break;
      }

      if (!plan.revisit && existingUrlSet.has(cand.url)) {
        run.counts.skipped += 1;
        continue;
      }

      let host = "";
      try {
        host = new URL(cand.url).hostname.toLowerCase();
      } catch {
        run.counts.skipped += 1;
        continue;
      }

      const backedOff = this.isHostBackedOff(host);
      if (backedOff) {
        run.counts.skipped += 1;
        this.appendRunEvent(run, `来源主机 ${host} 处于自动退避窗口（至 ${backedOff.next_attempt}），已跳过。`, cand.url);
        continue;
      }

      let title = cand.title;
      let publishedDate = cand.published_date;
      let dateBasis = cand.date_basis;
      let bodyText = "";
      let finalUrl = cand.url;
      let usedExternalHttp = false;

      if (cand.inline_text && cand.inline_text.trim().length >= 40) {
        const check = await validatePublicUrl(cand.url);
        if (!check.ok) {
          this.appendRunError(run, `网址安全校验拦截：${check.reason}`, cand.url);
          continue;
        }
        bodyText = cand.inline_text.trim();
        this.recordHostSuccess(host);
      } else {
        const robotsOk = await checkRobotsAllowed(cand.url, robotsCache, signal);
        if (!robotsOk) {
          run.counts.skipped += 1;
          this.appendRunEvent(run, `遵守 robots.txt 协议，跳过该路径。`, cand.url);
          continue;
        }

        usedExternalHttp = true;
        const res = await safeFetchText(cand.url, { signal, timeoutMs: 9000 });
        if (!res.ok) {
          this.recordHostFailure(host, res.error || `HTTP ${res.status}`, res.status === 429);
          this.appendRunError(run, `读取正文失败：${res.error || res.status}`, cand.url);
          continue;
        }
        this.recordHostSuccess(host);
        finalUrl = canonicalizeUrl(res.finalUrl);
        if (/html|xml/i.test(res.contentType) || /<html|<body|<p\b/i.test(res.text.slice(0, 1000))) {
          const parsed = parseHtmlDocument(res.text, finalUrl);
          title = parsed.title || title;
          if (!publishedDate && parsed.published_date) {
            publishedDate = parsed.published_date;
            dateBasis = parsed.date_basis;
          }
          bodyText = parsed.text;
        } else {
          bodyText = res.text.slice(0, 120_000).trim();
        }
      }

      fetchedCount += 1;
      run.counts.fetched = fetchedCount;
      existingUrlSet.add(finalUrl);

      if (bodyText.length < 30) {
        run.counts.skipped += 1;
        this.appendRunEvent(run, "正文内容过短，跳过提取。", finalUrl);
        continue;
      }

      const contentHash = sha256(bodyText);
      const existingArt = [...this.articles.values()].find((a) => canonicalizeUrl(a.url) === finalUrl);
      const article: ArticleRecord = existingArt
        ? {
            ...existingArt,
            title: title || existingArt.title,
            published_date: publishedDate || existingArt.published_date,
            collected_at: isoNow(),
            text: bodyText,
            plan_id: plan.id,
            run_id: run.id,
            content_hash: contentHash,
          }
        : {
            id: `art_${uid().slice(0, 12)}`,
            url: finalUrl,
            title: title || finalUrl,
            published_date: publishedDate,
            collected_at: isoNow(),
            status: "lead",
            note: "",
            text: bodyText,
            plan_id: plan.id,
            run_id: run.id,
            content_hash: contentHash,
          };

      const drafts = extractStructuredCases(bodyText, article.title, article.url);
      let insertedHere = 0;
      let mergedHere = 0;

      for (const draft of drafts) {
        if (run.counts.new_cases >= plan.max_cases) break;
        if (!this.draftMatchesPlanScope(draft, plan)) continue;
        const outcome = this.ingestExtractedDraft(run, plan, article, draft, dateBasis);
        if (outcome === "inserted") {
          insertedHere += 1;
          run.counts.new_cases += 1;
        } else {
          mergedHere += 1;
          run.counts.duplicates += 1;
        }
      }

      if (insertedHere > 0 || mergedHere > 0) {
        article.status = "collected";
        article.note = `已提取 ${insertedHere} 条新案例${mergedHere > 0 ? `，合并 ${mergedHere} 条来源证据` : ""}（均已正文定位）。`;
        this.articles.set(article.id, article);
        this.appendRunEvent(run, `${article.title.slice(0, 60)}：${article.note}`, article.url);
      } else {
        const rel = scoreCandidateRelevance(`${article.title}\n${bodyText.slice(0, 4000)}`);
        if (rel >= 2.5 || cand.priority) {
          article.status = "lead";
          article.note = buildLeadSummaryNote(bodyText, article.title);
          this.articles.set(article.id, article);
          run.counts.leads += 1;
          this.appendRunEvent(run, `保存为待补充线索：${article.title.slice(0, 60)}`, article.url);
        } else {
          article.status = "out_of_scope";
          article.note = "正文未检测到明显错译信号或可定位句对。";
          this.articles.set(article.id, article);
          run.counts.skipped += 1;
        }
      }

      if (usedExternalHttp && fetchedCount < plan.max_pages) {
        await this.sleepInterruptible(Math.min(plan.request_delay || 2, 4) * 500, signal);
      }
    }

    if (run.counts.new_cases > 0 || run.counts.duplicates > 0) {
      this.organize(true);
    }

    run.finished = isoNow();
    if (run.cancel_requested || signal.aborted) {
      run.status = "cancelled";
      this.appendRunEvent(run, "任务已按请求取消，已完成的结果已保留。");
    } else if (run.counts.errors > 0) {
      run.status = "completed_with_errors";
      this.appendRunEvent(
        run,
        `本轮采集结束（含 ${run.counts.errors} 项错误）：读取 ${run.counts.fetched} 页，新案例 ${run.counts.new_cases}，合并 ${run.counts.duplicates}，线索 ${run.counts.leads}。`,
      );
    } else {
      run.status = "completed";
      this.appendRunEvent(
        run,
        `本轮采集完成：读取 ${run.counts.fetched} 页，新案例 ${run.counts.new_cases}，合并 ${run.counts.duplicates}，线索 ${run.counts.leads}。`,
      );
    }
  }

  // --- Production ---

  listProduction(approval = "", languagePair = "") {
    const all = [...this.production.values()].sort((a, b) => b.created.localeCompare(a.created));
    const counts = { total: all.length, pending: 0, approved: 0, archived: 0 };
    for (const item of all) {
      if (item.approval in counts) counts[item.approval]++;
    }
    const items = all.filter(
      (item) =>
        (!approval || item.approval === approval) &&
        (!languagePair || item.language_pair.toLowerCase() === languagePair.trim().toLowerCase()),
    );
    return { items, counts };
  }

  commitProduction(preview: ProductionPreview, confirmed: boolean, languagePair = "", names: string[] = []) {
    const record = createProductionRecord(preview, confirmed, languagePair, names);
    for (const existing of this.production.values()) {
      if (existing.fingerprint === record.fingerprint) {
        return existing;
      }
    }
    this.production.set(record.id, record);
    return record;
  }

  reviewProduction(
    id: string,
    payload: { version: number; approval: string; reviewer: string; review_note: string; language_pair?: string },
  ) {
    const item = this.production.get(id);
    if (!item) throw new HttpError(404, "生产实例不存在。");
    if (payload.version !== item.version) throw new HttpError(409, "记录已被更新，请刷新后重试。");
    if (!Object.hasOwn(PRODUCTION_APPROVALS, payload.approval)) {
      throw new HttpError(400, "清单状态无效。");
    }
    if (!payload.reviewer.trim()) throw new HttpError(400, "请填写复核人。");
    if (payload.approval === "archived" && !payload.review_note.trim()) {
      throw new HttpError(400, "归档前请填写说明。");
    }
    item.approval = payload.approval as ProductionRecord["approval"];
    item.status = PRODUCTION_APPROVALS[item.approval];
    item.reviewer = payload.reviewer.trim();
    item.review_note = payload.review_note.trim();
    if (payload.language_pair !== undefined) {
      item.language_pair = payload.language_pair.trim() ? normalizeLanguagePair(payload.language_pair) : "";
    }
    item.version += 1;
    item.updated = isoNow();
    return item;
  }

  productionChecklist(onlyApproved = false, languagePair = "") {
    return buildChecklistPackage([...this.production.values()], onlyApproved, languagePair);
  }

  // --- Knowledge ---

  organize(automatic = false) {
    const now = isoNow();

    // 1. Sync non-rejected cases into knowledge items
    for (const c of this.cases.values()) {
      if (c.status === "rejected") continue;
      const kiId = `ki_case_${c.id}`;
      const mapped = classifyCaseErrorType(c.error_type);
      const pair = `${c.source_lang.toLowerCase()}>${c.target_lang.toLowerCase()}`;
      const existing = this.knowledgeItems.get(kiId);
      const ki: KnowledgeItem = {
        id: kiId,
        version: existing ? existing.version : 1,
        entry_type: "reported",
        status: c.status === "verified" ? "reviewed" : "pending",
        pair,
        source_lang: c.source_lang,
        target_lang: c.target_lang,
        domain: c.content_type || "unknown",
        dimension: mapped.dimension,
        taxonomy_code: mapped.taxonomy_code,
        label: mapped.label,
        error_l1: mapped.dimension || ERROR_TYPES[c.error_type] || c.error_type,
        error_l2: mapped.label,
        unmapped: mapped.unmapped,
        classification_basis: mapped.classification_basis,
        source_text: c.source_text,
        translated_text: c.translated_text,
        corrected_text: c.corrected_text,
        error_spans: c.error_spans,
        prev_context: c.prev_context,
        next_context: c.next_context,
        explanation: c.error_analysis,
        prevention: c.prevention,
        context: c.context,
        model_reported: c.model_name || c.tool_name || "未披露",
        citation_kind: "case-evidence",
        source_title: c.source_title,
        source_url: c.source_url,
        severity: c.severity,
        severity_original: SEVERITIES[c.severity] || "未知",
        frequency: "未提供",
        intake_version: "1.4.0",
        reviewer: c.reviewer,
        review_note: c.review_note,
        reviews: existing?.reviews || [],
        sources: c.evidence.map((ev) => ({
          source_url: ev.url,
          source_title: ev.title,
          entry_type: "reported",
          citation_kind: "case-evidence",
          source_status: "已缓存正文",
          model_reported: c.model_name || "未披露",
          record_date: ev.published_date || "未知",
          recorded_at: ev.collected_at,
        })),
        source_case_id: c.id,
        source_article_id: c.evidence[0]?.article_id,
        created: existing ? existing.created : c.created,
        updated: now,
      };
      this.knowledgeItems.set(kiId, ki);
    }

    // 1.5 Compute character 3-gram approximate duplicate clusters (reducing manual review duplication)
    const activeForClustering = [...this.knowledgeItems.values()].filter(
      (i) => i.status !== "deprecated" && i.entry_type !== "source_note" && i.entry_type !== "statistical",
    );
    const similarAssignments = computeSimilarGroups(activeForClustering, 0.65);
    for (const item of this.knowledgeItems.values()) {
      const assigned = similarAssignments.get(item.id);
      if (assigned) {
        item.similar_group_id = assigned.similar_group_id;
        item.similar_count = assigned.similar_count;
      } else {
        delete item.similar_group_id;
        delete item.similar_count;
      }
    }

    // 2. Group active items into rules by (pair, domain, taxonomy_code)
    const groups = new Map<string, KnowledgeItem[]>();
    for (const item of this.knowledgeItems.values()) {
      if (item.status === "deprecated" || item.entry_type === "source_note" || !item.taxonomy_code) continue;
      const key = `${item.pair}||${item.domain}||${item.taxonomy_code}`;
      const list = groups.get(key) || [];
      list.push(item);
      groups.set(key, list);
    }

    let changedRules = 0;
    const seenRuleIds = new Set<string>();

    for (const [key, items] of groups.entries()) {
      const [pair, domain, code] = key.split("||");
      const tax = TAXONOMY_BY_CODE.get(code);
      if (!tax) continue;
      const ruleId = `rule_${sha256(key).slice(0, 12)}`;
      seenRuleIds.add(ruleId);
      const existing = this.knowledgeRules.get(ruleId);
      const supportReviewed = items.filter((i) => i.status === "reviewed").length;
      const modelsReported: Record<string, number> = {};
      for (const it of items) {
        if (it.model_reported && it.model_reported !== "未披露" && it.model_reported !== "未知") {
          modelsReported[it.model_reported] = (modelsReported[it.model_reported] || 0) + 1;
        }
      }
      const preventions = [...new Set(items.map((i) => i.prevention.trim()).filter(Boolean))].slice(0, 5);
      const sources = [
        ...new Map(
          items
            .filter((i) => i.source_url)
            .map((i) => [i.source_url, { url: i.source_url, title: i.source_title || i.source_url }]),
        ).values(),
      ];

      const nextStatus: KnowledgeRule["status"] =
        existing?.status === "active" && supportReviewed > 0
          ? "active"
          : existing?.status === "retired"
            ? "retired"
            : "draft";

      const rule: KnowledgeRule = {
        id: ruleId,
        version: existing ? existing.version : 1,
        status: nextStatus,
        stale: false,
        taxonomy_code: code,
        dimension: tax.dimension,
        label: tax.label,
        scope: { pair, domain },
        check: tax.check,
        limitations: tax.limitations,
        mitigation_layers: existing?.mitigation_layers?.length ? existing.mitigation_layers : recommendedLayers(code),
        prompt_guidance: existing?.prompt_guidance || "",
        detector: existing?.detector ?? null,
        support_total: items.length,
        support_reviewed: supportReviewed,
        reported_total: items.filter((i) => i.entry_type === "reported").length,
        observed_total: items.filter((i) => i.entry_type === "observed").length,
        reconstructed_total: items.filter((i) => ["reconstructed", "pattern"].includes(i.entry_type)).length,
        prevention_digest: preventions,
        models_reported: modelsReported,
        examples: items.slice(0, 5).map((i) => ({
          id: i.id,
          entry_type: i.entry_type,
          status: i.status,
          source_text: i.source_text,
          translated_text: i.translated_text,
          corrected_text: i.corrected_text,
        })),
        sources,
        reviewer: existing?.reviewer || "",
        review_note: existing?.review_note || "",
        created: existing ? existing.created : now,
        updated: now,
      };
      if (!existing || existing.support_total !== rule.support_total || existing.support_reviewed !== rule.support_reviewed) {
        changedRules++;
      }
      this.knowledgeRules.set(ruleId, rule);
    }

    // Mark rules without current support as stale
    for (const rule of this.knowledgeRules.values()) {
      if (!seenRuleIds.has(rule.id)) {
        rule.stale = true;
        if (rule.status === "active") rule.status = "draft";
        rule.support_total = 0;
        rule.support_reviewed = 0;
      }
    }

    const unmapped = [...this.knowledgeItems.values()].filter((i) => i.unmapped && i.status !== "deprecated").length;
    const cycle: OrganizeCycle = {
      id: uid(),
      created: now,
      finished: now,
      automatic,
      total: this.knowledgeItems.size,
      rules: this.knowledgeRules.size,
      changed_rules: changedRules,
      unmapped,
    };
    this.cycles.unshift(cycle);
    if (this.cycles.length > 20) this.cycles.length = 20;
    return cycle;
  }

  knowledgeDashboard() {
    const items = [...this.knowledgeItems.values()];
    const rules = [...this.knowledgeRules.values()];
    const entryTypes: Record<string, number> = {};
    const pairMap = new Map<string, { pair: string; total: number; reviewed: number; families: Set<string> }>();

    for (const it of items) {
      if (it.status === "deprecated") continue;
      entryTypes[it.entry_type] = (entryTypes[it.entry_type] || 0) + 1;
      const p = it.pair || "unknown>unknown";
      const row = pairMap.get(p) || { pair: p, total: 0, reviewed: 0, families: new Set<string>() };
      row.total++;
      if (it.status === "reviewed") row.reviewed++;
      if (it.taxonomy_code) row.families.add(it.taxonomy_code);
      pairMap.set(p, row);
    }

    const target = this.knowledgeSettings.pair_target || 100;
    const coverage = [...pairMap.values()]
      .map((r) => ({
        pair: r.pair,
        total: r.total,
        reviewed: r.reviewed,
        target,
        deficit: Math.max(0, target - r.reviewed),
        pattern_families: r.families.size,
      }))
      .sort((a, b) => b.total - a.total || a.pair.localeCompare(b.pair));

    return {
      counts: {
        total: items.length,
        pending: items.filter((i) => i.status === "pending").length,
        reviewed: items.filter((i) => i.status === "reviewed").length,
        rules: rules.length,
        active_rules: rules.filter((r) => r.status === "active" && !r.stale).length,
      },
      entry_types: entryTypes,
      entry_type_labels: ENTRY_TYPE_LABELS,
      status_labels: KNOWLEDGE_STATUS_LABELS,
      rule_status_labels: RULE_STATUS_LABELS,
      mitigation_layers: MITIGATION_LAYERS,
      detector_modes: DETECTOR_MODES,
      coverage,
      taxonomy: TAXONOMY,
      settings: this.knowledgeSettings,
      cycles: this.cycles,
      imports: [],
      unmapped: items.filter((i) => i.unmapped && i.status !== "deprecated").length,
      source_health: this.sourceHealth,
    };
  }

  queryKnowledgeItems(filters: Record<string, string>, page = 1, pageSize = 30, allRows = false) {
    let rows = [...this.knowledgeItems.values()];
    const q = (filters.q || "").trim().toLowerCase();
    if (q) {
      rows = rows.filter((i) =>
        [i.source_text, i.translated_text, i.corrected_text, i.explanation, i.prevention, i.source_title, i.model_reported]
          .some((v) => String(v || "").toLowerCase().includes(q)),
      );
    }
    if (filters.entry_type) rows = rows.filter((i) => i.entry_type === filters.entry_type);
    if (filters.status) rows = rows.filter((i) => i.status === filters.status);
    if (filters.pair) rows = rows.filter((i) => i.pair.toLowerCase() === filters.pair.toLowerCase());
    if (filters.domain) rows = rows.filter((i) => i.domain.toLowerCase().includes(filters.domain.toLowerCase()));
    if (filters.taxonomy_code) rows = rows.filter((i) => i.taxonomy_code === filters.taxonomy_code);

    rows.sort((a, b) => b.updated.localeCompare(a.updated));
    const total = rows.length;
    if (allRows) return { items: rows, total, page: 1, page_size: total || 30 };
    const start = (Math.max(1, page) - 1) * pageSize;
    return { items: rows.slice(start, start + pageSize), total, page, page_size: pageSize };
  }

  queryKnowledgeRules(filters: Record<string, string>) {
    const q = (filters.q || "").trim().toLowerCase();
    return [...this.knowledgeRules.values()].filter((r) => {
      if (filters.status && r.status !== filters.status) return false;
      if (filters.pair && r.scope.pair.toLowerCase() !== filters.pair.toLowerCase()) return false;
      if (filters.taxonomy_code && r.taxonomy_code !== filters.taxonomy_code) return false;
      if (
        q &&
        ![r.label, r.check, r.limitations, r.prompt_guidance, r.taxonomy_code, r.scope.pair, r.scope.domain].some((v) =>
          String(v || "").toLowerCase().includes(q),
        )
      ) {
        return false;
      }
      return true;
    });
  }

  addObserved(body: Record<string, unknown>) {
    const pair = normalizeLanguagePair(String(body.pair || ""));
    const [srcLang, tgtLang] = pair.split(">");
    const sourceText = String(body.source_text || "").trim();
    const translatedText = String(body.translated_text || "").trim();
    if (sourceText.length < 2 || translatedText.length < 2) {
      throw new HttpError(400, "原文与错误译文至少需 2 个字符。");
    }

    const code = String(body.taxonomy_code || "").trim();
    const tax = code ? TAXONOMY_BY_CODE.get(code) : undefined;
    const now = isoNow();
    const normSrc = normalized(sourceText);
    const normTgt = normalized(translatedText);

    // Deduplicate against existing observed items with identical source+target
    for (const existing of this.knowledgeItems.values()) {
      if (
        existing.entry_type === "observed" &&
        existing.pair === pair &&
        normalized(existing.source_text) === normSrc &&
        normalized(existing.translated_text) === normTgt
      ) {
        return { item: existing, inserted: false };
      }
    }

    const item: KnowledgeItem = {
      id: `ki_obs_${uid().slice(0, 10)}`,
      version: 1,
      entry_type: "observed",
      status: "pending",
      pair,
      source_lang: srcLang,
      target_lang: tgtLang,
      domain: String(body.domain || "general").trim() || "general",
      dimension: tax?.dimension || "",
      taxonomy_code: tax?.code || "",
      label: tax?.label || "未映射",
      error_l1: String(body.error_l1 || tax?.dimension || "").trim(),
      error_l2: String(body.error_l2 || tax?.label || "").trim(),
      unmapped: !tax,
      classification_basis: tax
        ? "本地映射 v2：按用户指定的本地子类代码归一；等待人工复核。"
        : "暂未指定规范子类，待复核时映射。",
      source_text: sourceText,
      translated_text: translatedText,
      corrected_text: String(body.corrected_text || "").trim(),
      error_spans: Array.isArray(body.error_spans) ? body.error_spans.map(String) : [],
      prev_context: String(body.prev_context || "").trim(),
      next_context: String(body.next_context || "").trim(),
      explanation: String(body.explanation || "").trim(),
      prevention: String(body.prevention || "").trim(),
      context: String(body.context || "").trim(),
      model_reported: String(body.model_reported || "").trim() || "未披露",
      citation_kind: "local-observed",
      source_title: String(body.source_title || "本地实测 LLM 录入").trim(),
      source_url: "",
      severity: normalizeSeverity(String(body.severity || body.severity_original || "")),
      severity_original: String(body.severity_original || "未提供").trim() || "未提供",
      frequency: "未提供",
      intake_version: "1.4.0",
      reviewer: "",
      review_note: "",
      reviews: [],
      sources: [
        {
          source_title: String(body.source_title || "本地实测 LLM 录入").trim(),
          entry_type: "observed",
          citation_kind: "local-observed",
          source_status: "本地实测",
          model_reported: String(body.model_reported || "").trim() || "未披露",
          recorded_at: now,
          source_text: sourceText,
          translated_text: translatedText,
          corrected_text: String(body.corrected_text || "").trim(),
          explanation: String(body.explanation || "").trim(),
          domain: String(body.domain || "general").trim() || "general",
          severity_original: String(body.severity_original || "未提供").trim(),
        },
      ],
      created: now,
      updated: now,
    };
    this.knowledgeItems.set(item.id, item);
    this.organize(false);
    return { item, inserted: true };
  }

  reviewKnowledgeItem(id: string, body: Record<string, unknown>) {
    const item = this.knowledgeItems.get(id);
    if (!item) throw new HttpError(404, "知识条目不存在。");
    if (item.source_case_id) throw new HttpError(400, "来自案例库的条目请在原案例页面复核。");
    if (Number(body.version) !== item.version) throw new HttpError(409, "条目已有新版本，请刷新后重试。");

    const status = String(body.status || "") as KnowledgeItem["status"];
    const reviewer = String(body.reviewer || "").trim();
    const reviewNote = String(body.review_note || "").trim();
    if (!Object.hasOwn(KNOWLEDGE_STATUS_LABELS, status)) throw new HttpError(400, "复核状态无效。");
    if (!reviewer || !reviewNote) throw new HttpError(400, "复核人和复核说明不能为空。");

    const code = String(body.taxonomy_code || "").trim();
    if (code) {
      const tax = TAXONOMY_BY_CODE.get(code);
      if (!tax) throw new HttpError(400, "无效的分类代码。");
      item.taxonomy_code = tax.code;
      item.dimension = tax.dimension;
      item.label = tax.label;
      item.unmapped = false;
      item.classification_basis = `人工复核映射（${reviewer}）：归类为 ${tax.code} · ${tax.label}。`;
    }
    if (typeof body.prevention === "string") {
      item.prevention = body.prevention.trim();
    }

    item.status = status;
    item.reviewer = reviewer;
    item.review_note = reviewNote;
    item.version += 1;
    item.updated = isoNow();
    item.reviews.push({ reviewer, review_note: reviewNote, status, time: item.updated });
    this.organize(false);
    return item;
  }

  reviewKnowledgeRule(id: string, body: Record<string, unknown>) {
    const rule = this.knowledgeRules.get(id);
    if (!rule) throw new HttpError(404, "分类规则不存在。");
    if (Number(body.version) !== rule.version) throw new HttpError(409, "规则已有新版本，请刷新后重试。");

    const status = String(body.status || "") as KnowledgeRule["status"];
    const reviewer = String(body.reviewer || "").trim();
    const reviewNote = String(body.review_note || "").trim();
    if (!Object.hasOwn(RULE_STATUS_LABELS, status)) throw new HttpError(400, "规则状态无效。");
    if (!reviewer || !reviewNote) throw new HttpError(400, "复核人和复核说明不能为空。");
    if (status === "active" && (rule.stale || rule.support_reviewed < 1)) {
      throw new HttpError(400, "没有已复核支持记录，不能启用此规则。");
    }

    rule.status = status;
    rule.reviewer = reviewer;
    rule.review_note = reviewNote;
    rule.version += 1;
    rule.updated = isoNow();
    return rule;
  }

  updateRuleSpec(id: string, body: Record<string, unknown>) {
    const rule = this.knowledgeRules.get(id);
    if (!rule) throw new HttpError(404, "分类规则不存在。");
    if (Number(body.version) !== rule.version) throw new HttpError(409, "规则已有新版本，请刷新后重试。");

    const reviewer = String(body.reviewer || "").trim();
    const reviewNote = String(body.review_note || "").trim();
    if (!reviewer || !reviewNote) throw new HttpError(400, "修订人和修订说明不能为空。");

    const layers = Array.isArray(body.mitigation_layers)
      ? body.mitigation_layers.map(String).filter((k) => Object.hasOwn(MITIGATION_LAYERS, k))
      : [];
    const promptGuidance = String(body.prompt_guidance || "").trim();
    const detector = validateDetector(body.detector as DetectorSpec | null | undefined);

    const changed =
      JSON.stringify(rule.mitigation_layers) !== JSON.stringify(layers) ||
      rule.prompt_guidance !== promptGuidance ||
      JSON.stringify(rule.detector) !== JSON.stringify(detector);

    if (!changed) return rule;

    rule.mitigation_layers = layers;
    rule.prompt_guidance = promptGuidance;
    rule.detector = detector;
    rule.reviewer = reviewer;
    rule.review_note = reviewNote;
    if (rule.status === "active") rule.status = "draft";
    rule.version += 1;
    rule.updated = isoNow();
    return rule;
  }

  private evalSamples(filters: { pair?: string; domain?: string; taxonomy_code?: string; only_reviewed?: boolean }): EvalSample[] {
    return [...this.knowledgeItems.values()]
      .filter((i) => {
        if (i.status === "deprecated" || i.entry_type === "source_note" || i.entry_type === "statistical") return false;
        if (filters.only_reviewed && i.status !== "reviewed") return false;
        if (filters.pair && i.pair.toLowerCase() !== filters.pair.toLowerCase()) return false;
        if (filters.domain && !i.domain.toLowerCase().includes(filters.domain.toLowerCase())) return false;
        if (filters.taxonomy_code && i.taxonomy_code !== filters.taxonomy_code) return false;
        return true;
      })
      .map((i) => ({
        id: i.id,
        pair: i.pair,
        domain: i.domain,
        taxonomy_code: i.taxonomy_code,
        source_text: i.source_text,
        translated_text: i.translated_text,
        corrected_text: i.corrected_text,
        severity: i.severity,
      }));
  }

  dryRunRule(ruleId: string, body: { detector?: DetectorSpec | null; pair?: string; taxonomy_code?: string; only_reviewed?: boolean }) {
    const rule = ruleId ? this.knowledgeRules.get(ruleId) : undefined;
    if (ruleId && !rule) throw new HttpError(404, "分类规则不存在。");
    const det = body.detector !== undefined ? body.detector : rule?.detector;
    if (!det) throw new HttpError(400, "请先选择要回测的检测器。");

    const pair = body.pair || rule?.scope.pair || "";
    const code = body.taxonomy_code || rule?.taxonomy_code || "";
    const inScope = this.evalSamples({ pair, taxonomy_code: code, only_reviewed: body.only_reviewed });
    const inScopeIds = new Set(inScope.map((s) => s.id));
    const globalNeg = this.evalSamples({ only_reviewed: body.only_reviewed }).filter((s) => !inScopeIds.has(s.id));
    return dryRunDetector(det, inScope, globalNeg);
  }

  benchmark(body: { only_active?: boolean; only_reviewed?: boolean; pair?: string; domain?: string }) {
    const samples = this.evalSamples({
      pair: body.pair,
      domain: body.domain,
      only_reviewed: body.only_reviewed,
    });
    return benchmarkDetectors([...this.knowledgeRules.values()], samples, Boolean(body.only_active));
  }

  challengeSeeds(body: { pair?: string; taxonomy_code?: string; limit?: number }) {
    const samples = this.evalSamples({ pair: body.pair, taxonomy_code: body.taxonomy_code });
    return generateChallengeSeeds(samples, Math.max(1, Math.min(200, Number(body.limit || 30))));
  }

  analyticsMatrix(filters: Record<string, string>) {
    const onlyReviewed = String(filters.scope || "").toLowerCase() === "reviewed";
    const pairFilter = String(filters.pair || "").trim().toLowerCase();
    const domainFilter = String(filters.domain || "").trim().toLowerCase();
    const originFilter = String(filters.origin || "").trim().toLowerCase();

    const originCounts = Object.fromEntries(
      Object.entries(ORIGINS).map(([k, v]) => [k, { origin: k, label: v, total: 0, verified: 0 }]),
    );
    const caseOrigins = new Map<string, string>();
    for (const c of this.cases.values()) {
      const origin = Object.hasOwn(originCounts, c.translation_origin) ? c.translation_origin : "unknown";
      caseOrigins.set(c.id, origin);
      if (originFilter && origin !== originFilter) continue;
      if (onlyReviewed && c.status !== "verified") continue;
      const pair = `${c.source_lang.toLowerCase()}>${c.target_lang.toLowerCase()}`;
      if (pairFilter && pair !== pairFilter) continue;
      if (domainFilter && !c.content_type.toLowerCase().includes(domainFilter)) continue;
      originCounts[origin].total++;
      if (c.status === "verified") originCounts[origin].verified++;
    }

    const ruleIndex = new Map<string, KnowledgeRule>();
    for (const r of this.knowledgeRules.values()) {
      if (r.stale || r.status === "retired") continue;
      if (pairFilter && r.scope.pair.toLowerCase() !== pairFilter) continue;
      if (domainFilter && !r.scope.domain.toLowerCase().includes(domainFilter)) continue;
      ruleIndex.set(`${r.scope.pair}||${r.scope.domain}||${r.taxonomy_code}`, r);
    }

    let itemsTotal = 0;
    let itemsReviewed = 0;
    const dimTotal = new Map<string, number>();
    const dimReviewed = new Map<string, number>();
    const modelTotal = new Map<string, number>();
    const modelReviewed = new Map<string, number>();
    const modelDims = new Map<string, Map<string, number>>();
    const modelSubs = new Map<string, Map<string, number>>();
    const layerCounts = new Map<string, number>();
    const hotspotsMap = new Map<string, Record<string, unknown>>();

    const undeclared = new Set(["", "未知", "未披露", "来源未披露", "未实测", "未提供", "unknown", "n/a"]);

    for (const item of this.knowledgeItems.values()) {
      if (item.status === "deprecated" || item.entry_type === "source_note" || item.entry_type === "statistical") continue;
      if (onlyReviewed && item.status !== "reviewed") continue;
      if (pairFilter && item.pair.toLowerCase() !== pairFilter) continue;
      if (domainFilter && !item.domain.toLowerCase().includes(domainFilter)) continue;
      if (originFilter) {
        const orig = item.source_case_id ? caseOrigins.get(item.source_case_id) || "unknown" : item.entry_type === "observed" ? "ai" : "unknown";
        if (orig !== originFilter) continue;
      }

      itemsTotal++;
      const isRev = item.status === "reviewed";
      if (isRev) itemsReviewed++;

      const dim = item.dimension || "未映射";
      dimTotal.set(dim, (dimTotal.get(dim) || 0) + 1);
      if (isRev) dimReviewed.set(dim, (dimReviewed.get(dim) || 0) + 1);

      const mName = normalized(item.model_reported);
      if (["observed", "reported"].includes(item.entry_type) && !undeclared.has(mName.toLowerCase())) {
        modelTotal.set(mName, (modelTotal.get(mName) || 0) + 1);
        if (isRev) modelReviewed.set(mName, (modelReviewed.get(mName) || 0) + 1);
        const md = modelDims.get(mName) || new Map<string, number>();
        md.set(dim, (md.get(dim) || 0) + 1);
        modelDims.set(mName, md);
        if (item.taxonomy_code) {
          const ms = modelSubs.get(mName) || new Map<string, number>();
          ms.set(item.taxonomy_code, (ms.get(item.taxonomy_code) || 0) + 1);
          modelSubs.set(mName, ms);
        }
      }

      const rKey = `${item.pair}||${item.domain}||${item.taxonomy_code}`;
      const rinfo = ruleIndex.get(rKey);
      const layers = rinfo?.mitigation_layers?.length ? rinfo.mitigation_layers : recommendedLayers(item.taxonomy_code);
      for (const layer of layers) {
        if (Object.hasOwn(MITIGATION_LAYERS, layer)) {
          layerCounts.set(layer, (layerCounts.get(layer) || 0) + 1);
        }
      }

      if (item.taxonomy_code) {
        let entry = hotspotsMap.get(rKey) as
          | {
              pair: string;
              domain: string;
              taxonomy_code: string;
              dimension: string;
              label: string;
              total: number;
              reviewed: number;
              rule_id: string;
              rule_status: string;
              has_prompt_guidance: boolean;
              has_detector: boolean;
              mitigation_layers: string[];
            }
          | undefined;
        if (!entry) {
          entry = {
            pair: item.pair,
            domain: item.domain,
            taxonomy_code: item.taxonomy_code,
            dimension: dim,
            label: item.label || TAXONOMY_BY_CODE.get(item.taxonomy_code)?.label || item.taxonomy_code,
            total: 0,
            reviewed: 0,
            rule_id: rinfo?.id || "",
            rule_status: rinfo?.status || "none",
            has_prompt_guidance: Boolean(rinfo?.prompt_guidance?.trim()),
            has_detector: Boolean(rinfo?.detector),
            mitigation_layers: layers,
          };
          hotspotsMap.set(rKey, entry);
        }
        entry.total++;
        if (isRev) entry.reviewed++;
      }
    }

    const modelMatrix = [...modelTotal.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 15)
      .map(([model, total]) => ({
        model,
        total,
        reviewed: modelReviewed.get(model) || 0,
        by_dimension: Object.fromEntries(modelDims.get(model) || []),
        top_subtypes: [...(modelSubs.get(model) || new Map()).entries()]
          .sort((a, b) => b[1] - a[1])
          .slice(0, 4)
          .map(([code, count]) => ({ code, label: TAXONOMY_BY_CODE.get(code)?.label || code, count })),
      }));

    const hotspots = [...hotspotsMap.values()].sort(
      (a, b) => (b.total as number) - (a.total as number) || (b.reviewed as number) - (a.reviewed as number),
    );
    const ruleGaps = hotspots.filter(
      (h) => h.rule_status !== "active" || (!h.has_prompt_guidance && !h.has_detector),
    );
    const scopedRules = [...ruleIndex.values()];

    return {
      filters: { scope: onlyReviewed ? "reviewed" : "all", pair: pairFilter, domain: domainFilter, origin: originFilter },
      summary: {
        items_total: itemsTotal,
        items_reviewed: itemsReviewed,
        rules_total: scopedRules.length,
        rules_active: scopedRules.filter((r) => r.status === "active").length,
        rules_with_prompt: scopedRules.filter((r) => Boolean(r.prompt_guidance.trim())).length,
        rules_with_detector: scopedRules.filter((r) => Boolean(r.detector)).length,
        rules_engineered: scopedRules.filter((r) => Boolean(r.prompt_guidance.trim() || r.detector)).length,
        distinct_models: modelTotal.size,
      },
      origin_breakdown: Object.values(originCounts),
      dimension_breakdown: [...dimTotal.entries()]
        .sort((a, b) => b[1] - a[1])
        .map(([dimension, total]) => ({ dimension, total, reviewed: dimReviewed.get(dimension) || 0 })),
      model_matrix: modelMatrix,
      hotspots: hotspots.slice(0, 25),
      rule_gaps: ruleGaps.slice(0, 15),
      layer_distribution: Object.entries(MITIGATION_LAYERS).map(([layer, label]) => ({
        layer,
        label,
        count: layerCounts.get(layer) || 0,
      })),
      mitigation_layers: MITIGATION_LAYERS,
      detector_modes: DETECTOR_MODES,
      honesty: "统计仅反映当前已收录/已复核样本数量，不代表任何模型的真实错误率或全网总体分布。",
    };
  }

  // --- Knowledge Plans & Import Preview/Commit ---

  createCoveragePlan(pair: string, useLlm = false) {
    const cleanPair = normalizeLanguagePair(pair);
    return this.savePlan({
      ...DEFAULT_PLAN,
      name: `覆盖补充 · ${cleanPair}`,
      language_pairs: [cleanPair],
      keywords: [`${cleanPair} mistranslation`, `${cleanPair} translation error`],
      search: "github_issues",
      use_llm: useLlm,
      enabled: false,
    });
  }

  createSourcePlan(useLlm = false) {
    const urls = [...new Set([...this.knowledgeItems.values()].map((i) => i.source_url).filter((u) => /^https?:\/\//i.test(u)))].slice(0, 20);
    return this.savePlan({
      ...DEFAULT_PLAN,
      name: useLlm ? "参考来源 · API 辅助补充计划" : "参考来源 · 免模型补充计划",
      search: urls.length ? "none" : "github_issues",
      keywords: urls.length ? [] : ["mistranslation", "translation error"],
      page_urls: urls,
      use_llm: useLlm,
      enabled: false,
    });
  }

  createBlindspotPlan(body: { pair?: string; taxonomy_code?: string; domain?: string; search?: string; use_llm?: boolean }) {
    const pair = body.pair ? normalizeLanguagePair(body.pair) : "";
    const tax = body.taxonomy_code ? TAXONOMY_BY_CODE.get(body.taxonomy_code) : undefined;
    const label = tax?.label || body.taxonomy_code || "高频盲区";
    return this.savePlan({
      ...DEFAULT_PLAN,
      name: `盲区反驱 · ${pair || "全部语对"} · ${label}`,
      language_pairs: pair ? [pair] : [],
      keywords: [`${label} mistranslation`, `${body.domain || "i18n"} translation error ${tax?.code || ""}`.trim()],
      search: body.search || "github_issues",
      use_llm: Boolean(body.use_llm),
      enabled: false,
    });
  }

  previewImport(filename: string, contentBuffer: Buffer) {
    const lower = filename.toLowerCase();
    const text = contentBuffer.toString("utf8").replace(/^\ufeff/, "");
    const parsedItems: Partial<KnowledgeItem>[] = [];
    const errors: string[] = [];

    if (lower.endsWith(".jsonl")) {
      const lines = text.split(/\r?\n/).filter((l) => l.trim());
      lines.forEach((line, idx) => {
        try {
          const obj = JSON.parse(line);
          if (!obj.source_text && !obj.translated_text) {
            errors.push(`第 ${idx + 1} 行缺少 source_text 或 translated_text`);
            return;
          }
          parsedItems.push({
            entry_type: obj.entry_type || "observed",
            pair: obj.pair || "en>zh",
            domain: obj.domain || "general",
            taxonomy_code: obj.taxonomy_code || "",
            source_text: String(obj.source_text || ""),
            translated_text: String(obj.translated_text || ""),
            corrected_text: String(obj.corrected_text || ""),
            explanation: String(obj.explanation || ""),
            prevention: String(obj.prevention || ""),
            model_reported: String(obj.model_reported || "未披露"),
            source_title: filename,
          });
        } catch {
          errors.push(`第 ${idx + 1} 行 JSON 解析失败`);
        }
      });
    } else if (lower.endsWith(".tsv") || lower.endsWith(".csv")) {
      const sep = lower.endsWith(".tsv") ? "\t" : ",";
      const lines = text.split(/\r?\n/).filter((l) => l.trim());
      if (lines.length < 2) {
        errors.push("文件缺少表头或数据行。");
      } else {
        const headers = lines[0].split(sep).map((h) => h.trim().replace(/^"|"$/g, "").toLowerCase());
        for (let i = 1; i < lines.length; i++) {
          const cols = lines[i].split(sep).map((c) => c.trim().replace(/^"|"$/g, ""));
          const row = Object.fromEntries(headers.map((h, idx) => [h, cols[idx] || ""]));
          const src = row.source_text || row.source || row.src || "";
          const tgt = row.translated_text || row.target || row.mt || row.translation || "";
          if (!src && !tgt) {
            errors.push(`第 ${i + 1} 行缺少原文与译文`);
            continue;
          }
          parsedItems.push({
            entry_type: "reported",
            pair: row.pair || "en>zh",
            domain: row.domain || "general",
            taxonomy_code: row.taxonomy_code || "",
            source_text: src,
            translated_text: tgt,
            corrected_text: row.corrected_text || row.reference || row.ref || "",
            explanation: row.explanation || row.note || "",
            prevention: row.prevention || "",
            model_reported: row.model_reported || row.system || "未披露",
            source_title: filename,
          });
        }
      }
    } else {
      errors.push("当前轻量预览支持 UTF-8 .csv / .tsv / .jsonl 导入；请将 .xlsx 另存为 UTF-8 CSV/TSV 后导入。");
    }

    const previewId = uid();
    this.pendingImports.set(previewId, {
      preview_id: previewId,
      filename,
      items: parsedItems,
      created: isoNow(),
    });

    const pairs: Record<string, number> = {};
    const entryTypes: Record<string, number> = {};
    for (const it of parsedItems) {
      const p = it.pair || "unknown>unknown";
      pairs[p] = (pairs[p] || 0) + 1;
      const t = it.entry_type || "reported";
      entryTypes[t] = (entryTypes[t] || 0) + 1;
    }

    return {
      preview_id: previewId,
      can_commit: parsedItems.length > 0,
      summary: {
        file: filename,
        rows: parsedItems.length + errors.length,
        valid: parsedItems.length,
        invalid: errors.length,
        duplicates: 0,
        unmapped: parsedItems.filter((i) => !i.taxonomy_code).length,
        entry_types: entryTypes,
        pairs,
        sheets: [filename],
      },
      errors,
      samples: parsedItems.slice(0, 8),
    };
  }

  commitImport(previewId: string) {
    const pending = this.pendingImports.get(previewId);
    if (!pending) throw new HttpError(404, "导入预览已失效或不存在，请重新预览。");
    this.pendingImports.delete(previewId);

    let inserted = 0;
    let merged = 0;
    for (const raw of pending.items) {
      const res = this.addObserved({
        pair: raw.pair || "en>zh",
        domain: raw.domain || "general",
        taxonomy_code: raw.taxonomy_code || "",
        source_text: raw.source_text || "",
        translated_text: raw.translated_text || "",
        corrected_text: raw.corrected_text || "",
        explanation: raw.explanation || "",
        prevention: raw.prevention || "",
        model_reported: raw.model_reported || "未披露",
        source_title: pending.filename,
      });
      if (res.inserted) inserted++;
      else merged++;
    }
    return { inserted, merged };
  }
}
