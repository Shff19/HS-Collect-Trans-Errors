/**
 * Model-driven quick web-search collection engine.
 *
 * Uses the server-side `@google/genai` Interactions API with built-in `google_search`
 * grounding (`gemini-helium` by default) — or a user-configured extraction model —
 * to autonomously discover high-value real translation error cases across the web
 * and stop automatically upon reaching the user's target count or duration limit.
 */
import { GoogleGenAI } from "@google/genai";
import { CONTENT_TYPES, ERROR_TYPES, ORIGINS, SEVERITIES } from "./constants";
import {
  canonicalizeUrl,
  detectLanguage,
  discoverFromProvider,
  ExtractedCaseDraft,
  extractAttributionSuggestion,
  extractSurroundingContext,
  inferContentType,
  inferErrorDetails,
  parseAndCheckUrlSyntax,
} from "./collector";
import { isGroundedInText, normalized } from "./rulesEngine";

export type QuickStopMode = "cases" | "duration" | "either";

export interface QuickCollectConfig {
  stop_mode: QuickStopMode;
  max_cases: number;
  max_duration_seconds: number;
  topic: string;
}

export interface ActiveQuickModelInfo {
  provider: "gemini" | "openai_compat";
  model: string;
  label: string;
  ready: boolean;
  base_url?: string;
}

export interface GroundedCitation {
  url: string;
  title: string;
}

export interface ModelDiscoveredCase {
  draft: ExtractedCaseDraft;
  source_url: string;
  source_title: string;
  published_date: string;
}

export interface QuickSearchRoundResult {
  cases: ModelDiscoveredCase[];
  citations: GroundedCitation[];
  angleLabel: string;
  modelUsed: string;
  error?: string;
}

export const DEFAULT_GEMINI_QUICK_MODEL = "gemini-helium";
export const MAX_QUICK_ROUNDS = 12;

export const EXPLORATION_ANGLES: Array<{ id: string; label: string; promptFocus: string; fallbackQuery: string }> = [
  {
    id: "software_i18n",
    label: "软件国际化与占位符 / UI 错译",
    promptFocus:
      "real software localization / i18n mistranslation bugs from GitHub issues, open-source PRs, or release postmortems (e.g. translated placeholders like {{var}}/%s, misleading UI buttons, broken CLI terms in en->zh, en->ja, en->de, etc.)",
    fallbackQuery: "mistranslation i18n placeholder",
  },
  {
    id: "llm_failures",
    label: "大模型 / AI 翻译幻觉、否定反转与指令泄漏",
    promptFocus:
      "real documented LLM or AI translation errors (such as GPT, Claude, DeepSeek, Gemini, or NMT engines producing negation reversals, hallucinations, dialogue/instruction leakage, over-refusals, or severe semantic drift) reported in technical blogs, benchmarks, WMT/MQM analyses, or developer discussions",
    fallbackQuery: "LLM translation error hallucination",
  },
  {
    id: "high_risk_domain",
    label: "医疗、法律与金融高风险数值 / 术语错译",
    promptFocus:
      "real documented high-risk mistranslation cases in medical instructions, clinical leaflets, legal contracts/regulations, or financial/numeric reporting where numbers, dosages, units, negation, or legal terms were mistranslated",
    fallbackQuery: "medical legal translation error dosage",
  },
  {
    id: "game_media",
    label: "游戏本地化、字幕与文化习语误译",
    promptFocus:
      "real documented video game localization, movie/anime subtitle, or idiom/cultural mistranslation cases with exact original sentence, faulty translation, and corrected version (such as ja->zh, en->zh, ja->en, ko->en)",
    fallbackQuery: "game localization mistranslation example",
  },
  {
    id: "official_public",
    label: "新闻媒体、官方公告与经典公开错译案例",
    promptFocus:
      "notable real-world public mistranslations documented by language portals, journalism corrections, translation journals, or academic studies with exact original text, wrong translation, correction, and explanation",
    fallbackQuery: "famous translation error bilingual example",
  },
  {
    id: "technical_docs",
    label: "技术文档、API 手册与专有名词误译",
    promptFocus:
      "real technical documentation, API reference, cloud/DevOps or developer manual mistranslations where technical terms (e.g. commit, branch, token, thread, socket, latency) or code blocks were mistranslated",
    fallbackQuery: "documentation translation error terminology",
  },
];

export function validateQuickCollectConfig(raw: Record<string, unknown>): QuickCollectConfig {
  const rawMode = String(raw.stop_mode || "either").trim().toLowerCase();
  const stop_mode: QuickStopMode =
    rawMode === "cases" || rawMode === "duration" || rawMode === "either" ? rawMode : "either";

  const hasCases = raw.max_cases !== undefined && raw.max_cases !== null && String(raw.max_cases).trim() !== "";
  const requestedCases = hasCases ? Number(raw.max_cases) : NaN;
  const hasSeconds =
    raw.max_duration_seconds !== undefined &&
    raw.max_duration_seconds !== null &&
    String(raw.max_duration_seconds).trim() !== "";
  const hasMinutes =
    raw.max_duration_minutes !== undefined &&
    raw.max_duration_minutes !== null &&
    String(raw.max_duration_minutes).trim() !== "";
  const requestedSeconds = hasSeconds
    ? Number(raw.max_duration_seconds)
    : hasMinutes
      ? Math.round(Number(raw.max_duration_minutes) * 60)
      : NaN;

  const max_cases =
    stop_mode === "duration"
      ? Math.max(1, Math.min(100, Number.isFinite(requestedCases) && requestedCases > 0 ? Math.round(requestedCases) : 50))
      : Math.max(1, Math.min(100, Number.isFinite(requestedCases) && requestedCases > 0 ? Math.round(requestedCases) : 5));

  const max_duration_seconds =
    stop_mode === "cases"
      ? Math.max(30, Math.min(1800, Number.isFinite(requestedSeconds) && requestedSeconds > 0 ? Math.round(requestedSeconds) : 600))
      : Math.max(15, Math.min(1800, Number.isFinite(requestedSeconds) && requestedSeconds > 0 ? Math.round(requestedSeconds) : 120));

  const topic = String(raw.topic || "").trim().slice(0, 120);

  return { stop_mode, max_cases, max_duration_seconds, topic };
}

export function checkQuickStopCondition(
  config: QuickCollectConfig,
  elapsedMs: number,
  collectedCases: number,
  roundsDone: number,
  maxRounds = MAX_QUICK_ROUNDS,
): { shouldStop: boolean; reason: string } {
  const elapsedSec = Math.round(elapsedMs / 1000);
  if ((config.stop_mode === "cases" || config.stop_mode === "either") && collectedCases >= config.max_cases) {
    return {
      shouldStop: true,
      reason: `已达到目标采集数量（${collectedCases} / ${config.max_cases} 条），自动终止本次快速采集。`,
    };
  }
  if ((config.stop_mode === "duration" || config.stop_mode === "either") && elapsedMs >= config.max_duration_seconds * 1000) {
    return {
      shouldStop: true,
      reason: `已达到设定的最长运行时间（${elapsedSec} 秒 / 上限 ${config.max_duration_seconds} 秒），自动终止本次快速采集。`,
    };
  }
  if (config.stop_mode === "cases" && elapsedMs >= config.max_duration_seconds * 1000) {
    return {
      shouldStop: true,
      reason: `已达到单次任务安全时长上限（${config.max_duration_seconds} 秒），自动结束并保留已采集案例。`,
    };
  }
  if (config.stop_mode === "duration" && collectedCases >= config.max_cases) {
    return {
      shouldStop: true,
      reason: `已达到单次任务安全数量上限（${config.max_cases} 条），自动结束并保留已采集案例。`,
    };
  }
  if (roundsDone >= maxRounds) {
    return {
      shouldStop: true,
      reason: `已完成全部 ${maxRounds} 轮全网探索，自动结束本次快速采集。`,
    };
  }
  return { shouldStop: false, reason: "" };
}

export function resolveActiveQuickModel(settings: {
  base_url: string;
  model: string;
  key_env: string;
  secret: string;
}): ActiveQuickModelInfo {
  const customModel = String(settings.model || "").trim();
  const customKey = String(
    settings.secret || (settings.key_env ? process.env[settings.key_env] : "") || "",
  ).trim();
  const geminiKey = String(
    process.env.GEMINI_API_KEY || process.env.GOOGLE_API_KEY || process.env.API_KEY || "",
  ).trim();

  // A compatible gateway may serve Gemini too. Never forward a gateway
  // credential to the native SDK just because of the model name.
  if (customModel && /^gemini-/i.test(customModel) &&
      /^https:\/\/generativelanguage\.googleapis\.com(?:\/|$)/i.test(settings.base_url)) {
    return {
      provider: "gemini",
      model: customModel,
      label: `${customModel}（联网全网搜索）`,
      ready: Boolean(customKey || geminiKey),
    };
  }

  if (customModel) {
    return {
      provider: "openai_compat",
      model: customModel,
      label: `${customModel}（已配置提取模型 + 公开检索）`,
      ready: Boolean(customKey && settings.base_url),
      base_url: settings.base_url,
    };
  }

  // Default: built-in Gemini model with live Google Search grounding
  return {
    provider: "gemini",
    model: DEFAULT_GEMINI_QUICK_MODEL,
    label: `${DEFAULT_GEMINI_QUICK_MODEL}（内置模型 · 联网全网搜索）`,
    ready: Boolean(geminiKey),
  };
}

export function extractCitationsFromSteps(steps: unknown[] | undefined): GroundedCitation[] {
  const byUrl = new Map<string, GroundedCitation>();
  if (!Array.isArray(steps)) return [];

  for (const step of steps) {
    if (!step || typeof step !== "object") continue;
    const s = step as {
      type?: string;
      content?: Array<{ type?: string; annotations?: Array<{ type?: string; url?: string; title?: string }> }>;
      result?: Array<{ url?: string; title?: string }>;
    };

    if (s.type === "model_output" && Array.isArray(s.content)) {
      for (const block of s.content) {
        if (block?.type === "text" && Array.isArray(block.annotations)) {
          for (const ann of block.annotations) {
            if (ann?.type === "url_citation" && ann.url) {
              const check = parseAndCheckUrlSyntax(ann.url);
              if (check.ok) {
                const canon = canonicalizeUrl(ann.url);
                if (!byUrl.has(canon)) {
                  byUrl.set(canon, { url: canon, title: String(ann.title || canon).trim().slice(0, 200) });
                }
              }
            }
          }
        }
      }
    } else if (s.type === "google_search_result" && Array.isArray(s.result)) {
      for (const res of s.result) {
        if (res?.url) {
          const check = parseAndCheckUrlSyntax(res.url);
          if (check.ok) {
            const canon = canonicalizeUrl(res.url);
            if (!byUrl.has(canon)) {
              byUrl.set(canon, { url: canon, title: String(res.title || canon).trim().slice(0, 200) });
            }
          }
        }
      }
    }
  }
  return [...byUrl.values()];
}

export function parseModelCasesJson(rawText: string): Array<Record<string, unknown>> {
  const trimmed = String(rawText || "").trim();
  if (!trimmed) return [];

  const candidates: string[] = [];
  const fenced = trimmed.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fenced?.[1]) candidates.push(fenced[1].trim());
  candidates.push(trimmed);

  // Extract outermost JSON array or object if wrapped in prose
  const firstBracket = trimmed.indexOf("[");
  const lastBracket = trimmed.lastIndexOf("]");
  if (firstBracket >= 0 && lastBracket > firstBracket) {
    candidates.push(trimmed.slice(firstBracket, lastBracket + 1));
  }
  const firstBrace = trimmed.indexOf("{");
  const lastBrace = trimmed.lastIndexOf("}");
  if (firstBrace >= 0 && lastBrace > firstBrace) {
    candidates.push(trimmed.slice(firstBrace, lastBrace + 1));
  }

  for (const snippet of candidates) {
    try {
      const parsed = JSON.parse(snippet);
      if (Array.isArray(parsed)) {
        return parsed.filter((x): x is Record<string, unknown> => Boolean(x && typeof x === "object"));
      }
      if (parsed && typeof parsed === "object") {
        const obj = parsed as Record<string, unknown>;
        const arr = obj.cases || obj.items || obj.results;
        if (Array.isArray(arr)) {
          return arr.filter((x): x is Record<string, unknown> => Boolean(x && typeof x === "object"));
        }
      }
    } catch {
      // Try next extraction candidate
    }
  }
  return [];
}

function normalizeModelDate(val: unknown): string {
  const s = String(val || "").trim();
  const m = s.match(/(\d{4}-\d{2}-\d{2})/);
  return m ? m[1] : "";
}

export function normalizeModelCaseCandidate(
  raw: Record<string, unknown>,
  citations: GroundedCitation[],
  fallbackCitationIdx: number,
): ModelDiscoveredCase | null {
  const sourceText = String(raw.source_text || "").trim();
  const translatedText = String(raw.translated_text || "").trim();
  const correctedText = String(raw.corrected_text || "").trim();

  if (sourceText.length < 2 || translatedText.length < 2) return null;
  if (sourceText.length > 600 || translatedText.length > 600) return null;
  if (normalized(sourceText).toLowerCase() === normalized(translatedText).toLowerCase()) return null;

  // Match a verified public HTTP(S) URL from candidate or grounded search citations
  let sourceUrl = "";
  let sourceTitle = String(raw.source_title || "").trim().slice(0, 200);
  const rawUrl = String(raw.source_url || "").trim();

  if (rawUrl) {
    const check = parseAndCheckUrlSyntax(rawUrl);
    if (check.ok) sourceUrl = canonicalizeUrl(rawUrl);
  }
  if (!sourceUrl && citations.length > 0) {
    const picked = citations[fallbackCitationIdx % citations.length];
    sourceUrl = picked.url;
    if (!sourceTitle) sourceTitle = picked.title;
  }
  if (!sourceUrl) return null; // Never accept cases without a real public source URL
  if (!sourceTitle) sourceTitle = sourceUrl;

  const rawSrcLang = String(raw.source_lang || "").trim();
  const rawTgtLang = String(raw.target_lang || "").trim();
  const sourceLang = rawSrcLang && rawSrcLang !== "unknown" ? rawSrcLang.slice(0, 20) : detectLanguage(sourceText);
  const targetLang = rawTgtLang && rawTgtLang !== "unknown" ? rawTgtLang.slice(0, 20) : detectLanguage(translatedText);

  const rawContentType = String(raw.content_type || "").trim();
  const contentType = Object.hasOwn(CONTENT_TYPES, rawContentType)
    ? rawContentType
    : inferContentType(`${sourceTitle} ${String(raw.context || "")} ${sourceText}`, sourceTitle, sourceUrl);

  const inferred = inferErrorDetails(sourceText, translatedText, correctedText, String(raw.error_analysis || "").trim());
  const rawErrorType = String(raw.error_type || "").trim();
  const errorType = Object.hasOwn(ERROR_TYPES, rawErrorType) ? rawErrorType : inferred.error_type;

  const rawSeverity = String(raw.severity || "").trim();
  const severity = Object.hasOwn(SEVERITIES, rawSeverity) ? rawSeverity : inferred.severity;

  const rawSpans = Array.isArray(raw.error_spans)
    ? raw.error_spans.map((s) => String(s || "").trim()).filter(Boolean).slice(0, 5)
    : [];
  const errorSpans = rawSpans.length > 0 ? rawSpans : inferred.error_spans;

  const evidenceQuote = String(raw.evidence_quote || "").trim().slice(0, 500) ||
    `${sourceText} -> ${translatedText}`;
  const analysisText = String(raw.error_analysis || "").trim().slice(0, 800) || inferred.analysis;
  const preventionText = String(raw.prevention || "").trim().slice(0, 600) || inferred.prevention;
  const contextText = String(raw.context || "").trim().slice(0, 240) || sourceTitle.slice(0, 120);

  // Hard rule: never auto-confirm attribution; keep in read-only suggested_* fields
  const rawOrigin = String(raw.suggested_origin || raw.translation_origin || "").trim();
  const suggestedOrigin = Object.hasOwn(ORIGINS, rawOrigin) && rawOrigin !== "unknown" ? rawOrigin : "";
  const suggestedTool = String(raw.suggested_tool_name || raw.tool_name || "").trim().slice(0, 100);
  const suggestedModel = String(raw.suggested_model_name || raw.model_name || "").trim().slice(0, 100);
  const attributionQuote = String(raw.attribution_quote || "").trim().slice(0, 320);

  const warnings: string[] = [];
  if (suggestedOrigin || suggestedTool || suggestedModel) {
    warnings.push("模型标注了只读归属建议，请对照原链接确认后再决定是否采纳。");
  }

  return {
    source_url: sourceUrl,
    source_title: sourceTitle,
    published_date: normalizeModelDate(raw.published_date),
    draft: {
      source_text: sourceText,
      translated_text: translatedText,
      corrected_text: correctedText,
      evidence_quote: evidenceQuote,
      analysis_quote: "",
      error_analysis: analysisText,
      prevention: preventionText,
      source_lang: sourceLang,
      target_lang: targetLang,
      content_type: contentType,
      error_type: errorType,
      severity,
      error_spans: errorSpans,
      context: contextText,
      prev_context: String(raw.prev_context || "").trim().slice(0, 240),
      next_context: String(raw.next_context || "").trim().slice(0, 240),
      suggested_origin: suggestedOrigin,
      suggested_tool_name: suggestedTool,
      suggested_model_name: suggestedModel,
      attribution_quote: attributionQuote,
      warnings,
    },
  };
}

/**
 * Build a grounded search-excerpt snapshot when a remote site cannot be directly fetched
 * (e.g. robots disallow, 403 anti-bot, or dynamic JS SPA) while remaining strictly transparent.
 */
export function buildGroundedExcerptArticleText(item: ModelDiscoveredCase): string {
  const lines = [
    "[联网检索摘录 · 来自当前模型联网检索引用，人工复核前请点击来源链接核对完整正文]",
    `标题：${item.source_title}`,
    `来源：${item.source_url}`,
  ];
  if (item.published_date) lines.push(`日期：${item.published_date}`);
  lines.push("");
  lines.push(`原文：${item.draft.source_text}`);
  lines.push(`错误译文：${item.draft.translated_text}`);
  if (item.draft.corrected_text) lines.push(`参考正译：${item.draft.corrected_text}`);
  lines.push(`证据摘录：${item.draft.evidence_quote}`);
  if (item.draft.attribution_quote) lines.push(`归属线索：${item.draft.attribution_quote}`);
  if (item.draft.context) lines.push(`语境说明：${item.draft.context}`);
  return lines.join("\n");
}

function buildQuickSearchPrompt(
  angle: { label: string; promptFocus: string },
  topic: string,
  batchSize: number,
  existingSources: string[],
): { system: string; input: string } {
  const system = [
    "You are a senior translation quality assurance (LQA/MQM) researcher collecting high-value, real-world documented bilingual translation error cases from public web sources.",
    "Use Google Search to find genuine published reports, GitHub localization issues, technical postmortems, WMT/MQM papers, or authoritative articles containing concrete translation mistakes.",
    "STRICT HONESTY RULES:",
    "1. NEVER invent or fabricate translation errors or URLs. Every case MUST come from a real page found in search results.",
    "2. Provide exact original source_text, actual faulty translated_text, corrected_text, clear Chinese error_analysis & prevention, and an exact evidence_quote from the source.",
    "3. If the source does not explicitly state whether the error was made by human/MT/AI or a specific model/tool, leave suggested_origin, suggested_tool_name, and suggested_model_name as empty strings.",
    "4. Output ONLY a JSON array inside a ```json ... ``` code block matching the requested fields.",
  ].join("\n");

  const avoidSnippet = existingSources.length
    ? `\nAvoid duplicating these already-collected source snippets:\n- ${existingSources.slice(0, 12).join("\n- ")}`
    : "";

  const topicLine = topic
    ? `User focus preference: "${topic}". Combine this preference with the search angle below.`
    : "No narrow restriction was given; prioritize high-value, representative bilingual errors (especially involving zh-CN, en, ja, etc., with clear impact on software/AI/medical/legal/localization QA).";

  const input = [
    `Search the web for ${batchSize} distinct, high-value, real documented translation error cases.`,
    `Search angle: ${angle.label} — ${angle.promptFocus}.`,
    topicLine,
    avoidSnippet,
    "",
    "Return ONLY a ```json [...] ``` array where each object has these exact keys:",
    "{",
    '  "source_text": "exact original text",',
    '  "translated_text": "exact faulty translation",',
    '  "corrected_text": "proper corrected translation",',
    '  "source_lang": "BCP-47 code e.g. en, ja, zh-CN",',
    '  "target_lang": "BCP-47 code e.g. zh-CN, en",',
    '  "content_type": "one of: software, technical, medical, legal, finance, game, subtitle, news, ecommerce, sign, literature, marketing, official, research, other",',
    '  "error_type": "one of: mistranslation, terminology, omission, addition, negation, numbers, formatting, literal, cultural, grammar, consistency, register, other",',
    '  "severity": "one of: critical, major, minor",',
    '  "error_spans": ["specific wrong phrase(s) in translated_text"],',
    '  "error_analysis": "concise Chinese root-cause analysis",',
    '  "prevention": "actionable Chinese QA/prompt/rule prevention advice",',
    '  "evidence_quote": "verbatim quote or factual excerpt from the source explaining the error",',
    '  "context": "brief Chinese context of where the text appeared",',
    '  "source_url": "actual public http(s) URL from your Google Search results",',
    '  "source_title": "title of the source page",',
    '  "published_date": "YYYY-MM-DD if known else empty string",',
    '  "suggested_origin": "ai | mt | human | mixed | empty string if undisclosed",',
    '  "suggested_tool_name": "tool name if explicitly stated else empty string",',
    '  "suggested_model_name": "model name if explicitly stated else empty string",',
    '  "attribution_quote": "quote stating the tool/model if disclosed else empty string"',
    "}",
  ].join("\n");

  return { system, input };
}

/** Execute one Gemini Google-Search-grounded discovery & extraction round. */
export async function runGeminiQuickSearchRound(options: {
  model: string;
  apiKey: string;
  roundIndex: number;
  topic: string;
  targetBatch: number;
  existingSnippets: string[];
  signal?: AbortSignal;
}): Promise<QuickSearchRoundResult> {
  const angle = EXPLORATION_ANGLES[options.roundIndex % EXPLORATION_ANGLES.length];
  const { system, input } = buildQuickSearchPrompt(
    angle,
    options.topic,
    Math.max(2, Math.min(6, options.targetBatch)),
    options.existingSnippets,
  );

  const ai = new GoogleGenAI({
    apiKey: options.apiKey,
    httpOptions: { headers: { "User-Agent": "aistudio-build" } },
  });

  try {
    const interaction = await ai.interactions.create(
      {
        model: options.model,
        input,
        system_instruction: system,
        tools: [{ type: "google_search" }],
        store: false,
      },
      options.signal ? { signal: options.signal } : undefined,
    );

    const citations = extractCitationsFromSteps(interaction.steps as unknown[] | undefined);
    const rawCases = parseModelCasesJson(interaction.output_text ?? "");
    const normalizedCases: ModelDiscoveredCase[] = [];

    rawCases.forEach((raw, idx) => {
      const item = normalizeModelCaseCandidate(raw, citations, idx);
      if (item) normalizedCases.push(item);
    });

    return {
      cases: normalizedCases,
      citations,
      angleLabel: angle.label,
      modelUsed: options.model,
    };
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    let friendly = `模型联网搜索调用失败：${msg.slice(0, 220)}`;
    if (/PERMISSION_DENIED|API_KEY_INVALID|403|401/i.test(msg)) {
      friendly = "当前模型 API 密钥无效或无权限，请在 Settings > Secrets 中检查 GEMINI_API_KEY 配置。";
    } else if (/RESOURCE_EXHAUSTED|429/i.test(msg)) {
      friendly = "模型接口触发配额限制（429），已停止继续调用并保留已采集结果。";
    } else if (err instanceof Error && err.name === "AbortError") {
      friendly = "已按取消请求中断当前模型调用。";
    }
    return {
      cases: [],
      citations: [],
      angleLabel: angle.label,
      modelUsed: options.model,
      error: friendly,
    };
  }
}

/**
 * Fallback round when user explicitly configured an OpenAI-compatible model in `提取模型`:
 * discovers public GitHub / StackExchange / arXiv texts and asks that model to extract grounded cases.
 */
export async function runOpenAiCompatQuickRound(options: {
  baseUrl: string;
  model: string;
  apiKey: string;
  roundIndex: number;
  topic: string;
  targetBatch: number;
  signal?: AbortSignal;
}): Promise<QuickSearchRoundResult> {
  const angle = EXPLORATION_ANGLES[options.roundIndex % EXPLORATION_ANGLES.length];
  const query = options.topic ? `${options.topic} mistranslation` : angle.fallbackQuery;
  const provider = options.roundIndex % 3 === 0 ? "github_issues" : options.roundIndex % 3 === 1 ? "stackexchange" : "arxiv_api";

  const discovered = await discoverFromProvider(provider, [query], "en-US", 6, options.signal);
  const docsWithBody = discovered.candidates.filter((c) => c.inline_text && c.inline_text.length >= 60).slice(0, 3);
  const citations: GroundedCitation[] = docsWithBody.map((d) => ({ url: d.url, title: d.title }));

  if (!docsWithBody.length) {
    return {
      cases: [],
      citations,
      angleLabel: angle.label,
      modelUsed: options.model,
      error: discovered.errors[0]?.message,
    };
  }

  // Validate base URL (HTTPS or localhost HTTP only)
  const endpoint = `${options.baseUrl.replace(/\/+$/, "")}/chat/completions`;
  try {
    const parsed = new URL(endpoint);
    const isLocal = ["localhost", "127.0.0.1", "::1"].includes(parsed.hostname);
    if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && isLocal)) {
      return {
        cases: [],
        citations,
        angleLabel: angle.label,
        modelUsed: options.model,
        error: "自定义模型地址需为 HTTPS 或本机 HTTP 服务。",
      };
    }
  } catch {
    return { cases: [], citations, angleLabel: angle.label, modelUsed: options.model, error: "自定义模型地址无效。" };
  }

  const corpus = docsWithBody
    .map((d, i) => `### Document ${i + 1}\nURL: ${d.url}\nTitle: ${d.title}\nDate: ${d.published_date}\nBody:\n${(d.inline_text || "").slice(0, 3500)}`)
    .join("\n\n");

  const { system, input } = buildQuickSearchPrompt(angle, options.topic, options.targetBatch, []);

  try {
    const res = await fetch(endpoint, {
      method: "POST",
      redirect: "error",
      signal: options.signal,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${options.apiKey}`,
      },
      body: JSON.stringify({
        model: options.model,
        messages: [
          { role: "system", content: system },
          { role: "user", content: `${input}\n\nExtract strictly from these fetched public documents:\n\n${corpus}` },
        ],
      }),
    });
    if (!res.ok) {
      return {
        cases: [],
        citations,
        angleLabel: angle.label,
        modelUsed: options.model,
        error: `自定义模型请求返回 HTTP ${res.status}`,
      };
    }
    const payload = (await res.json()) as { choices?: Array<{ message?: { content?: string } }> };
    const text = payload.choices?.[0]?.message?.content || "";
    const rawCases = parseModelCasesJson(text);
    const normalizedCases: ModelDiscoveredCase[] = [];

    rawCases.forEach((raw, idx) => {
      const item = normalizeModelCaseCandidate(raw, citations, idx);
      if (!item) return;
      const matchingDoc = docsWithBody.find((d) => canonicalizeUrl(d.url) === canonicalizeUrl(item.source_url));
      if (matchingDoc?.inline_text) {
        // Verify grounding against the fetched body when matched
        if (isGroundedInText(item.draft.source_text, matchingDoc.inline_text)) {
          const ctx = extractSurroundingContext(matchingDoc.inline_text, item.draft.source_text);
          if (!item.draft.prev_context) item.draft.prev_context = ctx.prev_context;
          if (!item.draft.next_context) item.draft.next_context = ctx.next_context;
          const attr = extractAttributionSuggestion(matchingDoc.inline_text);
          if (!item.draft.suggested_model_name && attr.suggested_model_name) {
            item.draft.suggested_model_name = attr.suggested_model_name;
            item.draft.suggested_origin = attr.suggested_origin;
            item.draft.attribution_quote = attr.attribution_quote;
          }
        }
      }
      normalizedCases.push(item);
    });

    return {
      cases: normalizedCases,
      citations,
      angleLabel: angle.label,
      modelUsed: options.model,
    };
  } catch (err) {
    return {
      cases: [],
      citations,
      angleLabel: angle.label,
      modelUsed: options.model,
      error: `自定义模型调用失败：${err instanceof Error ? err.message : "网络错误"}`,
    };
  }
}
