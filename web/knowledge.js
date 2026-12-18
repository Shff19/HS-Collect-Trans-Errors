"use strict";

const TEKnowledge = (() => {
  const statuses = {pending:"待复核", reviewed:"已复核", deprecated:"已停用"};
  const ruleStatuses = {draft:"规则草案", active:"已启用", retired:"已停用"};
  const defaultTypes = {reported:"来源报告的实例", observed:"实测 LLM 实例", reconstructed:"教学重构", statistical:"研究统计结论", pattern:"语言错误模式", source_note:"正文研究线索"};
  const defaultLayers = {pre_process:"译前保护", prompt:"Prompt 约束", post_deterministic:"译后确定性检测", post_llm_qa:"译后审校提示", human_checklist:"人工核查清单"};
  const defaultDetectors = {
    regex_target:"目标译文正则匹配", regex_source_target:"源文触发 + 目标译文正则检查",
    placeholder_mismatch:"占位符 / 标签一致性检查", number_mismatch:"数字 / 百分比一致性检查",
    untranslated_ratio:"源语字符残留比例检查", instruction_leakage:"指令泄漏 / 对话腔检测",
    refusal_pattern:"过度拒答 / 安全拦截检测", repetition_loop:"复读 / 退化循环检测",
    length_ratio_anomaly:"长度异常膨胀 / 截断检测", terminology_violation:"术语必需词 / 禁用词检查",
  };
  const state = {tab:"items", filters:{}, page:1, ruleFilters:{}, rulePage:1, analyticsFilters:{}, taxonomyQuery:"", dashboard:null, preview:null, benchmark:null, challengeSeeds:null, semanticEval:null, activeProbe:null, filtersDirty:false, exporting:false};
  const snapshots = {dashboard:null, rules:null};
  let cacheEpoch = 0, viewSerial = 0, detailSerial = 0, detailController = null;
  const {escape, safeUrl} = typeof TECommon !== "undefined" ? TECommon : require("./common.js");
  const short = (value, n=110) => String(value ?? "").length > n ? String(value).slice(0,n) + "…" : String(value ?? "");
  const stamp = value => value ? new Date(value).toLocaleString("zh-CN", {hour12:false}) : "—";
  const types = () => ({...defaultTypes, ...(state.dashboard?.entry_type_labels || {})});
  const layersMap = () => ({...defaultLayers, ...(state.dashboard?.mitigation_layers || {})});
  const detectorsMap = () => ({...defaultDetectors, ...(state.dashboard?.detector_modes || {})});
  const badge = (value, labels) => `<span class="badge ${escape(value || "")}">${escape(labels[value] || value || "未知")}</span>`;
  const options = (mapping, selected="", empty="不限") => `${empty === null ? "" : `<option value="">${escape(empty)}</option>`}${Object.entries(mapping).map(([key,value]) => `<option value="${escape(key)}"${key === selected ? " selected" : ""}>${escape(value)}</option>`).join("")}`;
  const input = (name, label, value="", attrs="") => `<label>${escape(label)}<input name="${escape(name)}" value="${escape(value)}" ${attrs}></label>`;
  const field = (label, value) => `<div class="evidence"><strong>${escape(label)}</strong><pre class="source-text">${escape(value || "未提供")}</pre></div>`;
  const taxonomy = () => state.dashboard?.taxonomy || [];
  const taxonomyLabel = code => { const row = taxonomy().find(item => item.code === code); return row ? `${row.code} · ${row.label || row.name || row.name_zh || ""}` : code || "未映射"; };
  const sourceLink = (url, title) => {
    const safe = safeUrl(url);
    return safe ? `<a href="${escape(safe)}" target="_blank" rel="noopener noreferrer">${escape(title || url)} ↗</a>` : escape(title || url || "无外部来源网址");
  };
  function cancelledRead() {
    const error = new Error("读取已取消。"); error.name = "AbortError"; return error;
  }
  function cancelDetails() {
    detailSerial++;
    detailController?.abort(); detailController = null;
  }
  function invalidateSnapshots() {
    cacheEpoch++; viewSerial++;
    snapshots.dashboard = null; snapshots.rules = null;
  }
  function invalidate() {
    invalidateSnapshots();
    cancelDetails();
  }
  function currentRead(serial, epoch, signal) {
    if (serial !== viewSerial || epoch !== cacheEpoch || signal?.aborted) throw cancelledRead();
  }
  async function readSnapshot(key, path, api, signal, serial, epoch) {
    currentRead(serial,epoch,signal);
    if (snapshots[key] !== null) return snapshots[key];
    const data = await api(path,"GET",undefined,signal);
    currentRead(serial,epoch,signal);
    return data;
  }
  async function openDetail(path, title, formatter, ctx) {
    cancelDetails();
    const serial = detailSerial, controller = detailController = new AbortController();
    try {
      const data = await ctx.api(path,"GET",undefined,controller.signal);
      if (serial !== detailSerial || controller.signal.aborted || ctx.isKnowledgeView?.() === false) return;
      openEditor(ctx,title,formatter(data, ctx));
    } catch (error) {
      if (serial !== detailSerial || controller.signal.aborted || error.name === "AbortError") return;
      throw error;
    } finally {
      if (serial === detailSerial) detailController = null;
    }
  }
  function filterQuery(page=true) {
    const params = new URLSearchParams(Object.entries(state.filters).filter(([,value]) => value));
    if (page) { params.set("page", String(state.page)); params.set("compact","true"); }
    return params.toString();
  }
  function ruleFilterQuery() {
    return new URLSearchParams(Object.entries(state.ruleFilters).filter(([,value]) => value)).toString();
  }
  function analyticsQuery() {
    return new URLSearchParams(Object.entries(state.analyticsFilters).filter(([,value]) => value)).toString();
  }
  function exportUrl(kind) {
    if (!["csv","jsonl"].includes(kind)) throw new Error("导出格式无效。");
    return `/api/knowledge/export.${kind}?${filterQuery(false)}`;
  }
  function ruleExportUrl(kind) {
    const q = ruleFilterQuery();
    if (kind === "prompt-pack-md") return `/api/knowledge/rules/export.prompt-pack?format=md${q ? "&" + q : ""}`;
    if (kind === "prompt-pack-json") return `/api/knowledge/rules/export.prompt-pack?format=json${q ? "&" + q : ""}`;
    if (kind === "rule-spec") return `/api/knowledge/rules/export.rule-spec?with_dry_run=true${q ? "&" + q : ""}`;
    if (!["checklist","csv","jsonl"].includes(kind)) throw new Error("规则导出格式无效。");
    return `/api/knowledge/rules/export.${kind}?${q}`;
  }
  function updateFilterDraft(form) {
    const fields = {"knowledge-filters":["q","entry_type","status","pair","domain","taxonomy_code"],"knowledge-rule-filters":["q","status","pair","taxonomy_code"],
      "knowledge-analytics-filters":["scope","pair","domain","origin"],"knowledge-taxonomy-filters":["q"]}[form.id];
    if (!fields) return false;
    const applied = {"knowledge-filters":state.filters, "knowledge-rule-filters":state.ruleFilters,
      "knowledge-analytics-filters":{scope:"all", ...state.analyticsFilters}, "knowledge-taxonomy-filters":{q:state.taxonomyQuery}}[form.id];
    const data = new FormData(form);
    state.filtersDirty = fields.some(key => String(data.get(key) || "").trim() !== (applied[key] || ""));
    return true;
  }
  function clearFilterDraft() { state.filtersDirty = false; }
  function filterScope(filters=state.filters) {
    const names = {q:"搜索",entry_type:"记录性质",status:"复核状态",pair:"语言对",domain:"领域",taxonomy_code:"分类"};
    return Object.entries(filters).filter(([,value]) => value).map(([key,value]) => `${names[key] || key}：${key === "entry_type" ? types()[value] || value : key === "status" ? statuses[value] || ruleStatuses[value] || value : key === "taxonomy_code" ? taxonomyLabel(value) : value}`).join("；") || "不限条件";
  }
  function filterNote(filters) {
    return `<div class="applied-scope knowledge-scope"><strong>已应用范围：</strong>${escape(filterScope(filters))}<p id="knowledge-filter-draft" role="status"${state.filtersDirty ? "" : " hidden"}>筛选条件尚未应用，请先点击“筛选”；导出使用已应用范围的全部页。</p></div>`;
  }
  function openEditor(ctx, title, html) {
    if (ctx.openEditor) return ctx.openEditor(title, html);
    document.querySelector("#editor-title").textContent = title;
    document.querySelector("#editor-body").innerHTML = html;
    const dialog = document.querySelector("#editor");
    if (!dialog.open) dialog.showModal();
    return true;
  }
  function closeEditor(ctx) {
    if (ctx.closeEditor) ctx.closeEditor();
    else document.querySelector("#editor").close();
  }
  async function finish(ctx, message, checkEditor, saved) {
    const owner = checkEditor?.(saved);
    if (owner === "replaced") {
      invalidateSnapshots();
      if (ctx.isKnowledgeView?.() && !state.filtersDirty) await ctx.refresh?.({keepKnowledgeDetail:true});
      return;
    }
    invalidate();
    if (owner === "edited") {
      if (ctx.retainKnowledgeDraft) ctx.retainKnowledgeDraft(message,saved?.version ? reviewSummary(saved) : "");
      else ctx.notice?.(message + "其他修改已保留，尚未保存。");
    } else {
      closeEditor(ctx);
      ctx.notice?.(message);
    }
    await ctx.refresh?.();
  }
  function coverageHtml(rows) {
    if (!rows.length) return '<p class="muted">尚无语言对覆盖数据。导入或采集后显示覆盖缺口。</p>';
    return `<div class="table-wrap"><table><thead><tr><th>语言对</th><th>条目 / 已复核</th><th>目标 / 缺口</th><th>模式家族</th><th>补充采集</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(row.pair)}</td><td>${escape(row.total ?? 0)} / ${escape(row.reviewed ?? 0)}</td><td>${escape(row.target ?? 0)} / ${escape(row.deficit ?? 0)}</td><td>${escape(row.pattern_families ?? 0)}</td><td><button data-knowledge-pair="${escape(row.pair)}">创建补充计划</button></td></tr>`).join("")}</tbody></table></div>`;
  }
  function sourceHealthHtml(rows) {
    if (!rows.length) return '<p class="muted">尚无来源访问记录。运行采集计划后显示成功、失败和跨任务退避。</p>';
    return `<div class="table-wrap"><table><thead><tr><th>来源域名</th><th>成功 / 失败</th><th>连续失败</th><th>最近错误</th><th>可再尝试时间</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(row.host || "未知")}</td><td>${escape(row.successes ?? 0)} / ${escape(row.failures ?? 0)}</td><td>${escape(row.consecutive_failures ?? row.consecutive ?? 0)}</td><td>${escape(row.last_error || "—")}</td><td>${escape(stamp(row.next_attempt))}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function cyclesHtml(rows) {
    if (!rows.length) return '<p class="muted">尚未运行整理。</p>';
    return `<div class="table-wrap"><table><thead><tr><th>时间</th><th>方式</th><th>知识条目</th><th>规则 / 更新</th><th>待映射</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(stamp(row.created))}</td><td>${row.automatic ? "定时整理" : "采集后 / 手动整理"}</td><td>${escape(row.total ?? 0)}</td><td>${escape(row.rules ?? 0)} / ${escape(row.changed_rules ?? 0)}</td><td>${escape(row.unmapped ?? 0)}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function overviewHtml(data) {
    const settings = data.settings || {};
    const cycles = data.cycles || [];
    return `<section class="panel"><div class="panel-head"><h3>覆盖与持续整理</h3><div class="actions"><button data-knowledge-action="organize">立即整理</button><button data-knowledge-action="settings">整理设置</button></div></div><div class="panel-body"><p>${settings.enabled ? "本地定时整理已开启" : "本地定时整理未开启"} · 每 ${escape(settings.interval_minutes || 60)} 分钟 · 每语言对目标 ${escape(settings.pair_target || 0)} 条</p><p class="form-note">整理更新分类、覆盖统计和规则草案；开启本地整理也启用跨任务来源退避，连续失败的来源暂停至可再尝试时间。采集由独立计划控制。新增补充计划保存为手动计划，开启定时后才持续联网。${cycles[0] ? ` 最近整理：${escape(stamp(cycles[0].finished || cycles[0].created))}` : ""}</p>${coverageHtml(data.coverage || [])}<div class="actions section-gap"><button data-knowledge-action="source-plan-rules">从参考来源创建免模型计划</button><button data-knowledge-action="source-plan-llm">从参考来源创建 API 辅助计划</button></div><p class="form-note">使用参考库中的公开网址创建关闭定时的手动计划，页面可读性和 robots 限制仍需在运行时验证。</p><details class="section-gap"><summary>来源访问与自动退避</summary>${sourceHealthHtml(data.source_health || [])}</details><details class="section-gap"><summary>最近整理记录</summary>${cyclesHtml(cycles)}</details></div></section>`;
  }
  function filtersHtml() {
    const f = state.filters;
    const pairs = Object.fromEntries((state.dashboard?.coverage || []).map(row => [row.pair,row.pair]));
    const codes = Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)]));
    return `<form id="knowledge-filters" class="knowledge-filter-grid">${input("q","搜索条目、解释与预防",f.q,"type=\"search\"")}<label>记录性质<select name="entry_type">${options(types(),f.entry_type)}</select></label><label>复核状态<select name="status">${options(statuses,f.status)}</select></label><label>语言对<select name="pair">${options(pairs,f.pair)}</select></label>${input("domain","领域",f.domain)}<label>分类<select name="taxonomy_code">${options(codes,f.taxonomy_code)}</select></label><button class="primary" type="submit">筛选</button><button type="button" data-knowledge-action="reset">重置</button></form>${filterNote(state.filters)}`;
  }
  function itemsHtml(data) {
    const items = data.items || [];
    const total = data.total ?? items.length;
    const pageSize = data.page_size || 40;
    return `${filtersHtml()}<div class="actions"><button class="primary" data-knowledge-action="add-observed">录入实测 LLM 错译</button><button data-knowledge-action="import">导入工作簿 / JSONL</button><button data-knowledge-export="csv"${total ? "" : " disabled"}>导出当前范围 CSV</button><button data-knowledge-export="jsonl"${total ? "" : " disabled"}>导出当前范围 JSONL</button><span class="muted">${escape(total)} 条 · 导出包含全部页</span></div><section class="panel">${items.length ? `<div class="table-wrap"><table><thead><tr><th>性质 / 状态</th><th>语言对 / 领域</th><th>原文与错误译文</th><th>分类与说明</th><th>复核</th></tr></thead><tbody>${items.map(item => `<tr><td>${badge(item.entry_type,types())}<br>${badge(item.status,statuses)}${item.require_second_review ? '<div class="cell-meta">需要双人复核</div>' : ""}${item.conflicting_sources ? '<div class="danger">合并来源存在差异</div>' : ""}</td><td>${escape(item.pair || `${item.source_lang || "未知"}>${item.target_lang || "未知"}`)}<div class="cell-meta">${escape(item.domain || "未分类")}</div></td><td><b>${escape(short(item.source_text || item.source_title || "待补充句对"))}</b><div>${escape(short(item.translated_text || (item.entry_type === "source_note" ? item.explanation : "")))}</div></td><td>${escape(taxonomyLabel(item.taxonomy_code))}<div class="cell-meta">${escape(short(item.explanation))}</div>${item.unmapped ? '<span class="badge">待映射</span>' : ""}</td><td><button data-knowledge-item="${escape(item.id)}">查看与复核</button></td></tr>`).join("")}</tbody></table></div>` : '<div class="empty"><h3>当前范围没有条目</h3><p>录入实测 LLM 错译、导入研究工作簿或评测 JSONL，或从已有案例整理研究知识。</p></div>'}<div class="pagination"><span>第 ${escape(state.page)} 页 / 共 ${escape(Math.max(1,Math.ceil(total / pageSize)))} 页 · ${escape(total)} 条</span><button data-knowledge-page="-1"${state.page <= 1 ? " disabled" : ""}>上一页</button><button data-knowledge-page="1"${state.page * pageSize >= total ? " disabled" : ""}>下一页</button></div></section>`;
  }
  function currentRule(rule) {
    // Stale records retain historical samples for audit, not as live support.
    return rule.stale ? {...rule, support_total:0, support_reviewed:0, reported_total:0, observed_total:0,
      reconstructed_total:0, examples:[], sources:[], models_reported:{}, prevention_digest:[]} : rule;
  }
  function rulesHtml(data) {
    const rows = Array.isArray(data) ? data : data.items || data.rules || [];
    const f = state.ruleFilters;
    const needle = String(f.q || "").toLocaleLowerCase();
    const filtered = rows.filter(rule => (!f.status || rule.status === f.status) && (!f.pair || rule.scope?.pair?.toLowerCase() === f.pair.toLowerCase()) && (!f.taxonomy_code || rule.taxonomy_code === f.taxonomy_code) && (!needle || [rule.label,rule.check,rule.limitations,rule.prompt_guidance,rule.taxonomy_code,rule.scope?.pair,rule.scope?.domain].some(value => String(value || "").toLocaleLowerCase().includes(needle))));
    const pageSize = 50, total = filtered.length;
    state.rulePage = Math.min(Math.max(1,state.rulePage),Math.max(1,Math.ceil(total / pageSize)));
    const visible = filtered.slice((state.rulePage - 1) * pageSize,state.rulePage * pageSize).map(currentRule);
    const usable = filtered.filter(rule => !rule.stale && rule.status !== "retired").length;
    const pairs = Object.fromEntries([...new Set(rows.map(rule => rule.scope?.pair).filter(Boolean))].sort().map(pair => [pair,pair]));
    const codes = Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)]));
    return `<div class="help-box">规则按语言对、领域和错误分类整理；可补充 Prompt 约束、确定性检测器并离线回测。草案只作人工检查建议，启用需要已复核支持条目。导出的核查清单与工程规范不自动判错或改写译文。</div><form id="knowledge-rule-filters" class="knowledge-filter-grid">${input("q","搜索分类、领域与检查建议",f.q,'type="search"')}<label>状态<select name="status">${options(ruleStatuses,f.status)}</select></label><label>语言对<select name="pair">${options(pairs,f.pair)}</select></label><label>分类<select name="taxonomy_code">${options(codes,f.taxonomy_code)}</select></label><button type="submit" class="primary">筛选</button><button type="button" data-knowledge-action="reset-rules">重置</button></form>${filterNote(state.ruleFilters)}
      <div class="actions">
        <button type="button" class="primary" data-knowledge-rule-export="prompt-pack-md"${usable ? "" : " disabled"}>导出 Prompt 护栏包 MD</button>
        <button type="button" data-knowledge-rule-export="rule-spec"${usable ? "" : " disabled"}>导出规则工程规范 JSON</button>
        <button type="button" data-knowledge-rule-export="checklist"${usable ? "" : " disabled"}>导出人工核查清单 JSON</button>
        <button type="button" data-knowledge-rule-export="csv"${total ? "" : " disabled"}>导出规则 CSV</button>
        <button type="button" data-knowledge-rule-export="jsonl"${total ? "" : " disabled"}>导出规则 JSONL</button>
        <span class="muted">筛选后 ${escape(total)} 条${usable < total ? ` · 护栏包、工程规范和清单仅收录 ${usable} 条，排除已停用或依据失效的规则` : ""}</span>
      </div>
      <section class="panel section-gap">${visible.length ? `<div class="table-wrap"><table><thead><tr><th>状态 / 分类</th><th>语言对 / 领域</th><th>检查与工程方案</th><th>支持 / 已复核</th><th>记录性质</th><th>复核</th></tr></thead><tbody>${visible.map(rule => `<tr>
        <td>${badge(rule.status,ruleStatuses)}${rule.stale ? '<span class="badge deprecated">依据失效</span>' : ""}<div>${escape(rule.label || taxonomyLabel(rule.taxonomy_code))}</div><div class="cell-meta">${escape(rule.taxonomy_code || "")}</div></td>
        <td>${escape(rule.scope?.pair || "不限语言对")}<div class="cell-meta">${escape(rule.scope?.domain || "不限领域")}</div></td>
        <td>${escape(short(rule.prompt_guidance || rule.check,200))}<div class="cell-meta">${(rule.mitigation_layers || []).map(k => escape(layersMap()[k] || k)).join(" · ")}${rule.prompt_guidance ? " · 已配 Prompt" : ""}${rule.detector ? " · 已配检测器" : ""}</div></td>
        <td>${escape(rule.support_total ?? 0)} / ${escape(rule.support_reviewed ?? 0)}</td>
        <td>来源报告 ${escape(rule.reported_total ?? 0)}<div class="cell-meta">实测 ${escape(rule.observed_total ?? 0)} · 重构/模式 ${escape(rule.reconstructed_total ?? 0)}</div></td>
        <td><button data-knowledge-rule="${escape(rule.id)}">查看与配置</button></td></tr>`).join("")}</tbody></table></div>` : '<div class="empty"><h3>当前范围没有规则</h3><p>调整筛选，或在“覆盖与整理”运行本地整理。</p></div>'}<div class="pagination"><span>第 ${escape(state.rulePage)} / ${escape(Math.max(1,Math.ceil(total / pageSize)))} 页 · 筛选后 ${escape(total)} 条 / 全部 ${escape(rows.length)} 条</span><button data-knowledge-rule-page="-1"${state.rulePage <= 1 ? " disabled" : ""}>上一页</button><button data-knowledge-rule-page="1"${state.rulePage * pageSize >= total ? " disabled" : ""}>下一页</button></div></section>`;
  }
  function benchmarkHtml(bench) {
    if (!bench) return "";
    const pct = v => v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`;
    const s = bench.summary || {};
    const hotspots = bench.fn_hotspots || [];
    return `<section class="panel section-gap" id="knowledge-benchmark-result"><div class="panel-head"><h3>全库检查器套件回归 · 漏检热点榜（FN Hotspots）</h3><span class="muted">检测器 ${escape(s.detectors_count ?? 0)} 个 · 召回 ${escape(pct(s.recall_hint))} · 严重/重大召回 ${escape(pct(s.critical_major_recall))} · 全库误报率 ${escape(pct(s.global_fp_rate))}</span></div><div class="panel-body"><p class="form-note">${escape(bench.honesty || "")}</p><p>评估错译 ${escape(s.evaluated_bad ?? 0)} 条（命中 ${escape(s.caught_errors ?? 0)} · 漏检 ${escape(s.missed_errors ?? 0)} · 加权召回 ${escape(pct(s.weighted_recall_hint))}）；评估正译 ${escape(s.evaluated_good ?? 0)} 条（误报 ${escape(s.false_positives ?? 0)}）。</p>${hotspots.length ? `<div class="table-wrap"><table><thead><tr><th>语言对 / 领域</th><th>分类</th><th>漏检 / 总样本（FN 率）</th><th>严重/重大漏检</th><th>盲区反驱</th></tr></thead><tbody>${hotspots.map(row => `<tr><td>${escape(row.pair)}<div class="cell-meta">${escape(row.domain || "通用")}</div></td><td><b>${escape(row.label)}</b><div class="cell-meta">${escape(row.taxonomy_code)}</div></td><td>${escape(row.missed)} / ${escape(row.total)}（${escape(pct(row.fn_rate))}）</td><td>${escape(row.critical_major_missed ?? 0)}</td><td><button type="button" data-knowledge-action="blindspot-plan" data-pair="${escape(row.pair)}" data-code="${escape(row.taxonomy_code)}" data-domain="${escape(row.domain || "")}">按盲区生成采集计划</button></td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">当前范围无漏检热点（或尚无待评估样本）。</p>'}</div></section>`;
  }
  function challengeSeedsHtml(data) {
    if (!data) return "";
    const items = data.items || [];
    return `<section class="panel section-gap" id="knowledge-challenge-seeds"><div class="panel-head"><h3>本地对抗测试种子（共 ${escape(data.count ?? items.length)} 条）</h3></div><div class="panel-body"><p class="form-note">${escape(data.honesty || "")}</p>${items.length ? `<div class="table-wrap"><table><thead><tr><th>变异类型</th><th>语言对 / 分类</th><th>变异测试原文</th><th>检验目标</th></tr></thead><tbody>${items.slice(0,15).map(row => `<tr><td><span class="badge">${escape(row.mutation_type)}</span></td><td>${escape(row.pair)}<div class="cell-meta">${escape(row.taxonomy_code || "—")}</div></td><td>${escape(short(row.source_text,120))}</td><td>${escape(row.expected_trap)}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">当前库内暂无可用于变异的样本。</p>'}</div></section>`;
  }
  function semanticSummary(rep) {
    const ok = rep.evaluated ?? 0, failed = rep.errors?.length ?? 0;
    if (!ok) return failed ? `语义层质检全部失败（${failed} 条），无法判断。` : "没有可评估的有效句对。";
    return `语义层质检：共 ${ok + failed} 条，成功 ${ok} 条，失败 ${failed} 条，检出 ${rep.flagged ?? 0} 条。`;
  }
  function probeSummary(rep) {
    const valid = (rep.results || []).filter(row => row.outputs?.length).length;
    const failed = rep.errors?.length ?? 0;
    if (!valid) return failed ? `主动探针全部失败（调用失败 ${failed} 次），无法判断。` : "没有有效的探针输出。";
    return `主动探针：种子 ${rep.probed} 条，有效 ${valid} 条，调用失败 ${failed} 次，标疑 ${rep.flagged ?? 0} 条，新入库 ${rep.saved_count ?? 0} 条。`;
  }
  function evaluationErrors(rep) {
    if (!rep.errors?.length) return "";
    const entries = rep.errors.map(err => {
      const label = [err.seed_id || err.id,err.model].filter(Boolean).join(" · ");
      return `<li>${escape(label)}：${escape(err.message || "调用失败")}</li>`;
    });
    return `<details open><summary>失败详情（${entries.length}）</summary><ul>${entries.join("")}</ul></details>`;
  }
  function probeComparison(row) {
    if (!row.outputs?.length) return "没有有效输出，无法判断";
    if (row.outputs.length < 2) return "仅一个有效输出，无法比较";
    const score = ((row.disagreement?.disagreement_score ?? 0) * 100).toFixed(1);
    return `<b>${escape(score)}%</b><div class="cell-meta">${escape((row.disagreement?.signals || []).join("；") || "无显著分歧")}</div>`;
  }
  function semanticEvalResultHtml(rep) {
    if (!rep) return "";
    const dual = rep.dual_track || {};
    const rows = rep.results || [];
    return `<section class="panel section-gap" id="knowledge-semantic-result"><div class="panel-head"><h3>语义层质检结果（${escape(rep.mode === "neural_qe" ? "神经 QE 桥接" : "GEMBA-MQM 裁判")}）</h3><span class="muted">${escape(semanticSummary(rep))}${dual.evaluated ? ` · 语义独有检出 +${escape(dual.semantic_only_catches ?? 0)}` : ""}</span></div><div class="panel-body"><p class="form-note">${escape(rep.honesty || "")}</p>${evaluationErrors(rep)}${rows.length ? `<div class="table-wrap"><table><thead><tr><th>语言对 / 分类</th><th>原文 → 译文</th><th>判定 / 严重度 / 片段</th><th>诊断理由</th></tr></thead><tbody>${rows.map(r => `<tr><td>${escape(r.pair || "—")}<div class="cell-meta">${escape(r.taxonomy_code || "—")}</div></td><td>${escape(r.source_text || "—")}<div class="cell-meta">${escape(r.translated_text || "—")}</div></td><td>${r.flagged ? '<span class="badge pending">检出</span>' : '未检出'} · ${escape(r.severity || "none")}<div class="cell-meta">${escape((r.error_spans || []).join(" | ") || "—")}</div></td><td>${escape(r.rationale || "—")}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">本次无评估结果。</p>'}</div></section>`;
  }
  function activeProbeResultHtml(rep) {
    if (!rep) return "";
    const rows = rep.results || [];
    return `<section class="panel section-gap" id="knowledge-probe-result"><div class="panel-head"><h3>主动对抗探针结果（多模型分歧筛查）</h3><span class="muted">${escape(probeSummary(rep))}</span></div><div class="panel-body"><p class="form-note">${escape(rep.honesty || "")}</p>${evaluationErrors(rep)}${rows.length ? `<div class="table-wrap"><table><thead><tr><th>变异 / 种子原文</th><th>分歧度与信号</th><th>各模型输出与命中</th></tr></thead><tbody>${rows.map(r => `<tr><td><span class="badge">${escape(r.mutation_type)}</span><p>${escape(short(r.source_text,100))}</p></td><td>${probeComparison(r)}</td><td>${(r.outputs || []).map(o => `<p><b>${escape(o.model)}</b>：${escape(short(o.translation,80))}${(o.deterministic_hits || []).length ? ` [${escape(o.deterministic_hits.join(","))}]` : ""}</p>`).join("")}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">暂无探针输出。</p>'}</div></section>`;
  }
  function analyticsHtml(matrix) {
    const m = matrix || {};
    const s = m.summary || {};
    const af = state.analyticsFilters || {};
    const models = m.model_matrix || [];
    const gaps = m.rule_gaps || [];
    const layers = m.layer_distribution || [];
    const dims = m.dimension_breakdown || [];
    const pairs = Object.fromEntries((state.dashboard?.coverage || []).map(row => [row.pair,row.pair]));
    return `<div class="help-box">${escape(m.honesty || "统计仅反映当前已收录/已复核样本数量，不代表任何模型的真实错误率。")}</div><form id="knowledge-analytics-filters" class="knowledge-filter-grid"><label>统计范围<select name="scope">${options({all:"全部样本",reviewed:"仅已复核"},af.scope || "all",null)}</select></label><label>语言对<select name="pair">${options(pairs,af.pair)}</select></label>${input("domain","领域关键词",af.domain)}<label>归属（案例/实测）<select name="origin">${options({ai:"AI / LLM",mt:"MT",human:"人工翻译",mixed:"人机混合",unknown:"未知"},af.origin)}</select></label><button type="submit" class="primary">刷新分析</button><button type="button" data-knowledge-action="reset-analytics">重置</button></form><div class="actions section-gap"><button type="button" class="primary" data-knowledge-action="run-benchmark">运行全库检查器回归评测</button><button type="button" data-knowledge-action="blindspot-plan">按头号盲区生成采集计划</button><button type="button" data-knowledge-action="generate-seeds">生成本地对抗测试种子</button><button type="button" data-knowledge-action="open-semantic-eval">语义层质检（GEMBA-MQM / QE）</button><button type="button" data-knowledge-action="open-active-probe">主动对抗探针（多模型分歧）</button><button type="button" data-knowledge-action="open-media-extract">PDF / 截图 OCR 提取</button></div><div class="stats section-gap"><div class="stat"><span>参与分析样本</span><strong>${escape(s.items_total ?? 0)}</strong></div><div class="stat"><span>已复核样本</span><strong>${escape(s.items_reviewed ?? 0)}</strong></div><div class="stat"><span>涉及模型数</span><strong>${escape(s.distinct_models ?? 0)}</strong></div><div class="stat"><span>已配置工程规则</span><strong>${escape(s.rules_engineered ?? 0)} / ${escape(s.rules_total ?? 0)}</strong></div><div class="stat"><span>含确定性检测器</span><strong>${escape(s.rules_with_detector ?? 0)}</strong></div></div>${benchmarkHtml(state.benchmark)}${semanticEvalResultHtml(state.semanticEval)}${activeProbeResultHtml(state.activeProbe)}${challengeSeedsHtml(state.challengeSeeds)}<section class="panel section-gap"><div class="panel-head"><h3>模型 × 错误维度画像（Top 15）</h3></div><div class="panel-body">${models.length ? `<div class="table-wrap"><table><thead><tr><th>声明模型</th><th>样本 / 已复核</th><th>错误维度分布</th><th>高频子类</th></tr></thead><tbody>${models.map(row => `<tr><td><b>${escape(row.model)}</b></td><td>${escape(row.total)} / ${escape(row.reviewed)}</td><td>${Object.entries(row.by_dimension || {}).map(([d,c]) => `${escape(d)}:${escape(c)}`).join(" · ") || "—"}</td><td>${(row.top_subtypes || []).map(sub => `${escape(sub.label)}(${escape(sub.count)})`).join("、") || "—"}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">当前范围暂无带模型声明的记录。录入实测 LLM 错译或导入评测 JSONL 后将在此形成画像。</p>'}</div></section><section class="panel section-gap"><div class="panel-head"><h3>高频规则缺口（高发但未启用或未配置工程方案）</h3></div><div class="panel-body">${gaps.length ? `<div class="table-wrap"><table><thead><tr><th>语言对 / 领域</th><th>分类</th><th>样本 / 已复核</th><th>规则与工程状态</th><th>操作</th></tr></thead><tbody>${gaps.map(row => `<tr><td>${escape(row.pair)}<div class="cell-meta">${escape(row.domain || "通用")}</div></td><td><b>${escape(row.label)}</b><div class="cell-meta">${escape(row.taxonomy_code)}</div></td><td>${escape(row.total)} / ${escape(row.reviewed)}</td><td>${badge(row.rule_status,ruleStatuses)}<div class="cell-meta">${row.has_prompt_guidance ? "已配 Prompt" : "缺 Prompt"} · ${row.has_detector ? "已配检测器" : "无检测器"}</div></td><td>${row.rule_id ? `<button type="button" data-knowledge-rule="${escape(row.rule_id)}">配置规则</button>` : '<span class="muted">请先整理</span>'}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">当前范围暂无未覆盖的高频规则缺口。</p>'}</div></section><section class="panel section-gap"><div class="panel-head"><h3>错误维度与推荐干预层级分布</h3></div><div class="panel-body"><p><strong>按维度：</strong>${dims.map(d => `${escape(d.dimension)} ${escape(d.total)}（已复核 ${escape(d.reviewed)}）`).join(" · ") || "暂无"}</p><p><strong>按干预层级：</strong>${layers.map(l => `${escape(l.label)} ${escape(l.count)}`).join(" · ") || "暂无"}</p></div></section>`;
  }
  function taxonomyHtml() {
    const needle = state.taxonomyQuery.toLocaleLowerCase();
    const rows = taxonomy().filter(row => !needle || [row.code,row.dimension,row.label,row.definition,row.check,row.limitations].some(value => String(value || "").toLocaleLowerCase().includes(needle)));
    return `<div class="help-box">本地分类按七维结构整理参考库标签；原分类与映射依据继续保留。检查建议和适用边界须按项目复核，不自动判错、调整严重度或计算标准扣分。</div><form id="knowledge-taxonomy-filters" class="toolbar">${input("q","搜索分类代码、定义与边界",state.taxonomyQuery,'type="search"')}<button type="submit" class="primary">筛选</button><button type="button" data-knowledge-action="reset-taxonomy">重置</button><span class="muted">${escape(rows.length)} / ${escape(taxonomy().length)} 个分类</span></form>${filterNote({q:state.taxonomyQuery})}<section class="panel"><div class="table-wrap"><table><thead><tr><th>维度</th><th>分类 / 代码</th><th>定义</th><th>检查建议</th><th>适用边界</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(row.dimension || "")}</td><td><b>${escape(row.label || row.name || "")}</b><div class="cell-meta">${escape(row.code)}</div></td><td>${escape(row.definition || "")}</td><td>${escape(row.check || "")}</td><td>${escape(row.limitations || "")}</td></tr>`).join("")}</tbody></table></div>${rows.length ? "" : '<div class="empty">没有符合当前关键词的分类。</div>'}</section>`;
  }
  function headlineHtml(data) {
    const labels = {total:"知识条目",pending:"待复核",reviewed:"已复核",rules:"规则草案与规则",active_rules:"已启用规则"};
    return `<div class="stats">${Object.entries(labels).map(([key,label]) => `<div class="stat"><span>${escape(label)}</span><strong>${escape(data.counts?.[key] ?? 0)}</strong></div>`).join("")}</div><p class="form-note">来源报告、教学重构、研究统计、语言模式与正文线索分别标记。重建示例不代表模型实际输出；研究知识不会自动进入原有训练导出。</p>`;
  }
  function render(data, tab=state.tab) {
    state.dashboard = data.dashboard || data;
    const tabs = {items:"知识条目",rules:"分类与规则",analytics:"系统分析",overview:"覆盖与整理",taxonomy:"分类体系"};
    const content = tab === "overview" ? overviewHtml(state.dashboard) : tab === "taxonomy" ? taxonomyHtml() : tab === "rules" ? rulesHtml(data.rules || state.dashboard.rules || []) : tab === "analytics" ? analyticsHtml(data.analytics || {}) : itemsHtml(data.items || {items:[]});
    const draft = tab === "analytics" ? `<p id="knowledge-filter-draft" role="status"${state.filtersDirty ? "" : " hidden"}>分析条件尚未应用，请点击“刷新分析”。</p>` : "";
    return `${headlineHtml(state.dashboard)}<div class="actions section-gap">${Object.entries(tabs).map(([key,label]) => `<button data-knowledge-tab="${key}"${tab === key ? ' class="primary"' : ""}>${label}</button>`).join("")}</div>${draft}${content}`;
  }
  async function renderView(api, signal, keepDetails=false) {
    if (!keepDetails) cancelDetails();
    const serial = ++viewSerial, epoch = cacheEpoch, tab = state.tab;
    const calls = [readSnapshot("dashboard","/api/knowledge/dashboard?compact=true",api,signal,serial,epoch)];
    if (tab === "items") calls.push(api(`/api/knowledge/items?${filterQuery()}`,"GET",undefined,signal));
    else if (tab === "rules") calls.push(readSnapshot("rules","/api/knowledge/rules?compact=true",api,signal,serial,epoch));
    else if (tab === "analytics") calls.push(api(`/api/analytics/matrix?${analyticsQuery()}`,"GET",undefined,signal));
    const [dashboard,initial] = await Promise.all(calls);
    currentRead(serial,epoch,signal);
    let data = initial;
    if (tab === "items") {
      const lastPage = Math.max(1,Math.ceil(data.total / (data.page_size || 30)));
      if (state.page > lastPage) {
        state.page = lastPage;
        data = await api(`/api/knowledge/items?${filterQuery()}`,"GET",undefined,signal);
        currentRead(serial,epoch,signal);
      }
    }
    const html = render({dashboard, ...(tab === "items" || tab === "rules" || tab === "analytics" ? {[tab]:data} : {})},tab);
    snapshots.dashboard = dashboard;
    if (tab === "rules") snapshots.rules = data;
    return html;
  }
  function reviewFields(status, reviewer, note, labels=statuses, disableActive=false) {
    return `<div class="form-grid"><label>复核状态<select name="status">${Object.entries(labels).map(([key,label]) => `<option value="${escape(key)}"${key === status ? " selected" : ""}${key === "active" && disableActive ? " disabled" : ""}>${escape(label)}</option>`).join("")}</select></label>${input("reviewer","复核人",reviewer)}<div class="full"><label>复核说明<textarea name="review_note" rows="3">${escape(note || "")}</textarea></label></div></div>`;
  }
  function sourceHtml(source, item) {
    const type = source.entry_type || item.entry_type;
    const hasVariant = ["source_text","translated_text","corrected_text","explanation"].some(key => Object.hasOwn(source,key));
    return `<div class="evidence">
      <div>${sourceLink(source.source_url,source.source_title)}</div>
      ${source.file || source.external_id ? `<div class="cell-meta">${escape(source.file || "")} · ${escape(source.sheet || "")} · 行 ${escape(source.row ?? "—")} · 原 ID ${escape(source.external_id || "未提供")}</div>` : ""}
      <p>记录性质：${escape(types()[type] || type)} · 引用类型：${escape(source.citation_kind || "未知")} · 来源状态：${escape(source.source_status || "未核对")}</p>
      <p>来源所述模型：${escape(source.model_reported || "未披露")} · 记录日期：${escape(source.record_date || "未知")}${source.recorded_at ? ` · 本地录入：${escape(stamp(source.recorded_at))}` : ""}</p>
      ${hasVariant ? `<details${item.conflicting_sources ? " open" : ""}><summary>此来源的原始句对与说明</summary>
        ${field("此来源原文",source.source_text)}${field("此来源错译 / 易错译法",source.translated_text)}
        ${field("此来源参考译法",source.corrected_text)}${field("此来源说明",source.explanation)}
        ${source.context ? field("此来源语境",source.context) : ""}${source.prevention ? field("此来源预防建议",source.prevention) : ""}
        <p>此来源原分类：${escape([source.error_l1,source.error_l2].filter(Boolean).join(" / ") || "未提供")} · ${escape(source.domain || "未分类")} · 严重度：${escape(source.severity_original || "未提供")}</p>
      </details>` : ""}</div>`;
  }
  function reviewSummary(record) {
    if (record.entry_type) return `${badge(record.entry_type,types())}${badge(record.status,statuses)}<span class="muted">版本 ${escape(record.version)} · ${escape(record.pair || "")}</span>`;
    return `${badge(record.status,ruleStatuses)}<b>${escape(record.label || taxonomyLabel(record.taxonomy_code))}</b><span class="muted">版本 ${escape(record.version)}</span>`;
  }
  function itemDetail(data, ctx) {
    const item = data.item || data;
    const sources = item.sources || [];
    const reviews = data.reviews || item.reviews || [];
    const reviewer = item.reviewer || ctx?.defaultReviewer?.() || "";
    const nature = {
      source_note:"这是正文研究线索，尚未提取完整原文与错译句对；正文摘录不构成已确认案例。分类或复核不会将其变成实际实例；可查看缓存全文并人工补录有正文证据的案例。",
      reconstructed:"这是教学重构，不代表某模型实际出错。",
      statistical:"这是研究统计结论，不是可核验的实际句对；占位示例不能充当模型输出或错误事件。",
      pattern:"这是语言错误模式；示例不能直接作为公开事件证据。",
      observed:"这是本地录入或评测日志导入的实测 LLM 实例。请核对任务语境、所报模型及实际输出。",
    }[item.entry_type] || "这是来源报告的实例；核对原始报告及引用证据后再复核。";
    const conflict = item.conflicting_sources ? '<div class="help-box danger"><strong>合并来源存在差异。</strong> 当前主记录保留首份来源的记录性质与句对，不代表所有来源均认可该性质或译法。请逐份核对下方原始句对、分类和引用性质；来源差异尚未自动裁决。</div>' : "";
    const review = item.source_case_id ? `<div class="help-box">本条来自已有案例库，复核状态跟随原案例。请在原案例复核后重新整理。<div class="actions"><button type="button" data-case="${escape(item.source_case_id)}">打开原案例复核</button></div></div>` : `<form id="knowledge-review" data-id="${escape(item.id)}" data-version="${escape(item.version)}" class="section-gap"><fieldset class="form-section"><legend>人工复核</legend>${reviewFields(item.status,reviewer,item.review_note)}<label>本地分类映射<select name="taxonomy_code">${options(Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)])),item.taxonomy_code,"保持当前 / 尚未映射")}</select></label><label>人工预防与检查建议<textarea name="prevention" rows="4" maxlength="6000">${escape(item.prevention || "")}</textarea></label><p class="form-note">复核只确认这条研究记录；不会将教学重构变为来源报告或自动进入训练集。停用保留来源与历史。任何状态的复核均需署名和说明。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">保存复核</button></div></form>`;
    return `<div id="knowledge-review-summary" class="pill-line">${reviewSummary(item)}${item.similar_group_id ? `<span class="badge">近似簇 ${escape(item.similar_group_id)}（${escape(item.similar_count || 2)} 条变体）</span>` : ""}</div>
      ${conflict}<div class="help-box">${escape(nature)}${item.require_second_review ? " 此条需要两位不同复核人；第一位保存后记录首审，条目仍为待复核。" : ""}${item.similar_group_id ? " 已标记为近似重复变体，不自动删除任何来源。" : ""}</div>
      ${item.source_article_id ? `<div class="actions"><button type="button" data-article="${escape(item.source_article_id)}">查看缓存全文与人工补录</button></div>` : ""}
      ${field("来源标题",item.source_title)}${field("原文",item.source_text)}${field("错误译文 / 易错译法",item.translated_text)}${field("正确译文 / 参考译法",item.corrected_text)}
      ${(item.error_spans || []).length ? field("错译精确片段（Error Spans）",(item.error_spans || []).join(" | ")) : ""}
      ${item.prev_context || item.next_context ? field("跨句上下文",`[上文] ${item.prev_context || "—"}\n[下文] ${item.next_context || "—"}`) : ""}
      ${field(item.entry_type === "source_note" ? "正文摘录（尚未提取完整句对）" : "说明与原因",item.explanation)}${field("预防与检查方法",item.prevention)}${field("语境",item.context)}
      <div class="evidence"><p>来源所述模型：${escape(item.model_reported || "未披露")}</p><p>归一严重度：${escape(item.severity || "unknown")} · 来源严重度：${escape(item.severity_original || "未提供")} · 来源频率：${escape(item.frequency || "未提供")}</p><p class="form-note">保留来源原口径；频率和严重度不自动换算为标准扣分或总体发生率。</p></div>
      <section class="evidence"><h3>分类依据</h3><p>${escape(taxonomyLabel(item.taxonomy_code))} · ${escape(item.dimension || "")}</p><p>原分类：${escape([item.error_l1,item.error_l2].filter(Boolean).join(" / ") || "未提供")}</p><p>${escape(item.classification_basis || "待补充")}</p>${item.unmapped ? '<p class="danger">原分类尚未映射，需要人工核对。</p>' : ""}</section>
      <h3>引用与导入来源</h3>${sources.length ? sources.map(source => sourceHtml(source,item)).join("") : '<p class="muted">尚无来源记录。</p>'}
      ${review}${reviews.length ? `<details><summary>复核历史（${escape(reviews.length)} 次）</summary>${reviews.map(row => `<div class="evidence">${escape(row.reviewer || "未署名")} · ${escape(stamp(row.time || row.created || row.reviewed_at))}<p>${escape(row.review_note || row.note || "")}</p></div>`).join("")}</details>` : ""}`;
  }
  function ruleDetail(data, ctx) {
    const rule = currentRule(data.rule || data);
    const examples = rule.examples || [];
    const reviewer = rule.reviewer || ctx?.defaultReviewer?.() || "";
    const curLayers = new Set(rule.mitigation_layers || []);
    const labels = layersMap(), layerOrder = [...new Set([...curLayers, ...Object.keys(labels)])].filter(key => Object.hasOwn(labels,key));
    const det = rule.detector || {};
    const preventions = rule.prevention_digest || [];
    const models = Object.entries(rule.models_reported || {}).map(([k,v]) => `${k} (${v})`).join("、");
    return `<div id="knowledge-review-summary" class="pill-line">${reviewSummary(rule)}</div>
      ${rule.stale ? '<div class="help-box"><strong>依据失效</strong>：当前没有支持条目，不能启用，也不进入护栏包、工程规范或人工清单。恢复有效依据后请重新整理和复核。</div>' : ""}
      <p>${escape(rule.scope?.pair || "不限语言对")} · ${escape(rule.scope?.domain || "未指定领域")}</p>
      ${field("检查建议",rule.check)}${field("适用边界与限制",rule.limitations)}
      ${preventions.length ? field("聚合预防建议（来自支持条目）",preventions.join("\n")) : ""}
      ${models ? `<p class="form-note">相关声明模型（样本数，非错误率）：${escape(models)}</p>` : ""}
      <div class="help-box">共 ${escape(rule.support_total ?? 0)} 条支持，已复核 ${escape(rule.support_reviewed ?? 0)}；来源报告 ${escape(rule.reported_total ?? 0)}，实测 ${escape(rule.observed_total ?? 0)}，重建示例 ${escape(rule.reconstructed_total ?? 0)}。规则命中只是复核提示，不能直接判错。</div>
      <form id="knowledge-rule-spec" data-id="${escape(rule.id)}" data-version="${escape(rule.version)}" class="section-gap">
        <fieldset class="form-section"><legend>工程化改进方案与离线回测</legend>
          <div class="pill-line">${layerOrder.map(key => `<label class="check"><input type="checkbox" name="mitigation_layers" value="${escape(key)}"${curLayers.has(key) ? " checked" : ""}>${escape(labels[key])}</label>`).join("")}</div>
          <label>Prompt 约束条款（将导出至 Prompt 护栏包）<textarea name="prompt_guidance" rows="3" maxlength="4000">${escape(rule.prompt_guidance || "")}</textarea></label>
          <div class="form-grid">
            <label>确定性检测器（可选）<select name="detector_mode">${options(detectorsMap(),det.mode || "","不配置检测器")}</select></label>
            ${input("source_pattern","源文正则（源文触发模式）",det.source_pattern,'maxlength="300"')}
            ${input("target_pattern","目标文正则",det.target_pattern,'maxlength="300"')}
            <label class="check"><input type="checkbox" name="ignore_case"${det.ignore_case === false ? "" : " checked"}>正则忽略大小写</label>
            <label class="check"><input type="checkbox" name="invert"${det.invert ? " checked" : ""}>反转正则条件（未命中时报警）</label>
            <label>残留检测脚本<select name="script">${options({latin_in_target:"目标文中拉丁字母残留",cjk_in_target:"目标文中 CJK 字符残留"},det.script || "latin_in_target",null)}</select></label>
            ${input("threshold","残留阈值（0.05–0.98）",det.threshold ?? "",'type="number" step="0.001" min="0.05" max="0.98" placeholder="默认：拉丁 0.45 / CJK 0.15"')}
            ${input("min_chars","最小字符数（残留检测）",det.min_chars ?? 12,'type="number" step="1" min="4" max="500"')}
            ${input("min_ngram","复读最小片段长度（3–40）",det.min_ngram ?? 4,'type="number" step="1" min="3" max="40"')}
            ${input("min_repeats","复读最小重复次数（2–20）",det.min_repeats ?? 3,'type="number" step="1" min="2" max="20"')}
            ${input("min_ratio","最小长度比（0.05–0.95）",det.min_ratio ?? 0.3,'type="number" step="0.05" min="0.05" max="0.95"')}
            ${input("max_ratio","最大长度比（1.2–10.0）",det.max_ratio ?? 3.5,'type="number" step="0.1" min="1.2" max="10"')}
            ${input("min_source_chars","最小源文字符（长度比）",det.min_source_chars ?? 10,'type="number" step="1" min="4" max="500"')}
            ${input("source_term","术语触发源词（可选）",det.source_term ?? "",'maxlength="100"')}
            ${input("required_terms","必需译法词（逗号分隔）",(det.required_terms || []).join(", "),'maxlength="300"')}
            ${input("forbidden_terms","禁用译法词（逗号分隔）",(det.forbidden_terms || []).join(", "),'maxlength="300"')}
          </div>
          <div class="actions section-gap"><button type="button" data-knowledge-action="dry-run-rule">离线回测当前检测器</button><span class="muted">使用同语对、同领域、同分类的库内句对回测命中与误报</span></div>
          <div id="rule-dry-run-result" role="status"></div>
          <div class="form-grid section-gap">${input("reviewer","修订人",reviewer)}${input("review_note","修订说明","更新工程改进规格")}</div>
          <p class="form-note">已启用规则的工程规格发生变化后会退回草案，需重新审核启用。</p>
        </fieldset><div class="form-footer"><button type="submit">保存工程规格</button></div>
      </form>
      <h3>支持条目</h3>${examples.map(item => `<div class="evidence">${badge(item.entry_type,types())}${badge(item.status,statuses)} <button type="button" data-knowledge-item="${escape(item.id)}">核对条目</button><p>${escape(item.source_text || "")}</p><p>错译：${escape(item.translated_text || "未提供")}</p><p>参考：${escape(item.corrected_text || "未提供")}</p></div>`).join("") || '<p class="muted">没有可展示的示例。</p>'}
      <h3>来源链接</h3>${(rule.sources || []).map(source => `<p>${sourceLink(typeof source === "string" ? source : source.url || source.source_url,typeof source === "string" ? source : source.title || source.source_title)}</p>`).join("")}
      <form id="knowledge-rule-review" data-id="${escape(rule.id)}" data-version="${escape(rule.version)}" data-reviewed="${escape(rule.support_reviewed ?? 0)}" data-saved-status="${escape(rule.status)}">
        <fieldset class="form-section"><legend>规则复核</legend>${reviewFields(rule.status,reviewer,rule.review_note,ruleStatuses,!rule.support_reviewed)}
          <p class="form-note">草案不会自动启用。启用须有已复核支持记录；停用规则保留历史。支持条目变化会将已启用规则退回草案，需重新复核。</p>
        </fieldset><div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">保存规则状态</button></div>
      </form>`;
  }
  function observedFormHtml() {
    const codes = Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)]));
    return `<form id="knowledge-observed"><fieldset class="form-section"><legend>录入实测 LLM 错译</legend>
      <div class="form-grid">${input("pair","语言对（如 en>zh）","en>zh",'required maxlength="40"')}
        ${input("domain","领域（如 technical / medical / legal）","technical",'maxlength="100"')}
        ${input("model_reported","出错模型名称与版本","",'maxlength="200" placeholder="未披露时留空"')}
        <label>本地分类<select name="taxonomy_code">${options(codes,"","暂不指定（待映射）")}</select></label>
        ${input("source_title","来源 / 评测名称","",'maxlength="300"')}
        ${input("severity_original","原记录声明的严重度","",'maxlength="40" placeholder="未提供时留空"')}
      </div>
      <label>原文（必填）<textarea name="source_text" rows="3" minlength="2" maxlength="12000" required></textarea></label>
      <label>错误译文（必填）<textarea name="translated_text" rows="3" minlength="2" maxlength="12000" required></textarea></label>
      <label>正确译文 / 期望译法（用于规则回测与对比评测）<textarea name="corrected_text" rows="3" maxlength="12000"></textarea></label>
      <label>错误原因分析<textarea name="explanation" rows="2" maxlength="6000"></textarea></label>
      <label>预防 / 规则改进建议<textarea name="prevention" rows="2" maxlength="6000"></textarea></label>
      <label>Prompt / 任务语境（可选）<textarea name="context" rows="2" maxlength="4000"></textarea></label>
      <p class="form-note">实测记录以待复核状态进入知识库。</p></fieldset>
      <div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">保存实测记录</button></div></form>`;
  }
  function dryRunHtml(report) {
    const pct = v => v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`;
    const fnSamples = report.fn_items || report.missed_samples || [];
    const fpSamples = report.fp_items || report.false_positive_samples || [];
    return `<div class="evidence"><strong>离线回测结果</strong><p>评估错译 ${escape(report.evaluated_bad)} 条：命中 ${escape(report.caught_errors)} · 漏报 ${escape(report.missed_errors)}（召回线索 ${escape(pct(report.recall_hint))} · 严重度加权 ${escape(pct(report.weighted_recall_hint))} · 严重/重大召回 ${escape(pct(report.critical_major_recall))}）</p><p>评估正译 ${escape(report.evaluated_good)} 条：误报 ${escape(report.false_positives)}（精确率线索 ${escape(pct(report.precision_hint))}） · 全库跨领域负样本 ${escape(report.global_negative_evaluated ?? 0)} 条：误报 ${escape(report.global_false_positives ?? 0)}（全库误报率 ${escape(pct(report.global_fp_rate))}）</p><p class="form-note">${escape(report.honesty || "")}</p>${fnSamples.length ? `<details><summary>漏检错题 FN（${escape(fnSamples.length)}）</summary>${fnSamples.map(s => `<p>[${escape(s.severity || "unknown")}] 原文：${escape(s.source_text)} → 错译：${escape(s.translated_text)}</p>`).join("")}</details>` : ""}${fpSamples.length ? `<details><summary>误报错题 FP（${escape(fpSamples.length)}）</summary>${fpSamples.map(s => `<p>${s.scope === "global" ? "[跨领域] " : ""}原文：${escape(s.source_text)} → 正译：${escape(s.corrected_text)}</p>`).join("")}</details>` : ""}</div>`;
  }
  function detectorFromForm(data) {
    const mode = String(data.get("detector_mode") || "").trim();
    if (!mode) return null;
    const det = {mode};
    if (mode === "regex_target" || mode === "regex_source_target") {
      det.target_pattern = String(data.get("target_pattern") || "").trim();
      det.ignore_case = data.has("ignore_case");
      det.invert = data.has("invert");
      if (mode === "regex_source_target") det.source_pattern = String(data.get("source_pattern") || "").trim();
    } else if (mode === "untranslated_ratio") {
      det.script = String(data.get("script") || "latin_in_target");
      if (data.get("threshold")) det.threshold = Number(data.get("threshold"));
      if (data.get("min_chars")) det.min_chars = Number(data.get("min_chars"));
    } else if (mode === "instruction_leakage" || mode === "refusal_pattern") {
      det.ignore_case = data.has("ignore_case");
    } else if (mode === "repetition_loop") {
      if (data.get("min_ngram")) det.min_ngram = Number(data.get("min_ngram"));
      if (data.get("min_repeats")) det.min_repeats = Number(data.get("min_repeats"));
    } else if (mode === "length_ratio_anomaly") {
      if (data.get("min_ratio")) det.min_ratio = Number(data.get("min_ratio"));
      if (data.get("max_ratio")) det.max_ratio = Number(data.get("max_ratio"));
      if (data.get("min_source_chars")) det.min_source_chars = Number(data.get("min_source_chars"));
    } else if (mode === "terminology_violation") {
      det.source_term = String(data.get("source_term") || "").trim();
      det.required_terms = String(data.get("required_terms") || "").split(/[\r\n,，;；|]+/).map(s => s.trim()).filter(Boolean);
      det.forbidden_terms = String(data.get("forbidden_terms") || "").split(/[\r\n,，;；|]+/).map(s => s.trim()).filter(Boolean);
      det.ignore_case = data.has("ignore_case");
    }
    return det;
  }
  function settingsHtml() {
    const s = state.dashboard?.settings || {};
    return `<form id="knowledge-settings"><fieldset class="form-section"><legend>本地持续整理</legend><label class="check"><input name="enabled" type="checkbox"${s.enabled ? " checked" : ""}>开启定时分类与规则草案整理</label><div class="form-grid">${input("interval_minutes","整理间隔（分钟）",s.interval_minutes || 60,'type="number" min="15" max="525600" required')}${input("pair_target","每语言对覆盖目标",s.pair_target || 100,'type="number" min="1" max="100000" required')}</div><p class="form-note">仅在工具运行时执行；不调用模型、不启用采集计划、不修改程序代码。开启后也根据来源访问记录启用跨任务退避，达到可再尝试时间后由后续采集计划处理。分类与规则草案会随新增记录更新，已启用规则需保留人工复核依据。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">保存设置</button></div></form>`;
  }
  function importHtml() {
    return '<form id="knowledge-import"><fieldset class="form-section"><legend>导入研究工作簿、MQM/ESA TSV 或评测 JSONL</legend><label>选择 .xlsx / UTF-8 .csv / UTF-8 .tsv / UTF-8 .jsonl 文件<input name="workbook" type="file" accept=".xlsx,.csv,.tsv,.jsonl" required></label><p class="form-note">支持研究工作簿、通用 MQM/ESA 制表符文件（.tsv）和诊断评测日志（.jsonl）。先预览行数、记录性质和校验结果，再确认写入。原文件不会被修改；导入条目从待复核开始。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">预览导入</button></div></form>';
  }
  function semanticEvalFormHtml() {
    const af = state.analyticsFilters || {};
    return `<form id="knowledge-semantic-eval"><fieldset class="form-section"><legend>语义层质检（GEMBA-MQM 裁判 / 神经 QE 桥接）</legend><div class="form-grid"><label>评测轨<select name="mode"><option value="gemba_mqm">GEMBA-MQM 风格 LLM 裁判（复用已配提取模型）</option><option value="neural_qe">本机/HTTPS 神经 QE 桥接（xCOMET / MetricX）</option></select></label>${input("limit","单次最多评估条数（1–30）","10",'type="number" min="1" max="30" required')}${input("pair","语言对筛选（可选）",af.pair || "")}${input("qe_url","神经 QE 地址（仅 neural_qe 必填）","",'placeholder="http://127.0.0.1:8090/score"')}${input("qe_threshold","QE 告警阈值（0.05–0.99）","0.7",'type="number" step="0.05" min="0.05" max="0.99"')}</div><label class="check"><input type="checkbox" name="include_deterministic" checked>同步与确定性规则双轨对照（统计语义独有检出）</label><p class="form-note">手动触发，单次请求不自动重试；结果仅作本地诊断与规则演进参考，不自动改写译文。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">开始语义评测</button></div></form>`;
  }
  function activeProbeFormHtml() {
    const af = state.analyticsFilters || {};
    return `<form id="knowledge-active-probe"><fieldset class="form-section"><legend>主动对抗探针（多模型分歧挖矿）</legend><div class="form-grid">${input("models","待探测模型列表（逗号分隔，1–4 个）","",'required placeholder="例如 gpt-4o-mini, deepseek-chat"')}${input("limit","探测种子数（1–20）","5",'type="number" min="1" max="20" required')}${input("pair","语言对（可选）",af.pair || "")}${input("disagreement_threshold","分歧度阈值（0.05–0.95）","0.45",'type="number" step="0.05" min="0.05" max="0.95"')}</div><label class="check"><input type="checkbox" name="run_semantic_judge">对高分歧结果追加 GEMBA-MQM 语义裁判</label><label class="check"><input type="checkbox" name="save_observed">将高分歧 / 命中结果直接保存为待复核实测记录（observed / pending）</label><p class="form-note">使用当前「提取模型」地址及密钥向各目标模型发送单次翻译探针（不自动重试），严守人工复核门禁。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">执行主动探针</button></div></form>`;
  }
  function mediaExtractFormHtml() {
    return '<form id="knowledge-media-extract"><fieldset class="form-section"><legend>受控 PDF 论文 / 错译截图 OCR 提取</legend><label>选择 .pdf 或图片（.png / .jpg / .webp / .bmp）<input name="mediafile" type="file" accept=".pdf,.png,.jpg,.jpeg,.webp,.bmp" required></label><label>图片 OCR 引擎<select name="ocr_mode"><option value="auto">自动（优先本机离线 OCR，不可用时回退视觉模型）</option><option value="local_ocr">仅本机离线 OCR（Tesseract / Windows OCR）</option><option value="vision_llm">多模态视觉模型提取（单次不重试）</option></select></label><p class="form-note">PDF 最多读取 25 页 / 12 MiB 并自动转换表格为 Markdown；图片最多 8 MiB。提取结果仅作预览，不自动入库。</p></fieldset><div id="media-extract-result"></div><div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">提取正文与候选</button></div></form>';
  }
  function summaryHtml(summary) {
    const typeCounts = Object.entries(summary.entry_types || {}).map(([key,count]) => `${types()[key] || key} ${count}`).join("；");
    const pairs = Object.entries(summary.pairs || {}).map(([key,count]) => `${key} ${count}`).join("；");
    return `<section class="evidence"><h3>导入预览统计</h3><p>文件：${escape(summary.file || "未提供")}</p><p>读取行数 ${escape(summary.rows ?? 0)} · 有效条目 ${escape(summary.valid ?? summary.accepted ?? 0)} · 无效条目 ${escape(summary.invalid ?? summary.rejected ?? 0)} · 预计重复合并 ${escape(summary.duplicates ?? 0)} · 待映射 ${escape(summary.unmapped ?? 0)}</p><p>记录性质：${escape(typeCounts || "无有效条目")}</p><p>语言对：${escape(pairs || "未提供")}</p><p>读取工作表：${escape((summary.sheets || []).join("、") || "无")}</p>${summary.ignored_sheets?.length ? `<p>未导入的说明 / 汇总表：${escape(summary.ignored_sheets.join("、"))}</p>` : ""}</section>`;
  }
  function previewHtml(data) {
    const errors = data.errors || [];
    const samples = data.samples || [];
    const valid = Number(data.summary?.valid ?? data.summary?.accepted ?? samples.length);
    return `<div class="help-box">这是导入预览。确认后仅将有效条目写入本机知识库；不会改写原工作簿或旧案例库。${errors.length ? "校验失败的条目不会导入，问题见下方列表。" : ""}</div>${summaryHtml(data.summary || {})}${errors.length ? `<section class="evidence"><h3>校验问题（${escape(errors.length)}）</h3><pre class="source-text">${escape(errors.slice(0,50).map(error => typeof error === "string" ? error : `${error.sheet || ""} · 行 ${error.row ?? "—"}：${error.error || error.message || JSON.stringify(error)}`).join("\n"))}</pre></section>` : '<p>未发现导入校验问题。</p>'}<h3>样例</h3>${samples.slice(0,8).map(item => `<div class="evidence">${badge(item.entry_type,types())}<p>${escape(item.source_text || item.title || "")}</p><p>${escape(item.translated_text || "")}</p><p>${escape(item.explanation || "")}</p></div>`).join("")}<div class="form-footer"><button type="button" data-knowledge-action="import">另选文件</button><button type="button" class="primary" data-knowledge-action="commit-import" data-preview-id="${escape(data.preview_id)}"${data.can_commit === false || valid < 1 ? " disabled" : ""}>确认导入</button></div>`;
  }
  function reviewPayload(form) {
    const values = new FormData(form);
    const payload = {version:Number(form.dataset.version),status:String(values.get("status") || ""),reviewer:String(values.get("reviewer") || "").trim(),review_note:String(values.get("review_note") || "").trim()};
    const labels = form.id === "knowledge-rule-review" ? ruleStatuses : statuses;
    if (!Number.isInteger(payload.version) || payload.version < 1 || !Object.hasOwn(labels,payload.status)) throw new Error("复核状态或版本无效，请刷新后重试。");
    if (!payload.reviewer || !payload.review_note) throw new Error("保存复核前请填写复核人和复核说明。");
    if (payload.status === "active" && Number(form.dataset.reviewed) < 1) throw new Error("没有已复核支持记录，不能启用此规则。");
    if (form.id === "knowledge-review") {
      if (values.has("taxonomy_code")) payload.taxonomy_code = String(values.get("taxonomy_code") || "");
      if (values.has("prevention")) payload.prevention = String(values.get("prevention") || "");
    }
    return payload;
  }
  function readFile(file) {
    return new Promise((resolve,reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
      reader.onerror = () => reject(new Error("无法读取所选文件。"));
      reader.readAsDataURL(file);
    });
  }
  async function handleClick(button, ctx) {
    const d = button.dataset || {};
    if (d.knowledgeExport) {
      if (state.filtersDirty) throw new Error("知识筛选条件尚未应用，请先点击“筛选”，再导出当前范围。");
      if (state.exporting) return true;
      const url = exportUrl(d.knowledgeExport);
      state.exporting = true; button.disabled = true;
      ctx.notice?.("正在准备已应用知识筛选范围的全部页…");
      try {
        await ctx.downloadFile(url,`translation-knowledge.${d.knowledgeExport}`);
        ctx.notice?.("已导出知识条目的已应用范围（全部页）；知识复核不替代原案例复核。");
      } finally { state.exporting = false; button.disabled = false; }
      return true;
    }
    if (d.knowledgeRuleExport) {
      if (state.filtersDirty) throw new Error("规则筛选条件尚未应用，请先点击“筛选”，再导出当前范围。");
      if (state.exporting) return true;
      const format = d.knowledgeRuleExport;
      const url = ruleExportUrl(format);
      const filename = format === "checklist" ? "translation-knowledge-checklist.json"
        : format === "prompt-pack-md" ? "translation-prompt-pack.md"
        : format === "prompt-pack-json" ? "translation-prompt-pack.json"
        : format === "rule-spec" ? "translation-rule-spec.json"
        : `translation-knowledge-rules.${format}`;
      state.exporting = true; button.disabled = true;
      ctx.notice?.("正在准备已应用规则筛选范围的导出文件…");
      try {
        await ctx.downloadFile(url,filename);
        ctx.notice?.(format === "checklist" ? "已导出人工核查清单 JSON；规则默认不自动启用、不自动判错。" : format === "prompt-pack-md" ? "已导出 Prompt 护栏参考包 Markdown。" : format === "rule-spec" ? "已导出分级规则工程规范 JSON（含离线回测摘要）。" : "已导出分类规则当前筛选范围（全部页）。");
      } finally { state.exporting = false; button.disabled = false; }
      return true;
    }
    if ((d.knowledgeTab || d.knowledgeRulePage || d.knowledgePage || ["reset","reset-rules","reset-taxonomy","reset-analytics"].includes(d.knowledgeAction)) && ctx.discardFilters?.() === false) return true;
    if (d.knowledgeTab || d.knowledgeRulePage || d.knowledgePage || d.knowledgePair || d.knowledgeAction) cancelDetails();
    if (d.knowledgeTab) { state.tab = ["items","rules","analytics","overview","taxonomy"].includes(d.knowledgeTab) ? d.knowledgeTab : "items"; await ctx.refresh(); return true; }
    if (d.knowledgeRulePage) { state.rulePage = Math.max(1,state.rulePage + Number(d.knowledgeRulePage)); await ctx.refresh(); return true; }
    if (d.knowledgePage) { state.page = Math.max(1,state.page + Number(d.knowledgePage)); await ctx.refresh(); return true; }
    if (d.knowledgeItem) { await openDetail(`/api/knowledge/items/${encodeURIComponent(d.knowledgeItem)}`,"研究知识详情与复核",itemDetail,ctx); return true; }
    if (d.knowledgeRule) { await openDetail(`/api/knowledge/rules/${encodeURIComponent(d.knowledgeRule)}`,"分类规则与支持依据",ruleDetail,ctx); return true; }
    if (d.knowledgePair) {
      openEditor(ctx,"创建覆盖补充计划",`<form id="knowledge-gap-plan"><fieldset class="form-section"><legend>补充采集范围</legend>${input("pair","语言对",d.knowledgePair,'required readonly')}<label>采集方式<select name="use_llm"><option value="false">免模型采集</option><option value="true">API 辅助提取</option></select></label><p class="form-note">保存关闭定时的新计划，按该语言对和知识分类补充搜索词。API 模式仍需配置提取模型；本操作不会立即联网。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button class="primary" type="submit">创建手动计划</button></div></form>`);
      return true;
    }
    const action = d.knowledgeAction;
    if (!action) return false;
    if (action === "reset") { state.filters = {}; state.page = 1; await ctx.refresh(); }
    else if (action === "reset-rules") { state.ruleFilters = {}; state.rulePage = 1; await ctx.refresh(); }
    else if (action === "reset-analytics") { state.analyticsFilters = {}; state.benchmark = null; state.challengeSeeds = null; state.semanticEval = null; state.activeProbe = null; await ctx.refresh(); }
    else if (action === "open-semantic-eval") { openEditor(ctx,"语义层质检",semanticEvalFormHtml()); }
    else if (action === "open-active-probe") { openEditor(ctx,"主动对抗探针",activeProbeFormHtml()); }
    else if (action === "open-media-extract") { openEditor(ctx,"PDF / 截图 OCR 提取",mediaExtractFormHtml()); }
    else if (action === "run-benchmark") {
      button.disabled = true;
      try {
        const af = state.analyticsFilters || {};
        state.benchmark = await ctx.api("/api/knowledge/benchmark","POST",{
          only_active: false, only_reviewed: af.scope === "reviewed",
          pair: af.pair || "", domain: af.domain || "",
        });
        const s = state.benchmark.summary || {};
        ctx.notice?.(`全库回归评测完成：评估 ${s.evaluated_bad ?? 0} 条错译，漏检 ${s.missed_errors ?? 0} 条，漏检热点 ${(state.benchmark.fn_hotspots || []).length} 组。`);
        await ctx.refresh();
      } finally { button.disabled = false; }
    }
    else if (action === "blindspot-plan") {
      button.disabled = true;
      try {
        const af = state.analyticsFilters || {};
        const plan = await ctx.api("/api/knowledge/blindspot-plan","POST",{
          pair: d.pair || af.pair || "",
          taxonomy_code: d.code || "",
          domain: d.domain || af.domain || "",
          search: "github_issues",
          use_llm: false,
        });
        invalidate();
        ctx.notice?.(`已按盲区创建手动采集计划“${plan.name || ""}”（未自动联网），请到采集计划检查后运行。`);
        await ctx.refresh();
      } finally { button.disabled = false; }
    }
    else if (action === "generate-seeds") {
      button.disabled = true;
      try {
        const af = state.analyticsFilters || {};
        state.challengeSeeds = await ctx.api("/api/knowledge/challenge-seeds","POST",{
          pair: af.pair || "", taxonomy_code: "", limit: 30, format: "json",
        });
        ctx.notice?.(`已生成 ${state.challengeSeeds.count ?? 0} 条纯本地对抗测试种子（synthetic=true）。`);
        await ctx.refresh();
      } finally { button.disabled = false; }
    }
    else if (action === "reset-taxonomy") { state.taxonomyQuery = ""; await ctx.refresh(); }
    else if (action === "add-observed") { openEditor(ctx,"录入实测 LLM 错译",observedFormHtml()); }
    else if (action === "dry-run-rule") {
      const form = button.closest("form"), detector = detectorFromForm(new FormData(form));
      if (!detector) throw new Error("请先选择要回测的检测器。");
      const box = form.querySelector("#rule-dry-run-result"), serial = detailSerial, edits = form.dataset.editRevision;
      const current = () => serial === detailSerial && form.isConnected !== false && edits === form.dataset.editRevision;
      button.disabled = true; box.textContent = "正在回测当前检测器…";
      try {
        const report = await ctx.api(`/api/knowledge/rules/${encodeURIComponent(form.dataset.id)}/dry-run`,"POST",{detector});
        if (current()) {
          box.innerHTML = dryRunHtml(report);
          ctx.notice?.(`离线回测完成：命中错译 ${report.caught_errors}/${report.evaluated_bad}，误报正译 ${report.false_positives}/${report.evaluated_good}。`);
        }
      } catch (error) {
        if (current()) { box.textContent = error.message; throw error; }
      } finally { button.disabled = false; }
    }
    else if (action === "source-plan-rules" || action === "source-plan-llm") {
      const result = await ctx.api("/api/knowledge/source-plan","POST",{use_llm:action === "source-plan-llm"});
      invalidate();
      ctx.notice?.(`已创建参考来源手动计划“${result.name || ""}”，请到采集计划检查预算和来源后运行。`);
      await ctx.refresh();
    }
    else if (action === "settings") openEditor(ctx,"持续整理设置",settingsHtml());
    else if (action === "organize") { await ctx.api("/api/knowledge/organize","POST",{}); invalidate(); ctx.notice?.("本地整理已完成，分类与规则草案已更新。"); await ctx.refresh(); }
    else if (action === "import") { state.preview = null; openEditor(ctx,"导入研究工作簿",importHtml()); }
    else if (action === "commit-import") {
      if (!d.previewId || state.preview?.preview_id !== d.previewId) throw new Error("导入预览已失效，请重新预览。");
      const checkEditor = ctx.trackEditor?.(button);
      button.disabled = true;
      try {
        const result = await ctx.api(`/api/knowledge/import/${encodeURIComponent(d.previewId)}/commit`,"POST",{});
        if (state.preview?.preview_id === d.previewId) state.preview = null;
        await finish(ctx,`导入已完成：新增 ${result.inserted ?? result.imported ?? 0} 条，合并 ${result.merged ?? 0} 条。条目需复核后使用。`,checkEditor);
      } finally { button.disabled = false; }
    } else return false;
    return true;
  }
  async function handleSubmit(form, ctx) {
    if (!form.id.startsWith("knowledge-")) return false;
    cancelDetails();
    const data = new FormData(form);
    const checkEditor = ctx.trackEditor?.(form);
    if (form.id === "knowledge-filters") {
      state.filters = Object.fromEntries(["q","entry_type","status","pair","domain","taxonomy_code"].map(key => [key,String(data.get(key) || "").trim()])); state.page = 1;
      clearFilterDraft();
      await ctx.refresh();
    } else if (form.id === "knowledge-rule-filters") {
      state.ruleFilters = Object.fromEntries(["q","status","pair","taxonomy_code"].map(key => [key,String(data.get(key) || "").trim()])); state.rulePage = 1; clearFilterDraft(); await ctx.refresh();
    } else if (form.id === "knowledge-analytics-filters") {
      state.analyticsFilters = Object.fromEntries(["scope","pair","domain","origin"].map(key => [key,String(data.get(key) || "").trim()]));
      clearFilterDraft(); await ctx.refresh();
    } else if (form.id === "knowledge-observed") {
      const payload = Object.fromEntries(["pair","domain","model_reported","taxonomy_code","source_text","translated_text","corrected_text","explanation","prevention","context","source_title","severity_original"].map(key => [key,String(data.get(key) || "").trim()]));
      const result = await ctx.api("/api/knowledge/observed","POST",payload);
      await finish(ctx,result.inserted ? "实测 LLM 错译已录入（待复核）。" : "实测记录已归入同原文条目，重复内容只保留一次。",checkEditor);
    } else if (form.id === "knowledge-rule-spec") {
      const payload = {
        version: Number(form.dataset.version),
        reviewer: String(data.get("reviewer") || "").trim(),
        review_note: String(data.get("review_note") || "").trim(),
        mitigation_layers: data.getAll("mitigation_layers").map(v => String(v)),
        prompt_guidance: String(data.get("prompt_guidance") || "").trim(),
        detector: detectorFromForm(data),
      };
      if (!payload.reviewer || !payload.review_note) throw new Error("保存工程规格前请填写修订人和修订说明。");
      const saved = await ctx.api(`/api/knowledge/rules/${encodeURIComponent(form.dataset.id)}/spec`,"PUT",payload);
      ctx.rememberReviewer?.(payload.reviewer);
      await finish(ctx,saved.version === payload.version ? "工程规格未变化，已保留当前规则状态。" : "规则工程规格已保存。",checkEditor,saved);
    } else if (form.id === "knowledge-taxonomy-filters") {
      state.taxonomyQuery = String(data.get("q") || "").trim(); clearFilterDraft(); await ctx.refresh();
    } else if (form.id === "knowledge-review" || form.id === "knowledge-rule-review") {
      const kind = form.id === "knowledge-review" ? "items" : "rules";
      const payload = reviewPayload(form);
      const result = await ctx.api(`/api/knowledge/${kind}/${encodeURIComponent(form.dataset.id)}`,"PUT",payload);
      ctx.rememberReviewer?.(payload.reviewer);
      const saved = result.item || result.rule || result;
      await finish(ctx,kind === "items" && payload.status === "reviewed" && saved.status === "pending" && saved.require_second_review ? "首审已记录，仍需另一位复核人完成复核。" : "复核已保存，历史记录已保留。",checkEditor,saved);
    } else if (form.id === "knowledge-settings") {
      const settings = {enabled:data.has("enabled"),interval_minutes:Number(data.get("interval_minutes")),pair_target:Number(data.get("pair_target"))};
      if (!Number.isInteger(settings.interval_minutes) || settings.interval_minutes < 15 || settings.interval_minutes > 525600 || !Number.isInteger(settings.pair_target) || settings.pair_target < 1 || settings.pair_target > 100000) throw new Error("整理间隔或覆盖目标超出允许范围。");
      await ctx.api("/api/knowledge/settings","PUT",settings); await finish(ctx,"持续整理设置已保存。",checkEditor);
    } else if (form.id === "knowledge-gap-plan") {
      const result = await ctx.api("/api/knowledge/coverage-plan","POST",{pair:String(data.get("pair") || ""),use_llm:data.get("use_llm") === "true"});
      await finish(ctx,`已创建手动采集计划${(result.plan || result).name ? `“${(result.plan || result).name}”` : ""}，请到采集计划检查来源、预算和范围后运行。`,checkEditor);
    } else if (form.id === "knowledge-import") {
      const file = form.querySelector('input[name="workbook"]').files[0];
      if (!file || !/\.(xlsx|csv|tsv|jsonl)$/i.test(file.name)) throw new Error("请选择 .xlsx 工作簿、UTF-8 .csv、UTF-8 .tsv 或 UTF-8 .jsonl 文件。");
      if (file.size > 20 * 1024 * 1024) throw new Error("文件最多 20 MB，请拆分后导入。");
      const preview = await ctx.api("/api/knowledge/import/preview","POST",{filename:file.name,content_base64:await readFile(file)});
      const owner = checkEditor?.();
      if (owner === "replaced") return true;
      if (owner === "edited") { ctx.notice?.("所选文件已更改，请重新预览。"); return true; }
      state.preview = preview; closeEditor(ctx); openEditor(ctx,"核对导入预览",previewHtml(preview));
    } else if (form.id === "knowledge-semantic-eval") {
      const payload = {
        mode: String(data.get("mode") || "gemba_mqm"),
        pair: String(data.get("pair") || "").trim(),
        limit: Number(data.get("limit") || 10),
        qe_url: String(data.get("qe_url") || "").trim(),
        qe_threshold: Number(data.get("qe_threshold") || 0.7),
        include_deterministic: data.has("include_deterministic"),
      };
      state.semanticEval = await ctx.api("/api/knowledge/semantic-eval","POST",payload);
      await finish(ctx,semanticSummary(state.semanticEval),checkEditor);
    } else if (form.id === "knowledge-active-probe") {
      const models = String(data.get("models") || "").split(/[\r\n,，]+/).map(s => s.trim()).filter(Boolean);
      if (!models.length) throw new Error("请至少填写 1 个待探测模型名称。");
      if (models.length > 4) throw new Error(`当前填写了 ${models.length} 个模型，每次最多支持 4 个。请删除多余模型后重新执行。`);
      const payload = {
        pair: String(data.get("pair") || "").trim(),
        limit: Number(data.get("limit") || 5),
        targets: models.map(model => ({model})),
        disagreement_threshold: Number(data.get("disagreement_threshold") || 0.45),
        run_semantic_judge: data.has("run_semantic_judge"),
        save_observed: data.has("save_observed"),
      };
      state.activeProbe = await ctx.api("/api/knowledge/active-probe","POST",payload);
      await finish(ctx,probeSummary(state.activeProbe),checkEditor);
    } else if (form.id === "knowledge-media-extract") {
      const file = form.querySelector('input[name="mediafile"]').files[0];
      if (!file || !/\.(pdf|png|jpe?g|webp|bmp)$/i.test(file.name)) throw new Error("请选择 .pdf 或 .png / .jpg / .webp / .bmp 文件。");
      const isPdf = /\.pdf$/i.test(file.name);
      const maxMiB = isPdf ? 12 : 8;
      if (file.size > maxMiB * 1024 * 1024) throw new Error(`${isPdf ? "PDF" : "图片"}文件不能超过 ${maxMiB} MiB。`);
      const b64 = await readFile(file);
      const res = isPdf
        ? await ctx.api("/api/media/extract-pdf","POST",{filename:file.name,content_base64:b64,max_pages:25})
        : await ctx.api("/api/media/ocr","POST",{filename:file.name,content_base64:b64,mode:String(data.get("ocr_mode") || "auto")});
      const box = form.querySelector("#media-extract-result");
      if (box) {
        box.innerHTML = `<div class="evidence"><strong>提取完成（${escape(res.extractor || "")}）</strong><p>识别到结构化候选 ${escape(res.candidate_count ?? 0)} 条${res.page_count ? ` · 共 ${escape(res.page_count)} 页（表格 ${escape(res.tables_found ?? 0)} 个）` : ""}</p><p class="form-note">${escape(res.honesty || "")}</p><pre class="source-text">${escape(short(res.text || "", 2000))}</pre></div>`;
      }
      ctx.notice?.(`媒体提取完成（${res.extractor || ""}）：识别候选 ${res.candidate_count ?? 0} 条。`);
    } else return false;
    return true;
  }
  function reset() { invalidate(); state.tab = "items"; state.filters = {}; state.page = 1; state.ruleFilters = {}; state.rulePage = 1; state.analyticsFilters = {}; state.taxonomyQuery = ""; state.dashboard = null; state.preview = null; state.benchmark = null; state.challengeSeeds = null; state.semanticEval = null; state.activeProbe = null; state.filtersDirty = false; }
  return {render,renderView,handleClick,handleSubmit,exportUrl,ruleExportUrl,itemDetail,ruleDetail,reviewPayload,invalidate,cancelDetails,reset,updateFilterDraft,hasFilterDraft:() => state.filtersDirty,clearFilterDraft};
})();
if (typeof window !== "undefined") window.TEKnowledge = TEKnowledge;
if (typeof module !== "undefined" && module.exports) module.exports = TEKnowledge;
