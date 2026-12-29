/**
 * SSRF-safe public web/API collector, rule-based bilingual extractor,
 * supplementary metadata enricher, and 3-gram approximate duplicate clusterer.
 *
 * Hard rules enforced:
 * 1. Only public HTTP(S) URLs on standard ports; redirects re-validated per hop;
 *    private/loopback/link-local/metadata IP ranges strictly blocked.
 * 2. Respects robots.txt for web pages; bounded timeouts and body sizes.
 * 3. Every extracted case must have source_text, translated_text, and evidence_quote
 *    strictly locatable in the fetched article body (snippets never replace body evidence).
 * 4. Undisclosed attribution stays "unknown"; detected tool/model mentions are emitted
 *    strictly as read-only suggestions (suggested_*) with a grounded attribution_quote.
 */
import dns from "node:dns/promises";
import net from "node:net";
import { evaluateDetector, isGroundedInText, normalized } from "./rulesEngine";

const MAX_REDIRECTS = 5;
const MAX_BODY_BYTES = 1_500_000; // 1.5 MiB hard read cap
const MAX_ROBOTS_BYTES = 131_072; // 128 KiB cap for robots.txt
const DEFAULT_TIMEOUT_MS = 10_000;
const USER_AGENT = "TranslationErrorsCollector/1.4 (+https://github.com/public-research-bot)";

export interface DiscoveredCandidate {
  url: string;
  title: string;
  published_date: string;
  date_basis: string;
  snippet: string;
  inline_text?: string; // Used when a public API (e.g. GitHub Issues / StackExchange / arXiv) returns full body directly
  provider: string;
  score: number;
  priority?: boolean;
}

export interface FetchedDocument {
  url: string;
  finalUrl: string;
  title: string;
  published_date: string;
  date_basis: string;
  text: string;
  contentType: string;
  statusCode: number;
}

export interface ExtractedCaseDraft {
  source_text: string;
  translated_text: string;
  corrected_text: string;
  evidence_quote: string;
  analysis_quote: string;
  error_analysis: string;
  prevention: string;
  source_lang: string;
  target_lang: string;
  content_type: string;
  error_type: string;
  severity: string;
  error_spans: string[];
  context: string;
  prev_context: string;
  next_context: string;
  suggested_origin: string;
  suggested_tool_name: string;
  suggested_model_name: string;
  attribution_quote: string;
  warnings: string[];
}

export interface SimilarGroupItem {
  id: string;
  pair: string;
  source_text: string;
  translated_text: string;
}

export interface SimilarGroupAssignment {
  similar_group_id: string;
  similar_count: number;
}

// --- 1. SSRF & Public URL Validation ---

function ipv4ToInt(ip: string): number | null {
  const parts = ip.split(".");
  if (parts.length !== 4) return null;
  let val = 0;
  for (const part of parts) {
    if (!/^\d+$/.test(part)) return null;
    const n = Number(part);
    if (n < 0 || n > 255) return null;
    val = (val << 8) | n;
  }
  return val >>> 0;
}

export function isPrivateIp(ipRaw: string): boolean {
  const ip = ipRaw.trim().toLowerCase().replace(/^\[|\]$/g, "");
  if (!ip) return true;

  // IPv4-mapped IPv6 addresses like ::ffff:127.0.0.1 or ::ffff:7f00:1
  if (ip.startsWith("::ffff:")) {
    const tail = ip.slice(7);
    if (tail.includes(".")) return isPrivateIp(tail);
    const hexParts = tail.split(":");
    if (hexParts.length === 2) {
      const hi = parseInt(hexParts[0], 16);
      const lo = parseInt(hexParts[1], 16);
      if (!Number.isNaN(hi) && !Number.isNaN(lo)) {
        const mapped = `${(hi >> 8) & 0xff}.${hi & 0xff}.${(lo >> 8) & 0xff}.${lo & 0xff}`;
        return isPrivateIp(mapped);
      }
    }
    return true;
  }

  const version = net.isIP(ip);
  if (version === 4) {
    const n = ipv4ToInt(ip);
    if (n === null) return true;
    const inRange = (cidrBase: string, prefix: number): boolean => {
      const base = ipv4ToInt(cidrBase);
      if (base === null) return false;
      const mask = prefix === 0 ? 0 : (~0 << (32 - prefix)) >>> 0;
      return (n & mask) === (base & mask);
    };
    return (
      inRange("0.0.0.0", 8) || // Current network
      inRange("10.0.0.0", 8) || // Private RFC 1918
      inRange("100.64.0.0", 10) || // Shared CGNAT RFC 6598
      inRange("127.0.0.0", 8) || // Loopback
      inRange("169.254.0.0", 16) || // Link-local & cloud metadata
      inRange("172.16.0.0", 12) || // Private RFC 1918
      inRange("192.0.0.0", 24) || // IETF protocol assignments
      inRange("192.0.2.0", 24) || // TEST-NET-1
      inRange("192.168.0.0", 16) || // Private RFC 1918
      inRange("198.18.0.0", 15) || // Benchmark testing
      inRange("198.51.100.0", 24) || // TEST-NET-2
      inRange("203.0.113.0", 24) || // TEST-NET-3
      inRange("224.0.0.0", 4) || // Multicast
      inRange("240.0.0.0", 4) // Reserved / Broadcast
    );
  }

  if (version === 6) {
    if (ip === "::" || ip === "::1") return true;
    // Strip zone ID if present (e.g. fe80::1%eth0)
    const noZone = ip.split("%")[0];
    const firstHextet = noZone.split(":")[0] || "";
    const val = parseInt(firstHextet, 16);
    if (Number.isNaN(val)) return true;
    // fc00::/7 (Unique Local), fe80::/10 (Link-Local), ff00::/8 (Multicast), 100::/64 (Discard)
    if ((val & 0xfe00) === 0xfc00) return true;
    if ((val & 0xffc0) === 0xfe80) return true;
    if ((val & 0xff00) === 0xff00) return true;
    if (noZone.startsWith("0100:") || noZone.startsWith("100:")) return true;
    return false;
  }

  return true;
}

const BLOCKED_HOSTNAMES = new Set([
  "localhost",
  "localhost.localdomain",
  "ip6-localhost",
  "ip6-loopback",
  "metadata.google.internal",
  "metadata.goog",
  "instance-data",
]);

export function parseAndCheckUrlSyntax(rawUrl: string): { ok: true; url: URL } | { ok: false; reason: string } {
  const trimmed = String(rawUrl || "").trim();
  if (!trimmed || trimmed.length > 2048) {
    return { ok: false, reason: "网址为空或长度超过限制。" };
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, reason: "网址格式无效。" };
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return { ok: false, reason: "仅允许访问公开 HTTP/HTTPS 地址。" };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, reason: "禁止访问包含认证凭据的网址。" };
  }
  if (parsed.port && parsed.port !== "80" && parsed.port !== "443") {
    return { ok: false, reason: "仅允许访问标准 80 / 443 端口的公开网址。" };
  }
  const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
  if (
    !host ||
    BLOCKED_HOSTNAMES.has(host) ||
    host.endsWith(".localhost") ||
    host.endsWith(".local") ||
    host.endsWith(".internal")
  ) {
    return { ok: false, reason: "禁止访问本机或内网域名。" };
  }
  if (net.isIP(host) && isPrivateIp(host)) {
    return { ok: false, reason: "禁止访问回环、内网或云元数据 IP 地址。" };
  }
  return { ok: true, url: parsed };
}

export async function validatePublicUrl(
  rawUrl: string,
  lookupFn: (host: string) => Promise<Array<{ address: string }>> = (h) => dns.lookup(h, { all: true }),
): Promise<{ ok: true; url: URL } | { ok: false; reason: string }> {
  const syn = parseAndCheckUrlSyntax(rawUrl);
  if (!syn.ok) return syn;

  const host = syn.url.hostname.toLowerCase().replace(/^\[|\]$/g, "");
  if (net.isIP(host)) {
    if (isPrivateIp(host)) return { ok: false, reason: "禁止访问内网或回环 IP 地址。" };
    return syn;
  }

  try {
    const records = await lookupFn(host);
    if (!records || records.length === 0) {
      return { ok: false, reason: "域名无法解析。" };
    }
    for (const rec of records) {
      if (isPrivateIp(rec.address)) {
        return { ok: false, reason: "域名解析到受限的内网或回环地址，已拦截。" };
      }
    }
  } catch {
    return { ok: false, reason: "域名解析失败或目标不可达。" };
  }
  return syn;
}

export function canonicalizeUrl(rawUrl: string): string {
  try {
    const u = new URL(rawUrl.trim());
    u.hash = "";
    const dropParams = ["utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ref"];
    for (const p of dropParams) u.searchParams.delete(p);
    const out = u.toString();
    return out.length > 10 && out.endsWith("/") && u.pathname !== "/" ? out.slice(0, -1) : out;
  } catch {
    return rawUrl.trim();
  }
}

async function readBoundedText(response: Response, maxBytes: number): Promise<string> {
  if (!response.body) {
    const text = await response.text();
    return text.slice(0, maxBytes);
  }
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value) continue;
      if (total + value.byteLength > maxBytes) {
        const remain = Math.max(0, maxBytes - total);
        if (remain > 0) chunks.push(value.subarray(0, remain));
        await reader.cancel();
        break;
      }
      chunks.push(value);
      total += value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  return Buffer.concat(chunks).toString("utf8");
}

export interface SafeFetchResult {
  ok: boolean;
  status: number;
  finalUrl: string;
  contentType: string;
  text: string;
  error?: string;
}

export async function safeFetchText(
  rawUrl: string,
  options: {
    headers?: Record<string, string>;
    timeoutMs?: number;
    maxBytes?: number;
    signal?: AbortSignal;
  } = {},
): Promise<SafeFetchResult> {
  let currentUrl = rawUrl;
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const maxBytes = options.maxBytes ?? MAX_BODY_BYTES;

  for (let hop = 0; hop <= MAX_REDIRECTS; hop++) {
    const check = await validatePublicUrl(currentUrl);
    if (!check.ok) {
      return { ok: false, status: 0, finalUrl: currentUrl, contentType: "", text: "", error: check.reason };
    }

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const onParentAbort = () => controller.abort();
    options.signal?.addEventListener("abort", onParentAbort, { once: true });

    try {
      const res = await fetch(check.url.toString(), {
        method: "GET",
        redirect: "manual",
        signal: controller.signal,
        headers: {
          "User-Agent": USER_AGENT,
          Accept: "text/html,application/xhtml+xml,application/xml,application/json,text/plain;q=0.9,*/*;q=0.5",
          ...(options.headers || {}),
        },
      });

      if ([301, 302, 303, 307, 308].includes(res.status)) {
        const loc = res.headers.get("location");
        if (!loc) {
          return { ok: false, status: res.status, finalUrl: currentUrl, contentType: "", text: "", error: "重定向响应缺少目标地址。" };
        }
        currentUrl = new URL(loc, check.url).toString();
        continue;
      }

      const contentType = res.headers.get("content-type") || "";
      const text = await readBoundedText(res, maxBytes);
      return {
        ok: res.ok,
        status: res.status,
        finalUrl: check.url.toString(),
        contentType,
        text,
        error: res.ok ? undefined : `HTTP ${res.status}`,
      };
    } catch (err) {
      const msg = err instanceof Error && err.name === "AbortError" ? "请求超时或已取消。" : "网络连接失败。";
      return { ok: false, status: 0, finalUrl: currentUrl, contentType: "", text: "", error: msg };
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener("abort", onParentAbort);
    }
  }

  return { ok: false, status: 0, finalUrl: currentUrl, contentType: "", text: "", error: "重定向次数超过安全上限。" };
}

/** Simple robots.txt parser for User-agent: * Disallow rules. */
export function isPathAllowedByRobots(robotsTxt: string, targetPath: string): boolean {
  const lines = robotsTxt.split(/\r?\n/);
  let inStar = false;
  const disallow: string[] = [];
  const allow: string[] = [];

  for (const raw of lines) {
    const line = raw.replace(/#.*$/, "").trim();
    if (!line) continue;
    const colon = line.indexOf(":");
    if (colon < 0) continue;
    const key = line.slice(0, colon).trim().toLowerCase();
    const val = line.slice(colon + 1).trim();
    if (key === "user-agent") {
      inStar = val === "*";
    } else if (inStar && key === "disallow" && val) {
      disallow.push(val);
    } else if (inStar && key === "allow" && val) {
      allow.push(val);
    }
  }

  let longestAllow = -1;
  let longestDisallow = -1;
  for (const rule of allow) {
    if (targetPath.startsWith(rule)) longestAllow = Math.max(longestAllow, rule.length);
  }
  for (const rule of disallow) {
    if (rule === "/") longestDisallow = Math.max(longestDisallow, 1);
    else if (targetPath.startsWith(rule)) longestDisallow = Math.max(longestDisallow, rule.length);
  }
  if (longestDisallow < 0) return true;
  return longestAllow >= longestDisallow;
}

export async function checkRobotsAllowed(
  urlStr: string,
  cache: Map<string, string | null>,
  signal?: AbortSignal,
): Promise<boolean> {
  try {
    const parsed = new URL(urlStr);
    const origin = `${parsed.protocol}//${parsed.host}`;
    let robots = cache.get(origin);
    if (robots === undefined) {
      const res = await safeFetchText(`${origin}/robots.txt`, {
        timeoutMs: 4000,
        maxBytes: MAX_ROBOTS_BYTES,
        signal,
      });
      robots = res.ok ? res.text : null;
      cache.set(origin, robots);
    }
    if (!robots) return true;
    return isPathAllowedByRobots(robots, parsed.pathname + parsed.search);
  } catch {
    return true;
  }
}

// --- 2. HTML, XML & RSS Parsing ---

const ENTITY_MAP: Record<string, string> = {
  "&amp;": "&",
  "&lt;": "<",
  "&gt;": ">",
  "&quot;": '"',
  "&#39;": "'",
  "&apos;": "'",
  "&nbsp;": " ",
  "&mdash;": "—",
  "&ndash;": "–",
  "&hellip;": "…",
};

export function decodeHtmlEntities(input: string): string {
  return input
    .replace(/&(?:amp|lt|gt|quot|#39|apos|nbsp|mdash|ndash|hellip);/gi, (m) => ENTITY_MAP[m.toLowerCase()] ?? m)
    .replace(/&#(\d+);/g, (_, num) => {
      const code = Number(num);
      return code >= 32 && code <= 0x10ffff ? String.fromCodePoint(code) : " ";
    })
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => {
      const code = parseInt(hex, 16);
      return code >= 32 && code <= 0x10ffff ? String.fromCodePoint(code) : " ";
    });
}

export function normalizeDateString(raw: string): string {
  const s = String(raw || "").trim();
  if (!s) return "";
  const isoMatch = s.match(/(\d{4}-\d{2}-\d{2})/);
  if (isoMatch) return isoMatch[1];
  const parsed = Date.parse(s);
  if (!Number.isNaN(parsed)) {
    return new Date(parsed).toISOString().slice(0, 10);
  }
  return "";
}

/** Convert HTML to clean plain text preserving table rows as pipe-delimited lines and extracting title + published_date. */
export function parseHtmlDocument(html: string, fallbackUrl = ""): {
  title: string;
  published_date: string;
  date_basis: string;
  text: string;
} {
  const titleMatch = html.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
  const ogTitle = html.match(/<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)["']/i);
  const title = decodeHtmlEntities((ogTitle?.[1] || titleMatch?.[1] || fallbackUrl).replace(/\s+/g, " ").trim()).slice(0, 300);

  let publishedDate = "";
  let dateBasis = "未知";
  const datePatterns: Array<[RegExp, string]> = [
    [/<meta[^>]+property=["']article:published_time["'][^>]+content=["']([^"']+)["']/i, "正文发布日期"],
    [/<meta[^>]+name=["'](?:pubdate|publishdate|date|dc\.date|citation_publication_date)["'][^>]+content=["']([^"']+)["']/i, "正文发布日期"],
    [/<time[^>]+datetime=["']([^"']+)["']/i, "正文时间标签"],
    [/"datePublished"\s*:\s*"([^"]+)"/i, "结构化发布日期"],
  ];
  for (const [re, basis] of datePatterns) {
    const m = html.match(re);
    if (m?.[1]) {
      const norm = normalizeDateString(m[1]);
      if (norm) {
        publishedDate = norm;
        dateBasis = basis;
        break;
      }
    }
  }

  // Strip non-content sections
  let body = html
    .replace(/<!--[\s\S]*?-->/g, " ")
    .replace(/<(script|style|noscript|svg|iframe|nav|footer)[^>]*>[\s\S]*?<\/\1>/gi, "\n");

  // Preserve HTML tables as Markdown-like pipe rows so table extraction works seamlessly
  body = body.replace(/<tr[^>]*>([\s\S]*?)<\/tr>/gi, (_row, inner: string) => {
    const cells: string[] = [];
    inner.replace(/<(?:td|th)[^>]*>([\s\S]*?)<\/(?:td|th)>/gi, (_c, cellHtml: string) => {
      const clean = decodeHtmlEntities(cellHtml.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim());
      cells.push(clean.replace(/\|/g, "/"));
      return "";
    });
    return cells.length >= 2 ? `\n| ${cells.join(" | ")} |\n` : "\n";
  });

  // Preserve block breaks
  body = body
    .replace(/<\/(?:p|div|li|h[1-6]|blockquote|pre|section|article|dt|dd|br)>/gi, "\n")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<[^>]+>/g, " ");

  const text = decodeHtmlEntities(body)
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((line) => line.replace(/[ \t]+/g, " ").trim())
    .filter(Boolean)
    .join("\n")
    .slice(0, 120_000);

  return { title, published_date: publishedDate, date_basis: dateBasis, text };
}

/** Parse RSS 2.0 or Atom XML feed into DiscoveredCandidate entries. */
export function parseFeedXml(xml: string, provider: string): DiscoveredCandidate[] {
  const out: DiscoveredCandidate[] = [];
  const cleanTag = (block: string, tag: string): string => {
    const m = block.match(new RegExp(`<${tag}[^>]*>(?:<!\\[CDATA\\[([\\s\\S]*?)\\]\\]>|([\\s\\S]*?))<\\/${tag}>`, "i"));
    return decodeHtmlEntities((m?.[1] ?? m?.[2] ?? "").replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim());
  };

  // RSS <item>
  const itemMatches = xml.match(/<item\b[\s\S]*?<\/item>/gi) || [];
  for (const item of itemMatches) {
    const link = cleanTag(item, "link");
    const title = cleanTag(item, "title");
    const desc = cleanTag(item, "description");
    const pubDate = normalizeDateString(cleanTag(item, "pubDate") || cleanTag(item, "dc:date"));
    if (link && /^https?:\/\//i.test(link)) {
      out.push({
        url: canonicalizeUrl(link),
        title: title || link,
        published_date: pubDate,
        date_basis: pubDate ? "订阅发布日期" : "未知",
        snippet: desc.slice(0, 400),
        provider,
        score: 0,
      });
    }
  }

  // Atom <entry> (e.g. arXiv, GitHub Atom feeds)
  if (out.length === 0) {
    const entryMatches = xml.match(/<entry\b[\s\S]*?<\/entry>/gi) || [];
    for (const entry of entryMatches) {
      const hrefMatch =
        entry.match(/<link[^>]+rel=["']alternate["'][^>]+href=["']([^"']+)["']/i) ||
        entry.match(/<link[^>]+href=["']([^"']+)["']/i);
      const idUrl = cleanTag(entry, "id");
      const link = decodeHtmlEntities(hrefMatch?.[1] || (/^https?:\/\//i.test(idUrl) ? idUrl : ""));
      const title = cleanTag(entry, "title");
      const summary = cleanTag(entry, "summary") || cleanTag(entry, "content");
      const pubDate = normalizeDateString(cleanTag(entry, "published") || cleanTag(entry, "updated"));
      if (link && /^https?:\/\//i.test(link)) {
        out.push({
          url: canonicalizeUrl(link),
          title: title || link,
          published_date: pubDate,
          date_basis: pubDate ? "订阅发布日期" : "未知",
          snippet: summary.slice(0, 400),
          inline_text: provider === "arxiv_api" && summary.length >= 80 ? `${title}\n\n${summary}` : undefined,
          provider,
          score: 0,
        });
      }
    }
  }

  return out;
}

// --- 3. Candidate Discovery & Pre-Screening Optimization ---

const STRONG_SIGNALS = [
  /mistranslat/i,
  /translation\s+error/i,
  /wrong\s+translation/i,
  /bad\s+translation/i,
  /incorrect\s+translation/i,
  /placeholder/i,
  /hallucinat/i,
  /误译/,
  /错译/,
  /翻译错误/,
  /漏译/,
  /机翻/,
  /占位符/,
  /术语.*错/,
];

const MEDIUM_SIGNALS = [
  /\bi18n\b/i,
  /\bl10n\b/i,
  /locali[sz]ation/i,
  /\bmqm\b/i,
  /machine\s+translation/i,
  /\bllm\b.*translat/i,
  /translat.*bug/i,
  /本地化/,
  /翻译质量/,
  /译文/,
];

const PAIR_CUE_SIGNALS = [
  /\|\s*(?:source|original|原文|english)\s*\|/i,
  /(?:source|original|原文)\s*[:：]/i,
  /(?:expected|correct(?:ed)?|should\s+be|正确译文|应译为)\s*[:：]/i,
  /(?:translated|current|faulty|actual|错译|误译)\s*[:：]/i,
];

export function scoreCandidateRelevance(text: string): number {
  let score = 0;
  for (const re of STRONG_SIGNALS) if (re.test(text)) score += 3;
  for (const re of MEDIUM_SIGNALS) if (re.test(text)) score += 1.5;
  for (const re of PAIR_CUE_SIGNALS) if (re.test(text)) score += 4;
  return score;
}

export function domainMatches(hostname: string, domainFilter: string): boolean {
  const h = hostname.toLowerCase().replace(/^www\./, "");
  const d = domainFilter.toLowerCase().trim().replace(/^www\./, "");
  if (!d) return false;
  return h === d || h.endsWith(`.${d}`);
}

export function filterAndRankCandidates(
  candidates: DiscoveredCandidate[],
  plan: {
    include_domains?: string[];
    exclude_domains?: string[];
    exclude_keywords?: string[];
    start_date?: string | null;
    end_date?: string | null;
    lookback_days?: number;
    include_unknown_date?: boolean;
  },
): { accepted: DiscoveredCandidate[]; skipped: number } {
  const seen = new Set<string>();
  const accepted: DiscoveredCandidate[] = [];
  let skipped = 0;

  let minDate = plan.start_date || "";
  if (!minDate && plan.lookback_days && plan.lookback_days > 0) {
    minDate = new Date(Date.now() - plan.lookback_days * 86_400_000).toISOString().slice(0, 10);
  }
  const maxDate = plan.end_date || "";

  for (const c of candidates) {
    const canon = canonicalizeUrl(c.url);
    if (seen.has(canon)) {
      skipped++;
      continue;
    }
    seen.add(canon);

    const syn = parseAndCheckUrlSyntax(canon);
    if (!syn.ok) {
      skipped++;
      continue;
    }

    const host = syn.url.hostname.toLowerCase();
    if (!c.priority) {
      if (plan.include_domains?.length && !plan.include_domains.some((d) => domainMatches(host, d))) {
        skipped++;
        continue;
      }
      if (plan.exclude_domains?.length && plan.exclude_domains.some((d) => domainMatches(host, d))) {
        skipped++;
        continue;
      }
      const combined = `${c.title} ${c.snippet} ${c.inline_text || ""}`.toLowerCase();
      if (plan.exclude_keywords?.length && plan.exclude_keywords.some((kw) => kw && combined.includes(kw.toLowerCase()))) {
        skipped++;
        continue;
      }
      if (minDate || maxDate) {
        if (!c.published_date) {
          if (plan.include_unknown_date === false) {
            skipped++;
            continue;
          }
        } else {
          if (minDate && c.published_date < minDate) {
            skipped++;
            continue;
          }
          if (maxDate && c.published_date > maxDate) {
            skipped++;
            continue;
          }
        }
      }
    }

    const relevance = scoreCandidateRelevance(`${c.title}\n${c.snippet}\n${c.inline_text || ""}`);
    accepted.push({ ...c, url: canon, score: relevance + (c.priority ? 100 : 0) });
  }

  accepted.sort((a, b) => b.score - a.score || (b.published_date || "").localeCompare(a.published_date || ""));
  return { accepted, skipped };
}

export async function discoverFromProvider(
  provider: string,
  keywords: string[],
  market = "zh-CN",
  limit = 15,
  signal?: AbortSignal,
): Promise<{ candidates: DiscoveredCandidate[]; errors: Array<{ message: string; url?: string }> }> {
  const candidates: DiscoveredCandidate[] = [];
  const errors: Array<{ message: string; url?: string }> = [];
  const cleanKeywords = keywords.map((k) => k.trim()).filter(Boolean).slice(0, 4);
  if (!cleanKeywords.length || provider === "none") return { candidates, errors };

  const perKw = Math.max(4, Math.min(20, Math.ceil(limit / cleanKeywords.length) + 2));

  for (const kw of cleanKeywords) {
    if (signal?.aborted) break;
    try {
      if (provider === "github_issues") {
        const q = encodeURIComponent(`${kw} in:title,body is:issue`);
        const apiUrl = `https://api.github.com/search/issues?q=${q}&sort=updated&order=desc&per_page=${perKw}`;
        const res = await safeFetchText(apiUrl, {
          headers: { Accept: "application/vnd.github+json" },
          signal,
        });
        if (!res.ok) {
          errors.push({ message: `GitHub Issues 搜索返回 ${res.error || res.status}`, url: apiUrl });
          continue;
        }
        const data = JSON.parse(res.text) as {
          items?: Array<{ html_url?: string; title?: string; body?: string; created_at?: string; updated_at?: string }>;
        };
        for (const item of data.items || []) {
          if (!item.html_url) continue;
          const body = String(item.body || "").trim();
          const pub = normalizeDateString(item.created_at || item.updated_at || "");
          candidates.push({
            url: canonicalizeUrl(item.html_url),
            title: String(item.title || item.html_url),
            published_date: pub,
            date_basis: pub ? "GitHub Issue 创建日期" : "未知",
            snippet: body.slice(0, 400),
            inline_text: body.length >= 40 ? `${item.title || ""}\n\n${body}` : undefined,
            provider,
            score: 0,
          });
        }
      } else if (provider === "hn_algolia") {
        const apiUrl = `https://hn.algolia.com/api/v1/search?query=${encodeURIComponent(kw)}&hitsPerPage=${perKw}`;
        const res = await safeFetchText(apiUrl, { signal });
        if (!res.ok) {
          errors.push({ message: `HN Algolia 搜索失败：${res.error || res.status}`, url: apiUrl });
          continue;
        }
        const data = JSON.parse(res.text) as {
          hits?: Array<{ objectID?: string; url?: string; title?: string; story_text?: string; comment_text?: string; created_at?: string }>;
        };
        for (const hit of data.hits || []) {
          const targetUrl = hit.url || (hit.objectID ? `https://news.ycombinator.com/item?id=${hit.objectID}` : "");
          if (!targetUrl) continue;
          const rawText = hit.story_text || hit.comment_text || "";
          const cleanText = decodeHtmlEntities(rawText.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim());
          const pub = normalizeDateString(hit.created_at || "");
          candidates.push({
            url: canonicalizeUrl(targetUrl),
            title: String(hit.title || targetUrl),
            published_date: pub,
            date_basis: pub ? "发布日期" : "未知",
            snippet: cleanText.slice(0, 400),
            inline_text: !hit.url && cleanText.length >= 60 ? `${hit.title || ""}\n\n${cleanText}` : undefined,
            provider,
            score: 0,
          });
        }
      } else if (provider === "stackexchange") {
        const apiUrl = `https://api.stackexchange.com/2.3/search/advanced?order=desc&sort=relevance&q=${encodeURIComponent(kw)}&site=stackoverflow&pagesize=${perKw}&filter=withbody`;
        const res = await safeFetchText(apiUrl, { signal });
        if (!res.ok) {
          errors.push({ message: `StackExchange 搜索失败：${res.error || res.status}`, url: apiUrl });
          continue;
        }
        const data = JSON.parse(res.text) as {
          items?: Array<{ link?: string; title?: string; body?: string; creation_date?: number }>;
        };
        for (const item of data.items || []) {
          if (!item.link) continue;
          const parsedBody = parseHtmlDocument(item.body || "", item.link).text;
          const pub = item.creation_date ? new Date(item.creation_date * 1000).toISOString().slice(0, 10) : "";
          const title = decodeHtmlEntities(String(item.title || item.link));
          candidates.push({
            url: canonicalizeUrl(item.link),
            title,
            published_date: pub,
            date_basis: pub ? "提问日期" : "未知",
            snippet: parsedBody.slice(0, 400),
            inline_text: parsedBody.length >= 60 ? `${title}\n\n${parsedBody}` : undefined,
            provider,
            score: 0,
          });
        }
      } else if (provider === "arxiv_api") {
        const apiUrl = `https://export.arxiv.org/api/query?search_query=all:${encodeURIComponent(kw)}&start=0&max_results=${perKw}`;
        const res = await safeFetchText(apiUrl, { signal });
        if (!res.ok) {
          errors.push({ message: `arXiv API 查询失败：${res.error || res.status}`, url: apiUrl });
          continue;
        }
        candidates.push(...parseFeedXml(res.text, "arxiv_api"));
      } else if (provider === "gdelt") {
        const apiUrl = `https://api.gdeltproject.org/api/v2/doc/doc?query=${encodeURIComponent(kw)}&mode=ArtList&maxrecords=${perKw}&format=json`;
        const res = await safeFetchText(apiUrl, { signal });
        if (!res.ok) {
          errors.push({ message: `GDELT 查询失败：${res.error || res.status}`, url: apiUrl });
          continue;
        }
        const data = JSON.parse(res.text) as {
          articles?: Array<{ url?: string; title?: string; seendate?: string }>;
        };
        for (const art of data.articles || []) {
          if (!art.url) continue;
          const sd = String(art.seendate || "");
          const pub = sd.length >= 8 ? `${sd.slice(0, 4)}-${sd.slice(4, 6)}-${sd.slice(6, 8)}` : "";
          candidates.push({
            url: canonicalizeUrl(art.url),
            title: String(art.title || art.url),
            published_date: pub,
            date_basis: pub ? "索引日期" : "未知",
            snippet: "",
            provider,
            score: 0,
          });
        }
      } else if (provider === "google_news_rss" || provider === "bing_news" || provider === "bing_web") {
        const hl = market || "zh-CN";
        const ceid = hl.includes("-") ? `${hl.split("-")[1]}:${hl.split("-")[0]}` : "US:en";
        const rssUrl =
          provider === "google_news_rss"
            ? `https://news.google.com/rss/search?q=${encodeURIComponent(kw)}&hl=${encodeURIComponent(hl)}&ceid=${encodeURIComponent(ceid)}`
            : `https://www.bing.com/news/search?q=${encodeURIComponent(kw)}&format=rss&mkt=${encodeURIComponent(hl)}`;
        const res = await safeFetchText(rssUrl, { signal });
        if (!res.ok) {
          errors.push({ message: `${provider} 订阅读取失败：${res.error || res.status}`, url: rssUrl });
          continue;
        }
        candidates.push(...parseFeedXml(res.text, provider));
      }
    } catch (err) {
      errors.push({ message: `${provider} 搜索解析异常：${err instanceof Error ? err.message : "未知错误"}` });
    }
  }

  return { candidates, errors };
}

// --- 4. Supplementary Information Enrichment & Grounded Extraction ---

export function detectLanguage(text: string): string {
  const s = String(text || "").trim();
  if (!s) return "unknown";
  const jpKana = (s.match(/[\u3040-\u30ff]/g) || []).length;
  const koHangul = (s.match(/[\uac00-\ud7af]/g) || []).length;
  const zhHan = (s.match(/[\u4e00-\u9fff]/g) || []).length;
  const cyrillic = (s.match(/[\u0400-\u04ff]/g) || []).length;
  const arabic = (s.match(/[\u0600-\u06ff]/g) || []).length;
  const latin = (s.match(/[A-Za-z]/g) || []).length;

  if (jpKana >= 2) return "ja";
  if (koHangul >= 2) return "ko";
  if (zhHan >= 2 && zhHan >= latin * 0.25) return "zh-CN";
  if (cyrillic >= 3) return "ru";
  if (arabic >= 3) return "ar";
  if (latin >= 3) {
    if (/[äöüß]/i.test(s) || /\b(?:und|der|die|das|nicht|bitte)\b/i.test(s)) return "de";
    if (/[àâçéèêëîïôùûüœ]/i.test(s) || /\b(?:le|la|les|pour|avec|vous)\b/i.test(s)) return "fr";
    if (/[áéíóúñ¿¡]/i.test(s) || /\b(?:el|los|las|para|por|usted)\b/i.test(s)) return "es";
    return "en";
  }
  return "unknown";
}

export function inferContentType(fullText: string, title = "", url = ""): string {
  const hay = `${title} ${url} ${fullText.slice(0, 3000)}`.toLowerCase();
  if (/(?:github\.com|i18n|l10n|ui\s+string|button|dialog|tooltip|menu|locale|gettext|\.po\b|\.json\b|界面|弹窗|菜单|按钮)/.test(hay)) {
    return "software";
  }
  if (/(?:clinical|patient|dosage|medication|drug|medical|hospital|suspend|intravenous|临床|患者|药品|说明书|剂量|医疗)/.test(hay)) {
    return "medical";
  }
  if (/(?:contract|statute|regulation|clause|legal|court|compliance|penalty|合同|法条|合规|法律|条款)/.test(hay)) {
    return "legal";
  }
  if (/(?:rpg|game|dialogue|npc|quest|steam|subtitle.*game|游戏|台词|剧情)/.test(hay)) {
    return "game";
  }
  if (/(?:api|sdk|cli|compiler|docker|kubernetes|git\b|webhook|documentation|readme|命令行|技术文档)/.test(hay)) {
    return "technical";
  }
  if (/(?:invoice|financial|earnings|tax|currency|bank|金融|财报|财务)/.test(hay)) {
    return "finance";
  }
  if (/(?:subtitle|caption|movie|episode|netflix|字幕|影视)/.test(hay)) {
    return "subtitle";
  }
  if (/(?:product\s+listing|sku|checkout|cart|ecommerce|电商|商品详情)/.test(hay)) {
    return "ecommerce";
  }
  if (/(?:signage|menu\s+board|street\s+sign|标识牌|路牌|招牌)/.test(hay)) {
    return "sign";
  }
  return "unknown";
}

const MODEL_PATTERNS: Array<{ re: RegExp; origin: "ai" | "mt" | "unknown"; tool: string; model: string }> = [
  { re: /\b(gpt-4o-mini|gpt-4o|gpt-4\.1(?:-mini|-nano)?|gpt-4-turbo|gpt-4|gpt-3\.5-turbo|gpt-5(?:\.\d)?|o1-mini|o3-mini)\b/i, origin: "ai", tool: "", model: "$1" },
  { re: /\b(claude-(?:3(?:\.5|\.7)?|4)-(?:sonnet|opus|haiku)|claude\s+(?:3\.5|3\.7|4)\s+(?:sonnet|opus|haiku))\b/i, origin: "ai", tool: "", model: "$1" },
  { re: /\b(deepseek-(?:chat|r1|v3|reasoner)|deepseek\s+v3|deepseek\s+r1)\b/i, origin: "ai", tool: "", model: "$1" },
  { re: /\b(gemini-(?:1\.5|2\.0|2\.5|3(?:\.\d)?)-(?:pro|flash)|gemini\s+(?:pro|flash))\b/i, origin: "ai", tool: "", model: "$1" },
  { re: /\b(qwen[\s-]?2\.5(?:-[\w.]+)?|qwen[\s-]?3(?:-[\w.]+)?|llama[\s-]?3(?:\.\d)?(?:-[\w.]+)?)\b/i, origin: "ai", tool: "", model: "$1" },
  { re: /\b(deepl(?:\s+pro)?)\b/i, origin: "mt", tool: "DeepL", model: "" },
  { re: /\b(google\s+translate|google\s+translation)\b/i, origin: "mt", tool: "Google Translate", model: "" },
  { re: /\b(microsoft\s+translator|bing\s+translator|azure\s+translator)\b/i, origin: "mt", tool: "Microsoft Translator", model: "" },
  { re: /\b(baidu\s+translate|百度翻译)\b/i, origin: "mt", tool: "百度翻译", model: "" },
  { re: /\b(chatgpt)\b/i, origin: "ai", tool: "ChatGPT", model: "" },
  { re: /\b(crowdin|weblate|transifex|lokalise)\b/i, origin: "unknown", tool: "$1", model: "" },
];

export function extractAttributionSuggestion(fullText: string): {
  suggested_origin: string;
  suggested_tool_name: string;
  suggested_model_name: string;
  attribution_quote: string;
} {
  const sentences = fullText
    .split(/(?<=[.!?。！？])\s+|\n+/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 12 && s.length <= 420);

  for (const sentence of sentences) {
    for (const pat of MODEL_PATTERNS) {
      const m = sentence.match(pat.re);
      if (m) {
        const matched = m[1] || m[0];
        const suggestedModel = pat.model === "$1" ? matched : pat.model;
        const suggestedTool = pat.tool === "$1" ? matched : pat.tool;
        return {
          suggested_origin: pat.origin === "unknown" ? "" : pat.origin,
          suggested_tool_name: suggestedTool,
          suggested_model_name: suggestedModel,
          attribution_quote: sentence.slice(0, 320),
        };
      }
    }
  }

  return {
    suggested_origin: "",
    suggested_tool_name: "",
    suggested_model_name: "",
    attribution_quote: "",
  };
}

/** Extract surrounding lines (prev_context, next_context) around an evidence quote in fullText. */
export function extractSurroundingContext(fullText: string, anchor: string): { prev_context: string; next_context: string } {
  const lines = fullText
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (lines.length < 2 || !anchor.trim()) return { prev_context: "", next_context: "" };

  const normAnchor = normalized(anchor).toLowerCase().slice(0, 60);
  const idx = lines.findIndex((l) => normalized(l).toLowerCase().includes(normAnchor));
  if (idx < 0) return { prev_context: "", next_context: "" };

  const prev = idx > 0 ? lines[idx - 1].slice(0, 240) : "";
  const next = idx + 1 < lines.length ? lines[idx + 1].slice(0, 240) : "";
  return { prev_context: prev, next_context: next };
}

/** Infer error_type, severity, and concrete error_spans using our deterministic detectors & token diff. */
export function inferErrorDetails(
  sourceText: string,
  translatedText: string,
  correctedText: string,
  analysisHint = "",
): { error_type: string; severity: string; error_spans: string[]; analysis: string; prevention: string } {
  const spans: string[] = [];

  if (evaluateDetector({ mode: "placeholder_mismatch" }, sourceText, translatedText)) {
    const tgtVars = translatedText.match(/\{\{[^}]+\}\}|\{[^}]+\}|%[sdfu]|%\(\w+\)[sdf]/g) || [];
    const srcVars = new Set(sourceText.match(/\{\{[^}]+\}\}|\{[^}]+\}|%[sdfu]|%\(\w+\)[sdf]/g) || []);
    for (const v of tgtVars) if (!srcVars.has(v)) spans.push(v);
    return {
      error_type: "formatting",
      severity: "critical",
      error_spans: spans.slice(0, 5),
      analysis: analysisHint || "译文中的模板占位符或格式变量与原文不一致，可能导致运行时插值失败。",
      prevention: "在译前对占位符与变量标签执行锁保护，并在译后启用 placeholder_mismatch 确定性校验。",
    };
  }

  if (evaluateDetector({ mode: "instruction_leakage", ignore_case: true }, sourceText, translatedText)) {
    const m = translatedText.match(/^(?:here(?:'s| is) the translation[:：]?|以下是翻译(?:结果)?[:：]?|翻译如下[:：]?|sure[,!]?\s*here)/i);
    if (m) spans.push(m[0]);
    return {
      error_type: "addition",
      severity: "major",
      error_spans: spans,
      analysis: analysisHint || "译文混入模型对话腔或指令前缀，污染正式译文。",
      prevention: "在系统 Prompt 明确仅输出纯译文正文，并启用 instruction_leakage 确定性检测拦截前言。",
    };
  }

  if (evaluateDetector({ mode: "refusal_pattern", ignore_case: true }, sourceText, translatedText)) {
    return {
      error_type: "omission",
      severity: "major",
      error_spans: [translatedText.slice(0, 48)],
      analysis: analysisHint || "正常原文触发过度拒答或安全拦截，译文缺失并输出拒答文本。",
      prevention: "启用 refusal_pattern 译后拦截器，将疑似拒答句对转交人工审校。",
    };
  }

  if (evaluateDetector({ mode: "number_mismatch" }, sourceText, translatedText)) {
    const srcNums = new Set(sourceText.match(/\d+(?:[.,]\d+)?/g) || []);
    const tgtNums = translatedText.match(/\d+(?:[.,]\d+)?/g) || [];
    for (const n of tgtNums) if (!srcNums.has(n)) spans.push(n);
    return {
      error_type: "numbers",
      severity: "critical",
      error_spans: spans.slice(0, 5),
      analysis: analysisHint || "译文与原文存在数值、小数点或计量数字偏差。",
      prevention: "启用 number_mismatch 确定性校验，逐项核对原文与译文数字及单位。",
    };
  }

  if (evaluateDetector({ mode: "code_block_mismatch" }, sourceText, translatedText)) {
    return {
      error_type: "formatting",
      severity: "major",
      error_spans: [],
      analysis: analysisHint || "译文破坏或遗漏了原文中的代码块/行内代码标记。",
      prevention: "译前保护 Markdown/HTML 代码片段，并在译后执行 code_block_mismatch 检查。",
    };
  }

  // Negation flip heuristic
  const srcNeg = /\b(?:do not|don't|never|cannot|can't|must not|prohibited|forbidden|no longer)\b|严禁|不得|不要|禁止|絶対に.*な/i.test(sourceText);
  const tgtNeg = /\b(?:not|never|don't|cannot|no)\b|不|勿|禁|未|无|别|莫/i.test(translatedText);
  if (srcNeg && !tgtNeg) {
    return {
      error_type: "negation",
      severity: "critical",
      error_spans: [translatedText.slice(0, 40)],
      analysis: analysisHint || "原文包含明确否定或禁止语义，但译文缺失对应否定标记，存在极性反转风险。",
      prevention: "针对警示、禁忌类句子设置否定极性必查项并由人工重点复核。",
    };
  }

  // Diff spans between translated_text and corrected_text when corrected_text exists
  if (correctedText && normalized(correctedText) !== normalized(translatedText)) {
    const tTokens = translatedText.split(/[\s,，。；;：:！？!?()（）]+/).filter((t) => t.length >= 2);
    const cSet = new Set(correctedText.split(/[\s,，。；;：:！？!?()（）]+/).filter(Boolean));
    for (const tok of tTokens) {
      if (!cSet.has(tok) && spans.length < 3) spans.push(tok);
    }
  }

  const hintLower = analysisHint.toLowerCase();
  if (/terminolog|glossary|术语|专名/.test(hintLower)) {
    return {
      error_type: "terminology",
      severity: "major",
      error_spans: spans,
      analysis: analysisHint,
      prevention: "补充领域术语表并配置译后术语一致性检查。",
    };
  }
  if (/literal|word-for-word|直译|生硬/.test(hintLower)) {
    return {
      error_type: "literal",
      severity: "minor",
      error_spans: spans,
      analysis: analysisHint,
      prevention: "在 Prompt 中提供语境与地道表达参考，并由母语审校复核。",
    };
  }
  if (/omission|missing|dropped|漏译|遗漏/.test(hintLower)) {
    return {
      error_type: "omission",
      severity: "major",
      error_spans: spans,
      analysis: analysisHint,
      prevention: "核对译文长度与关键信息槽位，避免漏译。",
    };
  }

  return {
    error_type: "mistranslation",
    severity: "major",
    error_spans: spans,
    analysis: analysisHint || "自动从公开正文抽取的错译候选，具体原因待人工复核确认。",
    prevention: "建议人工核对上下文后补充针对性术语表、Prompt 护栏或确定性校验规则。",
  };
}

function cleanCell(raw: string): string {
  return raw
    .trim()
    .replace(/^`+|`+$/g, "")
    .replace(/^\*\*|\*\*$/g, "")
    .replace(/^["'“”‘’]|["'“”‘’]$/g, "")
    .trim();
}

/**
 * Extract grounded bilingual translation error cases from a fetched document body.
 * Supports:
 * 1) Markdown / HTML-converted pipe tables (| Source | Translation | Expected | ... |)
 * 2) Labelled multi-line blocks (Source / Faulty translation / Expected / Note)
 * 3) Explicit inline contrast statements ("X" was mistranslated as "Y" ...)
 */
export function extractStructuredCases(fullText: string, title = "", url = ""): ExtractedCaseDraft[] {
  const drafts: ExtractedCaseDraft[] = [];
  const seenPairs = new Set<string>();
  const lines = fullText.split(/\r?\n/);
  const contentType = inferContentType(fullText, title, url);
  const attribution = extractAttributionSuggestion(fullText);

  const pushCandidate = (
    rawSource: string,
    rawTranslated: string,
    rawCorrected: string,
    rawQuote: string,
    rawAnalysis: string,
    contextLabel: string,
  ) => {
    const sourceText = cleanCell(rawSource);
    const translatedText = cleanCell(rawTranslated);
    const correctedText = cleanCell(rawCorrected);
    const quote = rawQuote.trim() || `${sourceText} -> ${translatedText}`;

    if (sourceText.length < 3 || translatedText.length < 2) return;
    if (sourceText.length > 600 || translatedText.length > 600) return;
    if (normalized(sourceText).toLowerCase() === normalized(translatedText).toLowerCase()) return;

    // Hard grounding guarantee against fullText
    if (!isGroundedInText(sourceText, fullText) || !isGroundedInText(translatedText, fullText)) return;
    const groundedQuote = isGroundedInText(quote, fullText) ? quote : lines.find((l) => isGroundedInText(sourceText, l) || isGroundedInText(translatedText, l)) || sourceText;
    if (!isGroundedInText(groundedQuote, fullText)) return;

    const dedupKey = `${normalized(sourceText).toLowerCase()}||${normalized(translatedText).toLowerCase()}`;
    if (seenPairs.has(dedupKey)) return;
    seenPairs.add(dedupKey);

    const srcLang = detectLanguage(sourceText);
    const tgtLang = detectLanguage(translatedText);
    const details = inferErrorDetails(sourceText, translatedText, correctedText, rawAnalysis.trim());
    const surrounding = extractSurroundingContext(fullText, groundedQuote);
    const warnings: string[] = [];
    if (attribution.suggested_origin || attribution.suggested_tool_name || attribution.suggested_model_name) {
      warnings.push("已提取只读归属建议，人工核对归属证据后再决定是否采纳。");
    }
    if (srcLang === "unknown" || tgtLang === "unknown") {
      warnings.push("语言对需人工复核确认。");
    }

    drafts.push({
      source_text: sourceText,
      translated_text: translatedText,
      corrected_text: correctedText,
      evidence_quote: groundedQuote.slice(0, 500),
      analysis_quote: rawAnalysis && isGroundedInText(rawAnalysis, fullText) ? rawAnalysis.slice(0, 400) : "",
      error_analysis: details.analysis,
      prevention: details.prevention,
      source_lang: srcLang,
      target_lang: tgtLang,
      content_type: contentType,
      error_type: details.error_type,
      severity: details.severity,
      error_spans: details.error_spans,
      context: contextLabel || title.slice(0, 120),
      prev_context: surrounding.prev_context,
      next_context: surrounding.next_context,
      suggested_origin: attribution.suggested_origin,
      suggested_tool_name: attribution.suggested_tool_name,
      suggested_model_name: attribution.suggested_model_name,
      attribution_quote: attribution.attribution_quote,
      warnings,
    });
  };

  // Strategy A: Markdown / HTML-converted pipe tables
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line.startsWith("|") || !line.endsWith("|")) continue;
    const headers = line
      .slice(1, -1)
      .split("|")
      .map((h) => h.trim().toLowerCase());
    const srcIdx = headers.findIndex((h) => /^(?:source|original|english|src|原文|原句|英文)$/.test(h) || /source|原文/.test(h));
    const tgtIdx = headers.findIndex((h) => /^(?:translation|translated|faulty|wrong|bad|actual|current|mt|译文|错译|误译|错误译文|当前译文)$/.test(h) || /faulty|wrong|错译|误译|translated|译文/.test(h));
    const corIdx = headers.findIndex((h) => /^(?:expected|correct|corrected|reference|fixed|should be|正确译文|建议译文|修正|改译|参考译文)$/.test(h) || /expected|correct|正确|修正/.test(h));
    const noteIdx = headers.findIndex((h) => /^(?:note|reason|analysis|comment|issue|说明|原因|分析|问题)$/.test(h));

    if (srcIdx < 0 || tgtIdx < 0 || srcIdx === tgtIdx) continue;

    for (let r = i + 1; r < lines.length; r++) {
      const rowLine = lines[r].trim();
      if (!rowLine.startsWith("|")) break;
      if (/^\|[\s:-]+\|/.test(rowLine)) continue; // separator row
      const cells = rowLine
        .slice(1, rowLine.endsWith("|") ? -1 : undefined)
        .split("|")
        .map((c) => c.trim());
      if (cells.length <= Math.max(srcIdx, tgtIdx)) continue;
      pushCandidate(
        cells[srcIdx] || "",
        cells[tgtIdx] || "",
        corIdx >= 0 ? cells[corIdx] || "" : "",
        rowLine,
        noteIdx >= 0 ? cells[noteIdx] || "" : "",
        `${title.slice(0, 80)}（表格行）`,
      );
      i = r;
    }
  }

  // Strategy B: Labelled field blocks (e.g. Source: ... \n Translation: ... \n Expected: ...)
  let curSrc = "";
  let curTgt = "";
  let curCor = "";
  let curNote = "";
  let curLines: string[] = [];

  const flushBlock = () => {
    if (curSrc && curTgt) {
      pushCandidate(curSrc, curTgt, curCor, curLines.join(" ").slice(0, 480), curNote, title.slice(0, 100));
    }
    curSrc = "";
    curTgt = "";
    curCor = "";
    curNote = "";
    curLines = [];
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      flushBlock();
      continue;
    }
    const cleanLine = line.replace(/^[-*•>\s]+/, "").replace(/^\*\*([^*]+)\*\*/, "$1");
    const mSrc = cleanLine.match(/^(?:source(?:\s+text)?|original(?:\s+text)?|english|原文|原句)\s*[:：]\s*(.+)$/i);
    const mTgt = cleanLine.match(/^(?:(?:faulty|wrong|bad|current|actual|machine)\s+translation|translated(?:\s+text)?|translation|current|错译|误译|错误译文|当前译文|机翻)\s*[:：]\s*(.+)$/i);
    const mCor = cleanLine.match(/^(?:expected(?:\s+translation)?|correct(?:ed)?(?:\s+translation)?|should\s+be|suggested|fixed|正确译文|应译为|建议译文|修正译文|正确)\s*[:：]\s*(.+)$/i);
    const mNote = cleanLine.match(/^(?:reason|analysis|explanation|issue|note|错误分析|原因|说明)\s*[:：]\s*(.+)$/i);

    if (mSrc) {
      if (curSrc && curTgt) flushBlock();
      curSrc = mSrc[1];
      curLines.push(line);
    } else if (mTgt) {
      curTgt = mTgt[1];
      curLines.push(line);
    } else if (mCor && (curSrc || curTgt)) {
      curCor = mCor[1];
      curLines.push(line);
    } else if (mNote && (curSrc || curTgt)) {
      curNote = mNote[1];
      curLines.push(line);
    } else if (curSrc && curTgt) {
      flushBlock();
    }
  }
  flushBlock();

  // Strategy C: Inline contrast sentences (Chinese & English)
  const inlinePatterns: RegExp[] = [
    /[“"「『]([^”"」』]{3,180})[”"」』]\s*(?:was|is|got|were)?\s*(?:mis)?translated\s+(?:as|into|to)\s+[“"「『]([^”"」』]{2,180})[”"」』](?:\s*(?:instead\s+of|rather\s+than|,\s*should\s+be)\s+[“"「『]([^”"」』]{2,180})[”"」』])?/gi,
    /(?:将|把)\s*[“"「『]([^”"」』]{3,180})[”"」』]\s*(?:误译|错译|翻译)(?:为|成)\s*[“"「『]([^”"」』]{2,180})[”"」』](?:[^。\n]{0,16}(?:应译为|正确译文(?:为|是)|应为)\s*[“"「『]([^”"」』]{2,180})[”"」』])?/g,
  ];
  for (const re of inlinePatterns) {
    let m: RegExpExecArray | null;
    while ((m = re.exec(fullText)) !== null) {
      pushCandidate(m[1], m[2], m[3] || "", m[0], "", title.slice(0, 100));
      if (drafts.length >= 20) break;
    }
  }

  return drafts.slice(0, 20);
}

/** Build a concise diagnostic summary for lead articles (articles discussing translation errors without full grounded pairs). */
export function buildLeadSummaryNote(fullText: string, title: string): string {
  const parts: string[] = [];
  const attr = extractAttributionSuggestion(fullText);
  const contentType = inferContentType(fullText, title);
  const score = scoreCandidateRelevance(`${title}\n${fullText.slice(0, 4000)}`);
  if (contentType !== "unknown") parts.push(`推测领域：${contentType}`);
  if (attr.suggested_model_name || attr.suggested_tool_name) {
    parts.push(`提及工具/模型：${attr.suggested_model_name || attr.suggested_tool_name}`);
  }
  parts.push(`相关信号分：${score.toFixed(1)}`);
  return `已缓存完整正文供人工补录（${parts.join(" · ")}）。`;
}

// --- 5. Character 3-Gram Approximate Duplicate Clustering Optimization ---

function charTrigrams(text: string): Set<string> {
  const s = normalized(text).toLowerCase().replace(/\s+/g, " ");
  const out = new Set<string>();
  if (s.length < 3) {
    if (s) out.add(s);
    return out;
  }
  for (let i = 0; i <= s.length - 3; i++) {
    out.add(s.slice(i, i + 3));
  }
  return out;
}

function jaccard(a: Set<string>, b: Set<string>): number {
  if (!a.size || !b.size) return 0;
  let inter = 0;
  const [small, large] = a.size <= b.size ? [a, b] : [b, a];
  for (const g of small) if (large.has(g)) inter++;
  const union = a.size + b.size - inter;
  return union === 0 ? 0 : inter / union;
}

/**
 * Group near-duplicate knowledge items within the same language pair using
 * a character 3-gram inverted index to prune candidate comparisons (avoiding O(N^2)).
 */
export function computeSimilarGroups(
  items: SimilarGroupItem[],
  threshold = 0.65,
): Map<string, SimilarGroupAssignment> {
  const result = new Map<string, SimilarGroupAssignment>();
  const byPair = new Map<string, SimilarGroupItem[]>();
  for (const it of items) {
    if (!it.source_text.trim() && !it.translated_text.trim()) continue;
    const p = (it.pair || "unknown").toLowerCase();
    const list = byPair.get(p) || [];
    list.push(it);
    byPair.set(p, list);
  }

  let groupSeq = 1;

  for (const groupItems of byPair.values()) {
    if (groupItems.length < 2) continue;

    const gramsList = groupItems.map((it) => charTrigrams(`${it.source_text} ${it.translated_text}`));
    const inverted = new Map<string, number[]>();
    gramsList.forEach((grams, idx) => {
      for (const g of grams) {
        const bucket = inverted.get(g);
        if (bucket) {
          if (bucket.length < 64) bucket.push(idx);
        } else {
          inverted.set(g, [idx]);
        }
      }
    });

    // Union-Find for connected near-duplicate components
    const parent = groupItems.map((_, i) => i);
    const find = (x: number): number => {
      while (parent[x] !== x) {
        parent[x] = parent[parent[x]];
        x = parent[x];
      }
      return x;
    };
    const union = (a: number, b: number) => {
      const ra = find(a);
      const rb = find(b);
      if (ra !== rb) parent[rb] = ra;
    };

    for (let i = 0; i < groupItems.length; i++) {
      const sharedCounts = new Map<number, number>();
      for (const g of gramsList[i]) {
        const bucket = inverted.get(g);
        if (!bucket) continue;
        for (const j of bucket) {
          if (j <= i) continue;
          sharedCounts.set(j, (sharedCounts.get(j) || 0) + 1);
        }
      }
      const sizeI = gramsList[i].size;
      for (const [j, shared] of sharedCounts.entries()) {
        // Upper bound filter: shared / max(sizeI, sizeJ) must be able to reach threshold
        const minPossibleUnion = Math.max(sizeI, gramsList[j].size);
        if (minPossibleUnion === 0 || shared / minPossibleUnion < threshold * 0.85) continue;
        if (jaccard(gramsList[i], gramsList[j]) >= threshold) {
          union(i, j);
        }
      }
    }

    const clusters = new Map<number, number[]>();
    for (let i = 0; i < groupItems.length; i++) {
      const root = find(i);
      const members = clusters.get(root) || [];
      members.push(i);
      clusters.set(root, members);
    }

    for (const members of clusters.values()) {
      if (members.length < 2) continue;
      const gid = `sim_${String(groupSeq++).padStart(3, "0")}`;
      for (const idx of members) {
        result.set(groupItems[idx].id, { similar_group_id: gid, similar_count: members.length });
      }
    }
  }

  return result;
}
