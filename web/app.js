/* No external scripts, no remote HTML rendering. */
"use strict";

const TE = (() => {
  const {escape, safeUrl} = typeof TECommon !== "undefined" ? TECommon : require("./common.js");
  const lines = value => [...new Set(String(value || "").split(/\r?\n/).map(x => x.trim()).filter(Boolean))];
  function aiCollectionPlan(defaults) {
    return {...defaults, name:"AI / MT 翻译错误 · 网络采集", enabled:false, use_llm:false,
      search:"bing_news", search_market:"en-US",
      keywords:['"AI translation" error', 'ChatGPT mistranslation', '"machine translation" error', "AI 翻译 错误", "大模型 翻译 误译"],
      origins:["ai", "mt", "mixed"], include_unknown_scope:true, include_unknown_date:true,
      max_pages:10, max_cases:30, max_llm_calls:3};
  }
  function planPayload(form) {
    const data = new FormData(form), result = {};
    for (const name of ["name", "search", "search_market"]) result[name] = data.get(name) || "";
    for (const name of ["keywords", "language_pairs", "regions", "feed_urls", "page_urls", "include_domains", "exclude_domains", "exclude_keywords"]) result[name] = lines(data.get(name));
    for (const name of ["content_types", "origins"]) result[name] = data.getAll(name);
    for (const name of ["enabled", "include_unknown_scope", "include_unknown_date", "revisit"]) result[name] = data.has(name);
    result.use_llm = data.get("use_llm") === "true";
    for (const name of ["interval_minutes", "lookback_days", "max_pages", "max_cases", "request_delay", "max_llm_calls"]) result[name] = Number(data.get(name));
    for (const name of ["start_date", "end_date"]) result[name] = data.get(name) || null;
    return result;
  }
  // Match Python str.split() so readiness and source lookup use the backend's whitespace rules.
  const whitespace = "\\t-\\r\\u001c-\\u0020\\u0085\\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
  const normalized = value => String(value ?? "").split(new RegExp("[" + whitespace + "]+")).filter(Boolean).join(" ");
  function trainingBlockers(c) {
    const reasons = [];
    if (c.instance_kind === "production") reasons.push("生产实例不进入训练");
    if (c.status !== "verified") reasons.push("尚未人工复核");
    if (!normalized(c.corrected_text)) reasons.push("未填写正确译文");
    else if (normalized(c.corrected_text) === normalized(c.translated_text)) reasons.push("正确译文与错误译文相同");
    if ([c.source_lang, c.target_lang].some(value => !value || value === "unknown")) reasons.push("语言对未知");
    return reasons;
  }
  function reviewMissing(c, priorStatus="") {
    const missing = [];
    for (const [key, label] of [["reviewer","复核人"],["error_analysis","错误原因分析"],["prevention","预防建议"]]) {
      if (!normalized(c[key])) missing.push(label);
    }
    if ([c.source_lang,c.target_lang].some(value => !value || value === "unknown")) missing.push("已知语言对");
    if ((c.status === "rejected" || priorStatus === "verified" && c.status === "verified") && !normalized(c.review_note)) missing.push("本次复核说明");
    return missing;
  }
  function highlightText(text, query) {
    text = String(text || "");
    const needle = normalized(query);
    if (!needle) return {html:escape(text), count:0, shown:0};
    // Token spans replace a per-character index. A collapsed space still covers
    // the original whitespace between tokens, so highlights stay exact.
    const tokens = [], parts = [];
    let normLength = 0;
    for (const match of text.matchAll(new RegExp("[^" + whitespace + "]+", "g"))) {
      if (parts.length) { parts.push(" "); normLength += 1; }
      tokens.push({normStart:normLength, origStart:match.index, length:match[0].length});
      parts.push(match[0]);
      normLength += match[0].length;
    }
    const documentText = parts.join("");
    function locate(index) {
      let lo = 0, hi = tokens.length - 1;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1, token = tokens[mid];
        if (index < token.normStart) {
          if (index === token.normStart - 1 && mid > 0) {
            const prev = tokens[mid - 1];
            return [prev.origStart + prev.length, token.origStart];
          }
          hi = mid - 1;
        } else if (index >= token.normStart + token.length) lo = mid + 1;
        else {
          const at = token.origStart + (index - token.normStart);
          return [at, at + 1];
        }
      }
      return [0, 0];
    }
    const ranges = [];
    let from = 0, found, count = 0;
    while ((found = documentText.indexOf(needle, from)) !== -1) {
      count++;
      if (ranges.length < 100) {
        const start = locate(found), end = locate(found + needle.length - 1);
        ranges.push([start[0], end[1]]);
      }
      from = found + needle.length;
    }
    let html = "", cursor = 0;
    ranges.forEach(([start,end], i) => {
      html += escape(text.slice(cursor,start)) + `<mark id="source-match-${i + 1}">${escape(text.slice(start,end))}</mark>`;
      cursor = end;
    });
    return {html:html + escape(text.slice(cursor)), count, shown:ranges.length};
  }
  function runProgress(run) {
    const c = run.counts || {};
    const snap = run.plan_snapshot || {};
    if (snap.quick_collect) {
      const mode = snap.stop_mode || "either";
      const goal = mode === "cases" ? `目标 ${snap.max_cases || 5} 条`
        : mode === "duration" ? `限时 ${snap.max_duration_seconds || 120} 秒`
        : `目标 ${snap.max_cases || 5} 条 / 限时 ${snap.max_duration_seconds || 120} 秒`;
      const started = Number(snap.started_ms) || Date.parse(run.started);
      const elapsed = started ? Math.max(0, Math.round((Date.now() - started) / 1000)) : 0;
      const counts = `新案例 ${c.new_cases || 0} · 合并 ${c.duplicates || 0} · 引用 ${c.discovered || 0} · 模型调用 ${c.llm_calls || 0} · 失败 ${c.errors || 0}`;
      return ["queued", "running"].includes(run.status)
        ? `${run.status === "queued" ? "快速采集排队中" : "模型快速采集中"}（${goal}${elapsed ? ` · 已耗时 ${elapsed} 秒` : ""}）：${counts}`
        : `快速采集（${goal}）：${counts}`;
    }
    const counts = `发现 ${c.discovered || 0} · 读取 ${c.fetched || 0} · 新案例 ${c.new_cases || 0} · 线索 ${c.leads || 0} · 失败 ${c.errors || 0}`;
    return ["queued", "running"].includes(run.status) ? `进行中（任务 #${String(run.id || "").slice(0, 8)}）：${counts}` : `本轮：${counts}`;
  }
  function activeRun(runs, planId) {
    return (runs || []).find(r => r.plan_id === planId && ["queued", "running"].includes(r.status));
  }
  function redactionSummary(redactions=[]) {
    const counts = {};
    for (const item of redactions) counts[item.kind] = (counts[item.kind] || 0) + 1;
    return Object.entries(counts).map(([kind, n]) => `${kind} ×${n}`).join(" · ");
  }
  return {escape, lines, safeUrl, planPayload, aiCollectionPlan, normalized, trainingBlockers, reviewMissing, highlightText, runProgress, activeRun, redactionSummary};
})();

if (typeof module !== "undefined") module.exports = TE;

if (typeof document !== "undefined") {
  const {escape: e, safeUrl, planPayload, trainingBlockers, reviewMissing, highlightText, runProgress, activeRun, redactionSummary} = TE;
  const $ = selector => document.querySelector(selector);
  const state = {view:"overview", boot:null, dashboard:null, filters:{}, casePage:1, articlePage:1, articleStatus:"", articlePlan:"", articleRun:"", serial:0,
    filtersDirty:false, settingsDirty:false, editorDirty:false, articleDirty:false, activeCase:null, activeArticle:null, queue:null,
    selected:new Set(), pageIds:[], caseTotal:0, exporting:false, activeRuns:new Set(), doneNotified:new Set(),
    productionPreview:null, productionNames:[], productionItems:null};
  let refreshController = null;
  let editorEditRevision = 0, productionRevision = 0, productionListSerial = 0, settingsRevision = 0;
  // Last markup written to #content; lets the periodic poll skip identical re-renders.
  let renderedView = "", renderedHtml = null;
  const viewNames = {overview:"概览", cases:"案例库", articles:"来源与线索", plans:"采集计划", runs:"运行记录", settings:"提取模型", knowledge:"知识整理"};
  const runNames = {queued:"排队中", running:"采集中", completed:"已完成", completed_with_errors:"完成 · 部分失败", cancelled:"已取消", interrupted:"已中断", failed:"失败"};
  const articleNames = {collected:"已提取案例", lead:"待补充线索", out_of_scope:"范围外", error:"读取失败", extract_error:"提取未完成"};
  const analysisNames = {source:"含来源分析引文", suggestion:"自动建议 · 未核实", manual:"人工分析"};
  const methodNames = {structured:"结构化 / 标注规则", llm:"LLM 提取", manual:"人工补录"};
  const productionApprovals = {pending:"待复核", approved:"已核对", archived:"已归档"};
  const caseKeys = ["source_lang","target_lang","region","content_type","translation_origin","tool_name","model_name","source_text","translated_text","corrected_text","error_type","severity","error_analysis","prevention","evidence_quote","attribution_quote","analysis_quote","context","prev_context","next_context"];
  const defaultSeverities = {unknown:"未知", minor:"轻微", major:"重大", critical:"严重"};
  const time = value => value ? new Date(value).toLocaleString("zh-CN", {hour12:false}) : "—";
  const short = (value, max=145) => String(value || "").length > max ? String(value).slice(0,max) + "…" : String(value || "");
  const badge = (value, labels) => `<span class="badge ${e(value)}">${e(labels[value] || value)}</span>`;
  const link = (url, title) => safeUrl(url) ? `<a href="${e(safeUrl(url))}" target="_blank" rel="noopener noreferrer">${e(title || url)} ↗</a>` : e(title || "无有效网址");
  const options = (mapping, selected="", empty="不限") => `${empty !== null ? `<option value="">${e(empty)}</option>` : ""}${Object.entries(mapping).map(([k,v]) => `<option value="${e(k)}"${k === selected ? " selected" : ""}>${e(v)}</option>`).join("")}`;
  const input = (name, title, value="", type="text", attrs="") => `<label>${e(title)}<input name="${e(name)}" type="${type}" value="${e(value)}" ${attrs}></label>`;
  const textarea = (name, title, value="", rows=3, attrs="") => `<label>${e(title)}<textarea name="${e(name)}" rows="${rows}" ${attrs}>${e(value)}</textarea></label>`;
  const select = (name, title, map, value="", empty="不限") => `<label>${e(title)}<select name="${e(name)}">${options(map,value,empty)}</select></label>`;
  const check = (name, title, value=false) => `<label class="check"><input type="checkbox" name="${e(name)}"${value ? " checked" : ""}>${e(title)}</label>`;
  const checks = (name, map, values) => `<div class="checks">${Object.entries(map).map(([k,v]) => `<label class="check"><input type="checkbox" name="${e(name)}" value="${e(k)}"${values.includes(k) ? " checked" : ""}>${e(v)}</label>`).join("")}</div>`;
  const empty = (title, text, action="") => `<div class="empty"><h3>${e(title)}</h3><p>${e(text)}</p>${action ? `<div class="actions">${action}</div>` : ""}</div>`;

  function defaultReviewer() {
    try { return typeof sessionStorage !== "undefined" ? String(sessionStorage.getItem("te_last_reviewer") || "") : ""; } catch { return ""; }
  }
  function rememberReviewer(name) {
    const clean = TE.normalized(name);
    if (!clean) return;
    try { if (typeof sessionStorage !== "undefined") sessionStorage.setItem("te_last_reviewer", clean); } catch {}
  }

  async function api(path, method="GET", body, signal) {
    const response = await fetch(path, {method, signal, headers:{"Content-Type":"application/json", "X-TE-Token":state.boot?.token || ""}, ...(body === undefined ? {} : {body:JSON.stringify(body)})});
    let data;
    try {
      data = await response.json();
    } catch (error) {
      if (error.name === "AbortError") throw error;
      throw new Error(response.ok ? "服务返回了无法识别的响应，请刷新页面。" : "请求失败，服务返回了非 JSON 响应。");
    }
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : Array.isArray(data.detail) ? data.detail.map(item => item.msg?.replace(/^Value error, /, "") || "填写内容无效").join("；") : "请求失败，请检查填写内容。");
    return data;
  }

  async function downloadFile(path, filename, fallbackError="导出失败，请稍后重试。") {
    const response = await fetch(path, {headers: {"X-TE-Token": state.boot?.token || ""}});
    if (!response.ok) {
      let message = fallbackError;
      try { const data = await response.json(); if (typeof data.detail === "string") message = data.detail; } catch {}
      throw new Error(message);
    }
    const blob = await response.blob(), url = URL.createObjectURL(blob), a = document.createElement("a");
    a.href = url; a.download = filename;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }

  function notice(message, error=false) {
    const box = $("#notice"); box.textContent = message; box.hidden = !message; box.classList.toggle("error", error);
  }
  function retainedDraft(form, message, detail="保存期间的新修改已保留，尚未保存；请核对后再次保存。") {
    const text = message + detail;
    notice(text);
    // The page-level notice is behind the modal while edits are retained.
    const footer = form?.querySelector(".form-footer");
    if (!footer) return;
    form.querySelector(".draft-saved")?.remove();
    const note = document.createElement("div");
    note.className = "help-box draft-saved";
    note.setAttribute("role","status");
    note.textContent = text;
    footer.before(note);
  }
  function finishEditorSave(form, tracked, saved, message) {
    const result = tracked(saved);
    if (result === "replaced") return false;
    if (result === "edited") {
      if (form.id === "production-review-form") $("#production-review-summary").innerHTML = productionReviewSummary(saved);
      retainedDraft(form,message);
      return false;
    }
    state.editorDirty = false;
    $("#editor").close();
    notice(message);
    return true;
  }
  const knowledgeContext = {
    api,
    refresh,
    notice,
    downloadFile,
    discardFilters: discardFilterDraft,
    defaultReviewer,
    rememberReviewer,
    retainKnowledgeDraft(message, summary) {
      if (summary) $("#knowledge-review-summary").innerHTML = summary;
      const draft = document.querySelectorAll("#editor form[data-edit-revision]")[0];
      retainedDraft(draft,message,"其他修改已保留，尚未保存。");
    },
    isKnowledgeView: () => state.view === "knowledge",
    trackEditor(element) {
      const owner = detailSerial, revision = editorEditRevision, submitted = element.dataset.editRevision;
      return saved => {
        if (owner !== detailSerial || !$("#editor").open || element.isConnected === false) return "replaced";
        if (submitted === element.dataset.editRevision) delete element.dataset.editRevision;
        if (revision === editorEditRevision && !document.querySelectorAll("#editor form[data-edit-revision]").length) return "current";
        // Both the engineering and approval forms refer to the same rule version.
        if (saved?.version && saved.id === element.dataset.id) {
          element.dataset.version = String(saved.version);
          for (const sibling of document.querySelectorAll("#editor form[data-version]")) {
            if (sibling.dataset.id !== saved.id) continue;
            sibling.dataset.version = String(saved.version);
            if (sibling.id === "knowledge-rule-review") {
              // A note-only draft must not preselect an old approval after a
              // spec change. Preserve any independently chosen review status.
              const status = sibling.elements.status;
              if (!sibling.dataset.editRevision || status.value === sibling.dataset.savedStatus) status.value = saved.status;
              sibling.dataset.savedStatus = saved.status;
            }
          }
        }
        state.editorDirty = true;
        return "edited";
      };
    },
    openEditor(title, html) {
      if (!discardDraft("editor")) return false;
      detailSerial++;
      state.activeCase = null; state.queue = null; state.editorDirty = false;
      $("#editor-title").textContent = title; $("#editor-body").innerHTML = html;
      $("#editor").showModal(); return true;
    },
    closeEditor() { if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails(); $("#editor").close(); state.editorDirty = false; }
  };
  function dialogError(form, message) {
    let box = form.querySelector(".dialog-error");
    if (!box) { box = document.createElement("div"); box.className = "dialog-error"; box.setAttribute("role","alert"); form.prepend(box); }
    box.textContent = message; box.scrollIntoView({block:"nearest"});
  }
  const pendingForms = new WeakSet();
  async function submitting(form, action) {
    if (pendingForms.has(form)) return;
    pendingForms.add(form);
    const buttons = [...form.querySelectorAll('button[type="submit"]')].filter(b => !b.disabled);
    form.setAttribute("aria-busy", "true");
    buttons.forEach(b => { b.disabled = true; });
    form.querySelector(".dialog-error")?.remove();
    form.querySelector(".draft-saved")?.remove();
    try { await action(); } catch (error) {
      dialogError(form, error instanceof TypeError || error instanceof SyntaxError
        ? "未能确认提交结果，请检查本机服务和已保存记录后再试。" : error.message);
    } finally {
      pendingForms.delete(form);
      form.removeAttribute("aria-busy");
      buttons.forEach(b => { b.disabled = false; });
    }
  }
  function filterParams() { return new URLSearchParams(Object.entries(state.filters).filter(([,v]) => v)); }
  function selectionSummary() {
    const visible = state.pageIds.filter(id => state.selected.has(id)).length;
    const elsewhere = state.selected.size - visible;
    return `已选 ${state.selected.size} 条 · 本页 ${visible} 条${elsewhere ? ` · 其他页或筛选范围 ${elsewhere} 条` : ""}`;
  }
  function updateSelection() {
    const count = $("#selection-count");
    if (count) count.textContent = selectionSummary();
    document.querySelectorAll("[data-select-case]").forEach(box => {
      box.checked = state.selected.has(box.dataset.selectCase);
      box.closest("tr")?.classList.toggle("is-selected",box.checked);
    });
    document.querySelectorAll('[data-action="clear-selection"], [data-scope="selected"]').forEach(button => {
      button.disabled = !state.selected.size || state.exporting;
    });
    document.querySelectorAll('[data-action="select-page"]').forEach(button => {
      button.disabled = !state.pageIds.some(id => !state.selected.has(id)) || state.selected.size >= 200;
    });
    document.querySelectorAll('[data-export]:not([data-scope="selected"])').forEach(button => {
      button.disabled = state.exporting || !state.caseTotal;
    });
  }
  function appliedScope() {
    const names = {q:"搜索",status:"复核状态",translation_origin:"翻译归属",content_type:"内容类型",error_type:"错误类型",source_lang:"源语言",target_lang:"目标语言",region:"地区",plan_id:"采集计划",analysis_basis:"分析依据",extraction_method:"提取方式",run_id:"运行任务",start_date:"发布起日",end_date:"发布止日"};
    const maps = {status:state.boot.statuses,translation_origin:state.boot.origins,content_type:state.boot.content_types,error_type:state.boot.error_types,plan_id:Object.fromEntries(state.dashboard.plans.map(p => [p.id,p.name])),analysis_basis:analysisNames,extraction_method:methodNames};
    return Object.entries(state.filters).filter(([key,v]) => v && key !== "sort").map(([key,value]) => `${names[key] || key}：${key === "run_id" ? "#" + String(value).slice(0,8) : maps[key]?.[value] || value}`).join("；") || "全部案例";
  }
  function discardDraft(kind) {
    if (kind === "quick-jump") return true;
    const key = kind === "article-dialog" ? "articleDirty" : "editorDirty";
    if (state[key] && !confirm("有尚未保存的修改。确定放弃这些修改吗？")) return false;
    state[key] = false;
    return true;
  }
  function discardFilterDraft() {
    if (state.settingsDirty && !confirm("模型设置尚未保存。确定放弃这些修改吗？")) return false;
    const knowledgeDirty = state.view === "knowledge" && typeof TEKnowledge !== "undefined" && TEKnowledge.hasFilterDraft?.();
    if ((state.filtersDirty || knowledgeDirty) && !confirm("筛选条件尚未应用。确定放弃这些筛选修改吗？")) return false;
    state.settingsDirty = false;
    state.filtersDirty = false;
    if (knowledgeDirty) TEKnowledge.clearFilterDraft();
    return true;
  }
  function readiness(c, priorStatus, dirty=false) {
    const missing = reviewMissing(c,dirty ? priorStatus : ""), blockers = trainingBlockers(c);
    const training = blockers.length ? blockers.map(e).join("；")
      : !dirty ? "已满足训练数据导出条件；导出时仍会按来源分组并去重"
      : missing.length ? "当前译文符合导出要求；请先补齐复核信息并成功保存"
      : "成功保存复核后可导出；导出时仍会按来源分组并去重";
    return `<strong>复核检查</strong><p>${c.status === "rejected" ? (c.review_note?.trim() ? "已填写否决说明。" : "否决前请填写本次复核说明。") : missing.length ? `本次确认保存前还需：${missing.map(e).join("、")}。可先保存为待复核。` : "确认所需字段已填写，请对照正文核实内容。"}</p><p><strong>训练数据：</strong>${training}。</p>`;
  }
  function updateReadiness(form) {
    const box = form.querySelector("#review-readiness");
    if (box) box.innerHTML = readiness(Object.fromEntries(new FormData(form)),state.activeCase?.status,true);
  }
  function focusReviewEntry() {
    // Refresh replaces the initiating button. Give showModal a live return target.
    if (state.view === "cases" && !$("dialog[open]")) $('[data-action="start-review"]')?.focus?.();
  }
  async function nextPending() {
    const queue = state.queue;
    if (!queue) return;
    focusReviewEntry();
    const serial = ++detailSerial;
    let page = 1;
    while (true) {
      const params = new URLSearchParams(Object.entries(queue.filters).filter(([,v]) => v));
      params.set("page",page); params.set("page_size",100); params.set("view","ids");
      const data = await api("/api/cases?" + params);
      if (queue !== state.queue || serial !== detailSerial) return;
      const next = data.items.find(c => !queue.seen.has(c.id));
      if (next) { await openCase(next.id,true); return; }
      if (page * data.page_size >= data.total || !data.items.length) break;
      page++;
    }
    state.queue = null;
    $("#editor").close();
    notice("当前筛选范围的待复核队列已浏览完毕。保留为待复核的案例仍可稍后继续处理。");
  }
  async function startReview() {
    if (!discardFilterDraft()) return;
    state.filters = {...(state.view === "cases" ? state.filters : {}),status:"pending"}; state.casePage = 1;
    state.queue = {filters:{...state.filters},seen:new Set()};
    await navigate("cases");
    await nextPending();
  }
  async function refresh(options={}) {
    if (!renderedView) $("#content").innerHTML = '<div class="workspace-loading" role="status" aria-label="正在连接本地工作台"></div>';
    const serial = ++state.serial, view = state.view;
    refreshController?.abort();
    const controller = refreshController = new AbortController();
    const read = path => api(path, "GET", undefined, controller.signal);
    $("#content").setAttribute("aria-busy","true");
    try {
      if (!state.boot) {
        const boot = await read("/api/bootstrap");
        if (serial !== state.serial) return;
        state.boot = boot;
        notice("");
        const demo = boot.storage === "memory";
        $("#version").textContent = `v${boot.version} · ${demo ? "临时演示，重启清空" : "本机 SQLite"}`;
        $("#demo-warning").hidden = !demo;
      }
      const dashboard = await read(view === "runs" ? "/api/dashboard" : "/api/dashboard?logs=0");
      if (serial !== state.serial) return;
      state.dashboard = dashboard;
      const activeList = dashboard.runs.filter(r => ["queued","running"].includes(r.status));
      $("#worker-state").textContent = activeList.length ? `${activeList.length} 个任务进行中` : "采集器空闲";
      // Mirror the model hub's run feedback: announce once when a watched run finishes.
      const activeNow = new Set(activeList.map(r => r.id));
      for (const run of dashboard.runs) {
        if (state.activeRuns.has(run.id) && !activeNow.has(run.id) && !state.doneNotified.has(run.id)) {
          state.doneNotified.add(run.id);
          const c = run.counts || {};
          notice(`采集任务「${run.plan_name}」${runNames[run.status] || run.status}：新案例 ${c.new_cases || 0} · 线索 ${c.leads || 0} · 失败 ${c.errors || 0}。`);
        }
      }
      state.activeRuns = activeNow;
      let html;
      if (view === "cases") {
        const params = filterParams(); params.set("page",state.casePage); params.set("view","summary");
        let data = await read("/api/cases?" + params);
        if (serial !== state.serial) return;
        const lastPage = Math.max(1,Math.ceil(data.total / data.page_size));
        if (state.casePage > lastPage) {
          state.casePage = lastPage; params.set("page",lastPage);
          data = await read("/api/cases?" + params);
          if (serial !== state.serial) return;
        }
        html = renderCases(data);
      } else if (view === "articles") {
        const params = new URLSearchParams({page:state.articlePage,status:state.articleStatus,plan_id:state.articlePlan,run_id:state.articleRun});
        let data = await read("/api/articles?" + params);
        if (serial !== state.serial) return;
        const lastPage = Math.max(1,Math.ceil(data.total / data.page_size));
        if (state.articlePage > lastPage) {
          state.articlePage = lastPage; params.set("page",lastPage);
          data = await read("/api/articles?" + params);
          if (serial !== state.serial) return;
        }
        html = renderArticles(data);
      } else if (view === "knowledge" && typeof TEKnowledge !== "undefined") {
        html = await TEKnowledge.renderView(api, controller.signal, options.keepKnowledgeDetail);
      } else if (view === "settings") {
        const settings = await read("/api/settings");
        if (serial !== state.serial || state.settingsDirty) return;
        state.boot.settings = settings; html = renderSettings();
      } else if (view === "plans") html = renderPlans();
      else if (view === "runs") html = renderRuns();
      else html = renderOverview() + (state.boot.storage === "sqlite" ? sourceOutcomesPanel() : "");
      if (serial !== state.serial) return;
      // A background poll that would produce identical markup leaves the DOM alone,
      // so scroll position and focus survive the 7-second tick.
      if (!(options.poll && view === renderedView && html === renderedHtml)) {
        // Keep raw production input in its original DOM nodes during case-only
        // refreshes. Never serialize it into the generated markup or storage.
        const production = renderedView === "cases" && view === "cases" ? $("#production-text")?.closest?.("details") : null;
        if (renderedView === "cases" && !production) invalidateProductionPreview();
        $("#content").innerHTML = html;
        if (production) {
          const next = $("#production-text").closest("details");
          production.querySelector("summary").textContent = next.querySelector("summary").textContent;
          next.replaceWith(production);
        }
        renderedView = view; renderedHtml = html;
      }
      if (view === "cases") {
        state.filtersDirty = false; updateSelection();
        if ($("#editor").open && state.activeCase && !state.queue) $("#case-navigation").innerHTML = reviewNavigation(state.activeCase);
      }
    } catch (error) {
      if (serial !== state.serial || error.name === "AbortError") return;
      if (!renderedView) {
        const reason = error.message?.includes("无法识别") ? "无法识别服务返回的内容，请检查本机服务版本。" : "请确认本机服务已启动。";
        $("#content").innerHTML = `<div class="empty" role="alert"><h2>无法读取工作台</h2><p>${reason}</p><button type="button" class="primary" id="retry-load">重试</button></div>`;
      } else {
        notice(error instanceof TypeError || error instanceof SyntaxError
          ? "未能刷新，请检查本机服务后重试。" : error.message, true);
      }
    }
    finally {
      if (serial === state.serial) {
        refreshController = null;
        $("#content").setAttribute("aria-busy","false");
      }
    }
  }
  async function navigate(view) {
    detailSerial++;
    if (view !== "cases") state.queue = null;
    if (typeof TEKnowledge !== "undefined" && (state.view === "knowledge" || view === "knowledge")) TEKnowledge.invalidate();
    state.view = view; $("#page-title").textContent = viewNames[view];
    document.querySelectorAll("[data-view]").forEach(button => button.classList.toggle("active",button.dataset.view === view));
    await refresh();
  }
  function sourceOutcomesPanel() {
    return `<section class="panel"><div class="panel-head"><h3>来源复核转化</h3>
      <button type="button" data-action="source-outcomes" aria-controls="source-outcomes">统计来源</button></div>
      <div id="source-outcomes" class="panel-body" aria-live="polite">按网站统计已读取正文、形成案例、通过复核的网页数。仅在点击时计算。</div></section>`;
  }
  async function showSourceOutcomes() {
    const target = $("#source-outcomes");
    const result = await api("/api/analytics/sources");
    if (target !== $("#source-outcomes")) return;
    if (!result.items.length) {
      target.textContent = "尚未读取公开网页正文。采集后可在这里比较各网站的复核转化率。";
      return;
    }
    const rows = result.items.map(row => `<tr><th scope="row">${e(row.host)}</th>
      <td>${row.pages}</td><td>${row.with_cases}</td><td>${row.verified}</td>
      <td>${(100 * row.verified / row.pages).toFixed(1)}%</td></tr>`).join("");
    target.innerHTML = `<div class="table-wrap"><table><thead><tr><th>来源网站</th><th>读取正文</th>
      <th>形成案例</th><th>通过复核</th><th>转化率</th></tr></thead><tbody>${rows}</tbody></table></div>
      <p class="form-note">共 ${result.total} 个网站，按读取量展示前 20 个。相同网址多次读取只算一页。
      转化率 = 至少一条案例通过复核的网页数 ÷ 读取正文的网页数。合并案例的每个证据网址均计入。复核后可重新统计。</p>`;
  }
  function renderOverview() {
    const {stats, plans, runs} = state.dashboard;
    const statsHtml = [["累计案例",stats.cases,"保留证据与来源"],["待复核",stats.statuses.pending || 0,"自动收集为候选案例"],["已复核",stats.statuses.verified || 0,"可用于确认后的分析"],["来源快照",stats.articles,"正文与采集时间可追溯"]].map(([title,n,desc]) => `<div class="stat">${e(title)}<strong>${n}</strong><span>${e(desc)}</span></div>`).join("");
    const categories = Object.entries(stats.categories).sort((a,b) => b[1]-a[1]);
    const max = Math.max(1,...categories.map(([,n]) => n));
    return `<div class="stats">${statsHtml}</div><section class="panel intro"><h2>把真实错译，积累为可追溯的改进依据</h2><p>发现公开来源，收集双语错误与分析，沉淀用于 QA 规则、评测和模型优化的案例数据。</p><div class="actions"><button type="button" class="primary" data-action="quick-collect">模型快速采集</button><button class="primary" data-action="new-plan" data-mode="ai">新建 AI 错译采集</button><button data-action="new-plan" data-mode="rules">新建免模型采集</button><button data-action="new-plan" data-mode="llm">新建 API 辅助采集</button><button class="primary" data-action="start-review">开始复核（${stats.statuses.pending || 0}）</button><button data-go="cases">浏览案例库</button><button data-go="settings">配置提取模型</button><button type="button" data-action="verify-health">数据与契约自检</button></div><div class="steps"><div><b>01 · 定义范围</b><span>语言对、地区、内容类型、来源与频率</span></div><div><b>02 · 收集证据</b><span>RSS / 搜索发现；规则、表格或 LLM 提取</span></div><div><b>03 · 复核与复用</b><span>研究 CSV / JSONL；核查清单与已复核训练集</span></div></div></section><div class="two-col"><section class="panel"><div class="panel-head"><h3>错误类型分布</h3><small>不含已否决案例</small></div><div class="panel-body">${categories.length ? categories.map(([k,n]) => `<div class="bar-row"><span>${e(state.boot.error_types[k] || k)}</span><span class="bar-track"><meter min="0" max="${max}" value="${n}">${n}</meter></span><b>${n}</b></div>`).join("") : empty("等待第一批案例","保存计划后，点击“立即采集”。")}</div></section><section class="panel"><div class="panel-head"><h3>采集动态</h3><button data-go="runs">全部记录</button></div><div class="panel-body"><p>${plans.filter(p => p.enabled).length} 个定时计划已开启 · ${plans.length} 个计划${stats.production_instances ? ` · ${stats.production_instances} 条生产脱敏记录` : ""}</p><p class="form-note">定时任务仅在本工具运行时执行；重启后只补一轮到期任务。</p>${runs.slice(0,3).map(r => `<div class="evidence"><div class="pill-line">${badge(r.status,runNames)}<b>${e(r.plan_name)}</b>${["queued","running"].includes(r.status) ? `<button class="danger" data-cancel="${e(r.id)}"${r.cancel_requested ? " disabled" : ""}>${r.cancel_requested ? "等待停止…" : "取消任务"}</button>` : ""}</div><span class="muted">${time(r.created)} · ${e(runProgress(r))}</span></div>`).join("") || `<p class="muted">暂未运行采集任务。</p>`}</div></section></div><div class="help-box"><strong>数据口径</strong>　来源未披露的工具、模型及翻译归属保留未知。来源分析引文、自动建议和人工分析分别标记。新闻报道日期不等同于错误发生日期；采集时间也不会代替发布日期。</div>`;
  }
  function renderProductionList() {
    if (!state.productionItems) return "";
    const {items=[], counts={}} = state.productionItems;
    if (!items.length) return '<p class="form-note section-gap">当前尚无已保存的生产脱敏实例。</p>';
    return `<div class="section-gap"><p class="form-note">共 ${e(counts.total || items.length)} 条（待复核 ${e(counts.pending || 0)} · 已核对 ${e(counts.approved || 0)} · 已归档 ${e(counts.archived || 0)}）。已归档记录不导出到人工清单。</p><div class="table-wrap"><table><thead><tr><th>状态</th><th>语言对</th><th>脱敏后内容</th><th>复核信息</th><th>操作</th></tr></thead><tbody>${items.map(item => `<tr><td>${badge(item.approval || "pending",productionApprovals)}</td><td class="nowrap">${e(item.language_pair || "未指定")}</td><td class="pair-text">${e(short(item.text,180))}</td><td class="cell-meta">${e(item.reviewer ? `${item.reviewer} · v${item.version || 1}` : `v${item.version || 1}`)}${item.review_note ? `<div>${e(short(item.review_note,80))}</div>` : ""}</td><td><button type="button" data-production-review="${e(item.id)}">核对 / 归档</button></td></tr>`).join("")}</tbody></table></div></div>`;
  }
  function renderCases(data) {
    const f = state.filters, b = state.boot;
    const planMap = Object.fromEntries(state.dashboard.plans.map(p => [p.id,p.name]));
    state.pageIds = data.items.map(c => c.id); state.caseTotal = data.total;
    const advanced = ["translation_origin","content_type","error_type","analysis_basis","extraction_method","region","plan_id","start_date","end_date"].filter(key => f[key]).length;
    const queueButtons = [["pending","待复核"],["verified","已复核"],["","全部状态"]].map(([value,label]) => `<button data-status-filter="${value}" aria-pressed="${(f.status || "") === value}">${label}</button>`).join("");
    const prodCount = state.dashboard.stats.production_instances || 0;
    return `<section class="panel case-tools"><div class="panel-body">
      <div class="actions queue-actions">${queueButtons}<button class="primary" data-action="start-review">开始连续复核</button></div>
      <form id="case-filters">
        <div class="case-primary-filters">
          <div class="wide">${input("q","搜索双语文本 / 分析建议 / 来源",f.q || "","search")}</div>
          ${select("status","复核状态",b.statuses,f.status)}
          ${input("source_lang","源语言代码",f.source_lang || "","text",'placeholder="如 en（匹配 en-US）" title="语言代码及地区子标签匹配"')}
          ${input("target_lang","目标语言代码",f.target_lang || "","text",'placeholder="如 zh（匹配 zh-CN）" title="语言代码及地区子标签匹配"')}
          ${select("sort","排序",{collected:"采集时间（新→旧）",published_desc:"发布日期（新→旧）",published_asc:"发布日期（旧→新）"},f.sort || "collected",null)}
        </div>
        <details class="advanced-filters"${advanced ? " open" : ""}><summary>更多筛选${advanced ? ` · 已应用 ${advanced} 项` : " · 类型、来源、日期等"}</summary>
          <div class="filter-grid">
            ${select("translation_origin","翻译归属",b.origins,f.translation_origin)}${select("content_type","内容类型",b.content_types,f.content_type)}
            ${select("error_type","错误类型",b.error_types,f.error_type)}${select("analysis_basis","分析依据",analysisNames,f.analysis_basis)}
            ${select("extraction_method","提取方式",methodNames,f.extraction_method)}${input("region","地区（精确匹配）",f.region || "")}
            ${select("plan_id","采集计划",planMap,f.plan_id)}${input("start_date","发布日期起",f.start_date || "","date")}${input("end_date","发布日期止",f.end_date || "","date")}
          </div>
        </details>
        <div class="filter-actions"><div class="actions"><button type="submit" class="primary">筛选</button><button type="button" data-action="reset-filters">重置</button><span class="muted">${data.total} 条案例</span></div></div>
      </form>
      <div class="applied-scope"><strong>已应用范围：</strong>${e(appliedScope())}${f.run_id ? ` <button type="button" data-action="clear-run-filter">清除任务筛选</button>` : ""}<p id="filter-draft-note" role="status" hidden>筛选条件已修改，尚未应用。请先点击“筛选”，再导出当前范围或开始复核；排序将一并应用。</p></div>
    </div></section>
    <section class="panel scope-export"><details><summary>导出当前筛选范围 · 共 ${data.total} 条（全部页）</summary><div class="actions"><button type="button" data-export="csv">导出 CSV</button><button type="button" data-export="jsonl">导出 JSONL</button><button type="button" data-export="eval-pairs">对比回归评测集 JSONL</button><button type="button" data-export="dpo">导出 DPO 偏好对 JSONL</button><button type="button" data-export="training">训练数据 ZIP</button></div><p class="form-note">范围：${e(appliedScope())}。此处导出包含全部页，不受勾选影响。CSV 适合表格分析，JSONL 保留完整来源证据，对比回归评测集输出已复核的（原文 / 错译 / 正译）对照用于验证规则与 Prompt 改进，DPO 偏好对与训练 ZIP 均仅纳入已复核、语言对已知且正确译文与错译不同的非生产案例，并按来源连通分组防泄漏。</p></details>
    <details${state.productionItems ? " open" : ""}><summary>导入生产实例${prodCount ? ` · 已存 ${prodCount} 条` : ""}</summary><p class="form-note">先看脱敏预览（遮住密钥、邮箱、本机 / 共享路径与指定客户名），确认后才写入；修改正文或客户名需重新预览。生产实例不进入训练导出；导出的清单用途是人工清单，不能据此自动判定。默认不监听文件夹。</p><div class="production-grid"><label>正文<textarea id="production-text" rows="4" placeholder="粘贴脱敏前的交付问题、错译说明或核查要点"></textarea></label><div><label>语言对（可选）<input id="production-pair" type="text" placeholder="如 en>zh"></label><label class="section-gap">要遮住的客户名（一行一个，不分大小写）<textarea id="production-names" rows="2"></textarea></label></div></div><div class="actions"><button type="button" data-action="production-preview">预览脱敏</button><button type="button" data-action="production-commit">确认写入</button><button type="button" data-action="production-checklist">导出人工清单</button><button type="button" data-action="production-checklist-approved">仅导出已核对清单</button><button type="button" data-action="production-list">管理已存记录${prodCount ? `（${prodCount}）` : ""}</button></div><pre id="production-preview" class="form-note production-preview-box" hidden></pre><div id="production-list-box">${renderProductionList()}</div></details></section>
    <section class="panel case-results">
      <div class="selection-bar"><div class="actions"><strong id="selection-count" role="status" aria-live="polite">${selectionSummary()}</strong><button type="button" data-action="select-page">全选本页</button><button type="button" data-action="clear-selection"${state.selected.size ? "" : " disabled"}>清除选择</button></div>
        <div class="actions"><button type="button" data-export="csv" data-scope="selected"${state.selected.size ? "" : " disabled"}>导出选中 CSV</button><button type="button" data-export="jsonl" data-scope="selected"${state.selected.size ? "" : " disabled"}>导出选中 JSONL</button></div>
        <p class="selection-note">勾选跨页保留，切换筛选不清除；导出选中包含全部勾选案例，最多 200 条。</p>
      </div>
      ${data.items.length ? `<div class="table-wrap"><table><thead><tr><th><span class="sr-only">选择</span></th><th>语言对 / 内容</th><th>原文 → 错误译文</th><th>错误 / 翻译归属</th><th>来源 / 日期</th><th>状态</th><th><span class="sr-only">操作</span></th></tr></thead><tbody>${data.items.map(c => `<tr${state.selected.has(c.id) ? ' class="is-selected"' : ""}><td><label class="check"><input type="checkbox" data-select-case="${e(c.id)}"${state.selected.has(c.id) ? " checked" : ""} aria-label="选择案例：${e(short(c.source_text,60))}"></label></td><td class="nowrap"><b>${e(c.source_lang)} → ${e(c.target_lang)}</b><div class="cell-meta">${e(b.content_types[c.content_type])} · ${e(c.region === "unknown" ? "地区未知" : c.region)}</div></td><td><div class="pair-text">${e(short(c.source_text))}<div class="target">${e(short(c.translated_text))}</div></div></td><td>${e(b.error_types[c.error_type])}<div class="cell-meta">${e(b.origins[c.translation_origin])}</div><div class="cell-meta">${e([c.tool_name,c.model_name].filter(Boolean).join(" / ") || "工具 / 模型未披露")}</div></td><td><div class="cell-title">${link(c.source_url,short(c.source_title,75))}</div><div class="cell-meta">${e(c.published_date || "发布日期未知")} · ${e(c.evidence_count ?? c.evidence?.length ?? 0)} 份证据</div></td><td>${badge(c.status,b.statuses)}<div class="cell-meta">${e(analysisNames[c.analysis_basis])}</div>${c.status === "verified" ? `<div class="cell-meta">${trainingBlockers(c).length ? "训练待补：" + e(trainingBlockers(c).join("；")) : "可导出训练"}</div>` : ""}</td><td><button data-case="${e(c.id)}">查看 / 复核</button></td></tr>`).join("")}</tbody></table></div>${pagination(data,"cases")}` : empty("当前范围暂无案例","请调整筛选，或先运行采集计划。没有完整双语证据的网页会进入“来源与线索”。")}
    </section>
`;
  }
  function pagination(data, kind) {
    const pages = Math.max(1,Math.ceil(data.total/data.page_size));
    return `<div class="pagination"><span class="muted">第 ${data.page} / ${pages} 页 · 共 ${data.total} 条</span><div class="actions"><button data-page="${kind}" data-step="-1"${data.page <= 1 ? " disabled" : ""}>上一页</button><button data-page="${kind}" data-step="1"${data.page >= pages ? " disabled" : ""}>下一页</button></div></div>`;
  }
  function renderArticles(data) {
    return `<div class="help-box">这里保留已读取网页、待补充线索和失败原因。普通文章需要 LLM 才能提取复杂叙述；只有截图、缺原文或无法读取正文的文章不会被补造为完整案例。可打开正文人工补录，或在计划中开启“重新处理已访问网页”后再运行。</div><section class="panel"><div class="panel-body"><form id="article-filters" class="toolbar">${select("status","处理结果",articleNames,state.articleStatus)}${select("plan_id","采集计划",Object.fromEntries(state.dashboard.plans.map(p => [p.id,p.name])),state.articlePlan)}<button type="submit">筛选</button><button type="button" data-action="reset-articles">重置</button>${state.articleRun ? `<button type="button" data-action="clear-article-run">清除任务筛选 #${e(String(state.articleRun).slice(0,8))}</button>` : ""}</form></div>${data.items.length ? `<div class="table-wrap"><table><thead><tr><th>来源</th><th>发布日期 / 采集时间</th><th>处理结果</th><th>说明</th><th></th></tr></thead><tbody>${data.items.map(a => `<tr><td class="cell-title">${link(a.url,a.title || a.url)}</td><td class="nowrap">${e(a.published_date || "未知")}<div class="cell-meta">${time(a.collected_at)}</div></td><td>${badge(a.status,articleNames)}</td><td class="cell-title">${e(a.note)}</td><td><button data-article="${a.id}">查看正文</button></td></tr>`).join("")}</tbody></table></div>${pagination(data,"articles")}` : empty("暂无来源记录","运行采集后会显示网页快照及未能提取的原因。")}</section>`;
  }
  function renderPlans() {
    const plans = state.dashboard.plans, runs = state.dashboard.runs;
    return `<div class="actions collection-actions"><button type="button" class="primary" data-action="quick-collect">模型快速采集</button><button class="primary" data-action="new-plan" data-mode="ai">新建 AI 错译采集</button><button data-action="new-plan" data-mode="rules">新建免模型采集</button><button data-action="new-plan" data-mode="llm">新建 API 辅助采集</button></div>
      <div class="help-box"><strong>模型快速采集：</strong>按数量或时间启动一次公开检索，不创建定时计划。网页可能无法读取，模型调用可能收费。<br>
      <strong>AI 错译采集：</strong>预填中英检索词，关注 AI / MT / 人机混合；归属未知的候选保留待复核，不推断出错模型。可在计划中选择 API 辅助提取。<br>
      <strong>免模型采集：</strong>公开 RSS / 网页 + 本地规则（含 HTML / Markdown 错误表格与标注字段），不调用大模型；未识别正文保留为线索。<br>
      <strong>API 辅助提取：</strong>本地候选无效或不符合范围时，再调用已配置的大模型。两种方式均支持独立定时计划。<br>搜索不可用时，可先读取已验证（2026-09-29 实测可读）的加拿大语言门户专题正文；这是固定来源示例，未被规则识别的内容保留为线索。<div class="actions"><button data-action="new-plan" data-mode="source">用公开正文创建免模型计划</button></div><br>计划保存独立采集范围。开启定时后首次任务尽快执行，之后按间隔运行；关闭定时不会取消已经排队的任务。每轮保存设置快照，修改设置从新任务开始生效。</div><section class="panel">${plans.length ? plans.map(p => { const active = activeRun(runs, p.id); return `<article class="plan-card"><div class="top"><div class="pill-line"><h3>${e(p.name)}</h3>${badge(p.enabled ? "verified" : "pending",{verified:"定时已开启",pending:"仅手动运行"})}${p.use_llm ? `<span class="badge">API 辅助提取</span>` : `<span class="badge">免模型采集</span>`}${active ? badge(active.status,runNames) : ""}</div><div class="actions"><button data-plan="${p.id}">编辑</button><button data-clone-plan="${e(p.id)}">复制</button><button data-toggle-plan="${p.id}">${p.enabled ? "暂停定时" : "开启定时"}</button>${active ? `<button class="danger" data-cancel="${e(active.id)}"${active.cancel_requested ? " disabled" : ""}>${active.cancel_requested ? "等待停止…" : "取消任务"}</button><button class="primary" disabled>采集中…</button>` : `<button class="primary" data-run="${p.id}">立即采集</button>`}</div></div><p>${e(p.keywords.join("；") || "指定来源采集")} · ${e(p.language_pairs.join(" / ") || "所有语言对")} · ${e(p.regions.join(" / ") || "所有地区")}</p><div class="plan-meta"><span>频率：每 ${p.interval_minutes} 分钟</span><span>每轮：${p.max_pages} 网页 / ${p.max_cases} 案例 / ${p.use_llm ? p.max_llm_calls : 0} 次 LLM</span><span>来源：${p.feed_urls.length} 个 RSS + ${p.page_urls.length} 个网址</span><span>下次：${p.enabled ? time(p.next_run) : "—"}</span></div>${active ? `<p class="run-live">${e(runProgress(active))}</p>` : ""}${p.schedule_error ? `<p class="danger">${e(p.schedule_error)}</p>` : ""}</article>`; }).join("") : empty("创建第一份采集计划","选择上方采集方式，可搜索公开来源，也可直接填写 RSS 或已知网页网址。")}</section>`;
  }
  function sourceHelp(run) {
    if (!["queued", "running"].includes(run.status) && run.counts.leads && !run.counts.new_cases && !run.counts.duplicates) {
      return `<div class="help-box"><strong>正文已保存，尚未形成证据完整的错误案例。</strong> 打开线索核对原文、错译和错误说明后可人工补录；也可编辑计划启用 API 辅助并勾选“重新处理已访问网页”。提取未完成的正文下轮会自动继续尝试。<div class="actions"><button data-run-articles="${e(run.id)}">整理本轮线索</button>${state.dashboard.plans.some(p => p.id === run.plan_id) ? `<button data-plan="${e(run.plan_id)}">调整提取方式</button>` : ""}</div></div>`;
    }
    if (!run.counts.errors || run.counts.fetched) return "";
    const active = ["queued","running"].includes(run.status);
    const messages = (run.events || []).map(event => event.message).join("\n");
    const advice = /429|限流/.test(messages)
      ? "来源正在限流。采集器会遵守冷却时间并跳过该入口剩余关键词；请稍后重试，或使用指定正文 / RSS。"
      : /HTML|RSS \/ Atom/.test(messages)
        ? "搜索入口没有返回有效 RSS，可能是首页、地区页或验证页。可改用有效 RSS 或指定正文。"
        : "若日志显示 robots 拒绝或重定向循环，请填写其他允许抓取的 RSS / 网页或更换搜索入口。";
    return `<div class="help-box"><strong>${active ? "部分来源暂不可用，任务仍在进行。" : "本轮没有读到正文。"}</strong> ${advice} 开启模型 API 不能解除来源限制。<div class="actions">${state.dashboard.plans.some(p => p.id === run.plan_id) ? `<button data-plan="${e(run.plan_id)}">修改来源与采集方式</button>` : ""}<button data-action="new-plan" data-mode="source">用公开正文创建免模型计划</button></div></div>`;
  }
  function renderRuns() {
    const runs = state.dashboard.runs;
    return `<div class="help-box">显示最近 50 次任务。单线程采集，重复案例合并来源证据。取消会在当前网络请求返回后停止；已保存结果保留。模型超时不会自动重试。计数中的“新案例 · 合并”“线索”可点击查看本轮对应记录。</div><section class="panel">${runs.length ? runs.map(r => { const live = ["queued","running"].includes(r.status), errors = r.errors || [], shown = (r.events || []).length, logLabel = r.events_total > shown ? `查看运行日志与设置快照（最近 ${shown} 条，共 ${r.events_total} 条）` : "查看运行日志与设置快照"; const modeText = r.plan_snapshot?.quick_collect ? "当前模型快速联网采集" : r.plan_snapshot?.use_llm ? "API 辅助提取" : "免模型采集"; return `<article class="run-card"><div class="top"><div class="pill-line">${badge(r.status,runNames)}<h3>${e(r.plan_name)}</h3><small>${r.automatic ? "定时" : "手动"} · ${time(r.created)}</small></div>${live ? `<button class="danger" data-cancel="${e(r.id)}"${r.cancel_requested ? " disabled" : ""}>${r.cancel_requested ? "等待停止…" : "取消任务"}</button>` : ""}</div>${live ? `<p class="run-live">${e(runProgress(r))}</p>` : ""}<div class="run-counts"><span>发现 <b>${r.counts.discovered || 0}</b></span><span>读取 <b>${r.counts.fetched || 0}</b></span><button type="button" class="count-link" data-run-cases="${e(r.id)}" title="查看本轮涉及的案例">新案例 <b>${r.counts.new_cases || 0}</b> · 合并 <b>${r.counts.duplicates || 0}</b></button><button type="button" class="count-link" data-run-articles="${e(r.id)}" title="查看本轮来源与线索">线索 <b>${r.counts.leads || 0}</b></button><span>跳过 <b>${r.counts.skipped || 0}</b></span><span>失败 <b>${r.counts.errors || 0}</b></span><span>LLM <b>${r.counts.llm_calls || 0}</b></span></div>${errors.length ? `<details><summary>任务错误详情（${errors.length}）</summary><ul class="compact">${errors.map(err => `<li>${e(err.message)}${err.url ? `　${link(err.url)}` : ""}</li>`).join("")}</ul></details>` : ""}${sourceHelp(r)}<details><summary>${logLabel}</summary><p class="form-note">开始：${time(r.started)}　结束：${time(r.finished)}　采集方式：${modeText}　提取模型：${e(r.extractor_model || "未使用")}</p><details><summary>任务创建时的采集设置</summary><pre class="source-text">${e(JSON.stringify(r.plan_snapshot,null,2))}</pre></details>${[...r.events].reverse().map(event => `<div class="event"><time>${time(event.time)}</time><div>${e(event.message)}${event.url ? `<div class="cell-meta">${link(event.url)}</div>` : ""}</div></div>`).join("") || '<p class="form-note">任务尚未开始。</p>'}</details></article>`; }).join("") : empty("暂无运行记录","从采集计划中点击“立即采集”，或开启定时。")}</section>`;
  }
  function renderSettings() {
    return `<div class="actions"><button type="button" class="primary" data-action="connect-api">＋ 快速添加 API</button></div>` + renderModelForm();
  }
  function renderModelForm() {
    const s = state.boot.settings;
    return `<section class="panel settings-width"><div class="panel-head"><h3>提取模型设置</h3><span class="badge">${s.has_key ? "已配置凭据" : "未保存凭据"}</span></div><div class="panel-body"><div class="help-box">用于把普通网页转换为案例数据。调用由本机 Python 发出；只发送当前网页正文和抽取要求。支持 Chat Completions、Responses、Anthropic Messages、Gemini 和本机 Ollama。<br>这里填写的模型是<strong>提取模型</strong>；案例中的<strong>出错模型</strong>必须另有网页证据。</div><form id="model-settings"><div class="form-grid"><div class="full">${input("base_url","API 基础地址",s.base_url,"url",'required placeholder="https://api.openai.com/v1"')}</div>${input("model","模型 ID",s.model,"text",'placeholder="填写供应商提供的模型 ID" maxlength="200"')}${input("key_env","密钥环境变量（优先于保存的密钥）",s.key_env,"text",'placeholder="例如 OPENAI_API_KEY"')}<div class="full">${input("api_key","API Key（留空保留现有密钥）","","password",'autocomplete="new-password"')}</div>${select("token_parameter","输出长度参数",{max_tokens:"max_tokens",max_completion_tokens:"max_completion_tokens"},s.token_parameter,null)}${input("max_output_tokens","最大输出 Token",s.max_output_tokens,"number",'min="500" max="16000" required')}<div class="full checks">${check("json_mode","发送 JSON mode（不支持时取消）",s.json_mode)}${check("clear_key","清除已保存的密钥",false)}</div></div><p class="form-note">Windows 下密钥使用当前用户 DPAPI 加密；网页不会读回密钥。非 Windows 请使用环境变量。定时 LLM 仅在计划中启用后运行，每轮调用数量由计划限制；保存设置不会调用模型。“测试连接与协议兼容”仅发送一条模拟样本（单次请求、不自动重试、不写入数据库）。</p><div class="actions"><button type="submit" class="primary">保存模型设置</button><button type="button" data-action="test-model">测试连接与协议兼容</button></div><p id="model-test-result" class="form-note" role="status" hidden></p></form></div></section>`;
  }
  function openPlan(identifier, mode, cloneFrom=null) {
    const sourceExample = mode === "source" ? {name:"公开正文 · 免模型采集示例", search:"none", keywords:[], feed_urls:[],
      page_urls:["https://our-languages.canada.ca/en/favourite-articles/through-the-lens-of-history-historic-fateful-or-comical-translation-errors"], enabled:false} : {};
    const p = cloneFrom ? {...cloneFrom, name:`${cloneFrom.name}（副本）`, enabled:false}
      : identifier ? state.dashboard.plans.find(plan => plan.id === identifier)
      : mode === "ai" ? TE.aiCollectionPlan(state.boot.default_plan)
      : {...state.boot.default_plan, ...(mode ? {use_llm:mode === "llm", name:mode === "llm" ? "翻译错误 · API 辅助采集" : "翻译错误 · 免模型采集", search:"bing_news"} : {}), ...sourceExample};
    if (!p || !discardDraft("editor")) return;
    detailSerial++;
    if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails();
    state.queue = null; state.activeCase = null;
    $("#editor-title").textContent = identifier ? "编辑采集计划" : cloneFrom ? "复制采集计划" : "新建采集计划";
    $("#editor-body").innerHTML = `<form id="plan-form" data-id="${e(identifier || "")}"><fieldset class="form-section"><legend>采集方式</legend>${select("use_llm","选择采集方式",{false:"免模型采集（不调用大模型 API）",true:"大模型 API 辅助提取"},String(Boolean(p.use_llm)),null)}<p class="form-note">免模型：从公开 RSS / 网页自动发现线索，以结构化数据、HTML / Markdown 错误表格和明确的原文 / 错译 / 原因标签提取案例。API 辅助：本地规则未找到证据有效且符合范围的案例时，再调用提取模型。两者都保留正文证据，案例均需人工复核。GDELT 与社区/学术公开接口均无需大模型 API 密钥。</p></fieldset><fieldset class="form-section"><legend>基本设置与频率</legend><div class="form-grid">${input("name","计划名称",p.name,"text",'required maxlength="120"')}${input("interval_minutes","采集间隔（分钟，1440 = 每天）",p.interval_minutes,"number",'min="15" max="525600" required')}<div class="full">${check("enabled","开启定时采集（保存后首轮尽快执行）",p.enabled)}</div></div></fieldset><fieldset class="form-section"><legend>发现来源</legend><div class="form-grid">${select("search","免费公开搜索入口",{github_issues:"GitHub Issues / PR 公开搜索（推荐 · i18n/错译高密度）",hn_algolia:"Hacker News Algolia 公开搜索",stackexchange:"StackExchange 公开问答搜索",arxiv_api:"arXiv 论文 Atom 公开接口",gdelt:"GDELT 免费新闻索引（无需密钥）",bing_news:"Bing 新闻 RSS（可能返回 HTML）",google_news_rss:"Google 新闻 RSS（当前受 robots 限制）",bing_web:"Bing 网页 RSS（当前受 robots 限制）",none:"仅使用指定 RSS / 网址"},p.search,null)}${input("search_market","搜索市场（不等于案例地区）",p.search_market,"text",'required placeholder="zh-CN / en-US / ja-JP"')}${textarea("keywords","搜索关键词（每行一组查询，最多 12 组）",p.keywords.join("\n"),3)}${textarea("exclude_keywords","排除正文关键词（每行一个）",p.exclude_keywords.join("\n"),3)}${textarea("feed_urls","RSS / Atom 网址（每行一个）",p.feed_urls.join("\n"),3,'placeholder="https://example.com/feed.xml"')}${textarea("page_urls","指定网页 / 结构化 JSON 网址（每行一个）",p.page_urls.join("\n"),3,'placeholder="https://example.com/article"')}${textarea("include_domains","仅限来源域名（留空不限，每行一个）",p.include_domains.join("\n"),2,'placeholder="example.com"')}${textarea("exclude_domains","排除来源域名（含其子域名）",p.exclude_domains.join("\n"),2)}</div><p class="form-note">候选网址在抓取正文前会按错译信号词与高密度社区域名预筛排序；指定网页网址始终优先。社区/论文接口（GitHub / HN / StackExchange / arXiv）不会回退到泛新闻 RSS。来源必须公开可读，严格遵守 robots.txt，支持 HTML / 纯文本 / JSON 与受控公开 PDF（限 3 MiB 内）；截图 OCR 请在「知识整理 → 系统分析」使用本地 OCR 入口。</p></fieldset><fieldset class="form-section"><legend>语言、地区与内容范围</legend><div class="form-grid">${textarea("language_pairs","语言对（每行一对；留空不限）",p.language_pairs.join("\n"),2,'placeholder="en>zh\nzh>ja"')}${textarea("regions","案例地区（每行一个；留空不限）",p.regions.join("\n"),2,'placeholder="中国\n日本"')}<div class="full"><label>内容类型（不选 = 不限）</label>${checks("content_types",state.boot.content_types,p.content_types)}</div><div class="full"><label>翻译归属（不选 = 不限）</label>${checks("origins",state.boot.origins,p.origins)}</div><div class="full">${check("include_unknown_scope","允许语言 / 地区 / 内容 / 归属未知的候选进入，供后续复核",p.include_unknown_scope)}</div></div></fieldset><fieldset class="form-section"><legend>时间范围（来源发布日期，含起止当天）</legend><div class="form-grid"><div class="full thirds">${input("start_date","起始日期",p.start_date || "","date")}${input("end_date","结束日期",p.end_date || "","date")}${input("lookback_days","滚动最近 N 天（0 = 不限制）",p.lookback_days,"number",'min="0" max="36500" required')}</div><div class="full">${check("include_unknown_date","日期未知的网页也允许进入",p.include_unknown_date)}</div></div><p class="form-note">同时设置固定日期和滚动窗口时取交集。优先用正文发布日期，其次用 RSS 日期；不用采集时间补填。地区及内容设置既辅助搜索，也在案例提取后筛选。</p></fieldset><fieldset class="form-section"><legend>采集预算与提取</legend><div class="form-grid"><div class="full thirds">${input("max_pages","每轮最多读取网页",p.max_pages,"number",'min="1" max="200" required')}${input("max_cases","每轮最多接收案例（含重复）",p.max_cases,"number",'min="1" max="1000" required')}${input("request_delay","请求间隔（秒）",p.request_delay,"number",'min="1" max="60" step="0.5" required')}</div>${input("max_llm_calls","每轮最多 LLM 调用（仅 API 辅助生效）",p.max_llm_calls,"number",'min="0" max="200" required')}<div class="full">${check("revisit","重新处理已访问网页（可补充旧线索，可能再次调用模型）",p.revisit)}</div></div><p class="form-note">先校验结构化 / 标注规则候选；无证据有效且符合范围的案例时调用 LLM。启用定时和 LLM 后，会在预算范围内自动请求你配置的模型。普通网页最多发送前 48,000 字符，每次请求不自动重试。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit">保存计划</button><button class="primary" type="submit" name="save-run" value="yes">保存并立即采集</button></div></form>`;
    $("#editor").showModal();
  }
  function updateQuickCollectFields(form) {
    if (!form) return;
    const mode = form.querySelector('[name="stop_mode"]')?.value || "either";
    const casesWrap = form.querySelector('[data-quick-group="cases"]');
    const durationWrap = form.querySelector('[data-quick-group="duration"]');
    const casesInput = form.querySelector('[name="max_cases"]');
    const durationInput = form.querySelector('[name="max_duration_minutes"]');
    if (casesWrap) casesWrap.hidden = mode === "duration";
    if (durationWrap) durationWrap.hidden = mode === "cases";
    if (casesInput) casesInput.disabled = mode === "duration";
    if (durationInput) durationInput.disabled = mode === "cases";
  }
  function openQuickCollect() {
    if (!discardDraft("editor")) return;
    detailSerial++;
    if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails();
    state.queue = null; state.activeCase = null;
    const s = state.boot?.settings || {};
    const demo = state.boot.storage === "memory";
    const modelLabel = s.quick_collect_label || s.model || "尚未选择提取模型";
    const ready = demo ? s.quick_collect_ready === true : Boolean(s.model);
    $("#editor-title").textContent = "模型快速采集";
    $("#editor-body").innerHTML = `<form id="quick-collect-form">
      <div class="help-box">
        <div class="pill-line"><strong>当前采集模型：</strong><span>${e(modelLabel)}</span>${ready ? '<span class="badge">已选择</span>' : '<span class="badge pending">待配置</span>'}</div>
        <p class="form-note">${demo ? "使用模型联网探索，结果仅保留到服务重启。" : "公开检索后读取正文，优先提取结构化案例；需要时将正文交给所选模型。每轮最多读取 20 页、调用模型 10 次，来源耗尽也会结束。"}模型调用可能收费。自动入库案例均待复核，达到时限后停止发起新请求。</p>
        ${ready ? "" : '<div class="actions"><button type="button" data-action="quick-goto-settings">前往配置提取模型</button></div>'}
      </div>
      <h3>自动终止条件</h3>
      <div class="form-grid section-gap">
        <div class="full">${select("stop_mode","停止方式",{either:"数量或时间先到即自动停止（推荐）",cases:"仅按目标采集数量停止",duration:"仅按最长运行时间停止"},"either",null)}</div>
        <div class="full" data-quick-group="cases">
          ${input("max_cases","目标采集数量（条，1–100）","5","number",'min="1" max="100" step="1" required')}
          <div class="actions section-gap"><span class="muted">快捷选择：</span><button type="button" data-quick-cases="3">3 条</button><button type="button" data-quick-cases="5">5 条</button><button type="button" data-quick-cases="10">10 条</button><button type="button" data-quick-cases="20">20 条</button></div>
        </div>
        <div class="full" data-quick-group="duration">
          ${input("max_duration_minutes","最长运行时间（分钟，0.5–30）","2","number",'min="0.5" max="30" step="0.5" required')}
          <div class="actions section-gap"><span class="muted">快捷选择：</span><button type="button" data-quick-minutes="1">1 分钟</button><button type="button" data-quick-minutes="2">2 分钟</button><button type="button" data-quick-minutes="5">5 分钟</button><button type="button" data-quick-minutes="10">10 分钟</button></div>
        </div>
        <div class="full">${input("topic","探索方向（选填，会用于公开检索，请勿输入敏感资料）","","text",'maxlength="120" placeholder="例如：软件 i18n、日译中、LLM 幻觉"')}</div>
        <p class="form-note full">仅按数量时另设 10 分钟安全上限；仅按时间时最多收集 100 条。</p>
      </div>
      <div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary"${ready ? "" : " disabled"}>开始模型快速采集</button></div>
    </form>`;
    updateQuickCollectFields($("#quick-collect-form"));
    $("#editor").showModal();
  }
  function caseFields(c={}) {
    const severities = state.boot.severities || defaultSeverities;
    const spansText = Array.isArray(c.error_spans) ? c.error_spans.join("\n") : String(c.error_spans || "");
    return `<div class="form-grid"><div class="full thirds">${input("source_lang","源语言代码",c.source_lang || "unknown","text",'required')}${input("target_lang","目标语言代码",c.target_lang || "unknown","text",'required')}${input("region","案例地区",c.region || "unknown")}</div>${select("content_type","内容类型",state.boot.content_types,c.content_type || "unknown",null)}${select("translation_origin","实际翻译归属",state.boot.origins,c.translation_origin || "unknown",null)}${input("tool_name","出错工具（未披露留空）",c.tool_name || "")}${input("model_name","出错模型及版本（未披露留空）",c.model_name || "")}${textarea("source_text","原文 · 须能在来源中定位",c.source_text || "",4,"required")}${textarea("translated_text","实际错误译文 · 须能在来源中定位",c.translated_text || "",4,"required")}<div class="full">${textarea("corrected_text","正确译文 / 修订建议（训练导出前须人工确认）",c.corrected_text || "",3)}</div>${select("error_type","错误类型",state.boot.error_types,c.error_type || "other",null)}${select("severity","严重度（MQM/ESA）",severities,c.severity || "unknown",null)}${textarea("error_spans","错译精确片段 Error Spans（每行一条，可选）",spansText,2)}${textarea("context","必要语境",c.context || "",2)}${textarea("prev_context","跨句上文（可选）",c.prev_context || "",2)}${textarea("next_context","跨句下文（可选）",c.next_context || "",2)}${textarea("error_analysis","错误原因分析",c.error_analysis || "",4)}${textarea("prevention","如何避免 / 可落实的改进建议",c.prevention || "",4)}<div class="full">${textarea("evidence_quote","错误证据摘录（逐字引用来源中说明错误的内容）",c.evidence_quote || "",3,"required")}</div>${textarea("attribution_quote","人工 / MT / AI、工具和模型的归属证据",c.attribution_quote || "",3)}${textarea("analysis_quote","来源的原因分析摘录（没有则留空）",c.analysis_quote || "",3)}</div>`;
  }
  // Case and article detail requests share one serial: only the latest open may render.
  let detailSerial = 0;
  function reviewNavigation(c) {
    if (state.queue) return `<div class="review-navigation"><span>连续复核 · 本轮已处理 / 暂跳过 ${state.queue.seen.size} 条</span><button type="button" data-action="skip-review">暂跳过，不保存</button></div>`;
    const index = state.view === "cases" ? state.pageIds.indexOf(c.id) : -1;
    if (index < 0) return "";
    return `<div class="review-navigation"><span>本页第 ${index + 1} / ${state.pageIds.length} 条<span class="muted"> · Ctrl+← / Ctrl+→</span></span><div class="actions"><button type="button" data-case-step="-1" title="上一条（Ctrl+←）"${index === 0 ? " disabled" : ""}>上一条</button><button type="button" data-case-step="1" title="下一条（Ctrl+→）"${index === state.pageIds.length - 1 ? " disabled" : ""}>下一条</button></div></div>`;
  }
  function caseReviewSummary(c) {
    return `${badge(c.status,state.boot.statuses)}<span class="badge">${e(methodNames[c.extraction_method])}</span><span class="muted">分析：${e(analysisNames[c.analysis_basis])} · 提取模型：${e(c.extractor_model || "无")} · 版本 ${e(c.version)}</span>`;
  }
  async function openCase(identifier, keepQueue=false) {
    if (!discardDraft("editor")) return;
    if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails();
    if (!keepQueue) state.queue = null;
    const serial = ++detailSerial;
    const {case:c,history} = await api("/api/cases/" + identifier);
    if (serial !== detailSerial) return;
    // Edits made while the next detail was loading still need protection.
    if (!discardDraft("editor")) return;
    state.activeCase = c;
    const initialReviewer = c.reviewer || defaultReviewer();
    $("#editor-title").textContent = state.queue ? "连续复核 · 案例详情" : "案例详情与复核";
    const hasSuggestion = Boolean(c.suggested_origin || c.suggested_tool_name || c.suggested_model_name);
    const suggestionBox = hasSuggestion ? `<div class="help-box" id="attribution-suggestion"><strong>模型识别的只读归属建议（尚未生效）：</strong>归属 ${e(state.boot.origins[c.suggested_origin] || c.suggested_origin || "未识别")} · 工具 ${e(c.suggested_tool_name || "未识别")} · 模型 ${e(c.suggested_model_name || "未识别")}<div class="actions"><button type="button" data-action="adopt-suggestion">一键采纳建议归属</button><span class="muted">采纳前请确认下方“归属证据”已在正文定位，人工核对后保存生效。</span></div></div>` : "";
    $("#editor-body").innerHTML = `<div id="case-review-summary" class="pill-line">${caseReviewSummary(c)}</div>
      ${c.warnings.length ? `<div class="help-box">${c.warnings.map(e).join("<br>")}</div>` : ""}
      ${suggestionBox}
      <h3>来源证据</h3>${c.evidence.map(item => `<div class="evidence"><div>${link(item.url,item.title)} <button type="button" data-article="${e(item.article_id)}" data-case-evidence="true">定位缓存正文</button></div><div class="cell-meta">发布：${e(item.published_date || "未知")}（${e(item.date_basis)}） · 采集：${time(item.collected_at)} · SHA-256 ${e(item.content_hash.slice(0,16))}…</div><blockquote>${e(item.evidence_quote)}</blockquote></div>`).join("")}
      <form id="case-form" data-id="${e(c.id)}" data-version="${e(c.version)}" class="section-gap">
        <div id="review-readiness" class="help-box review-readiness" role="status">${readiness({...c, reviewer:initialReviewer},c.status)}</div>${caseFields(c)}
        <fieldset class="form-section section-gap"><legend>人工复核</legend>
          <div class="form-grid">${select("status","状态",state.boot.statuses,c.status,null)}${input("reviewer","复核人",initialReviewer)}<div class="full">${textarea("review_note","复核说明（否决 / 修改已复核案例时必填）",c.review_note || "",2)}</div><div class="full">${check("holdout","保留测试：同源文档 / 同原文关联案例全部进入测试组",c.holdout)}</div></div>
          <p class="form-note">确认案例需已知语言对、原因分析、预防建议和复核人。工具 / 模型可保持未知。来源引用须能在缓存正文定位。来源引文、原因分析和预防建议需分别核对；有引文不等于分析已确认。正确译文只在复核后用于训练。保留测试标记会影响全库关联案例；这些案例只进入测试集，训练集可能为空。</p>
        </fieldset>
        <div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">保存复核</button>${c.status === "pending" || state.queue ? `<button type="submit" class="primary" name="review-next" value="yes">保存并复核下一条</button>` : ""}</div>
      </form>
      ${history.length ? `<details><summary>修订历史（最近 ${history.length} 次）</summary>${history.map(item => `<div class="evidence">${time(item.created)} · ${e(item.reviewer || "未署名")} · v${item.before.version} → v${item.after_version}<p>${e(item.note || "无说明")}</p><details><summary>查看修订前内容</summary><pre class="source-text">${e(JSON.stringify(Object.fromEntries(caseKeys.map(k => [k,item.before[k]])),null,2))}</pre></details></div>`).join("")}</details>` : ""}`;
    $("#editor-body").insertAdjacentHTML("afterbegin",`<div id="case-navigation">${reviewNavigation(c)}</div>`);
    $("#editor").showModal();
    $("#editor").scrollTop = 0;
  }
  async function openArticle(identifier, caseEvidence=false) {
    if (!discardDraft("article-dialog")) return;
    if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails();
    const serial = ++detailSerial;
    const a = await api("/api/articles/" + identifier);
    if (serial !== detailSerial) return;
    // The current manual form remains editable while this source is loading.
    if (!discardDraft("article-dialog")) return;
    const currentForm = caseEvidence ? $("#case-form") : null;
    const sourceCase = currentForm ? Object.fromEntries(new FormData(currentForm)) : {};
    state.activeArticle = {...a,lookup:sourceCase};
    $("#article-body").innerHTML = `<div class="pill-line">${badge(a.status,articleNames)}<b>${link(a.url,a.title || a.url)}</b></div><p class="form-note">发布日期：${e(a.published_date || "未知")} · 采集：${time(a.collected_at)}<br>${e(a.note)}</p>${a.text ? `<section class="source-tools"><form id="source-search" class="toolbar">${input("query","在缓存正文中定位","","search")}<button type="submit">查找</button><button type="button" data-action="clear-source-search">显示全文</button></form><div class="actions">${[["source_text","原文"],["translated_text","错译"],["evidence_quote","错误证据"],["attribution_quote","归属证据"],["analysis_quote","分析引文"]].filter(([key]) => sourceCase[key]).map(([key,label]) => `<button type="button" data-locate="${key}">${label}</button>`).join("")}</div><p id="source-search-result" class="form-note" role="status">按原文、错译或引文定位；仅规范化空白，命中不代表内容已核实。</p></section>` : ""}<pre id="source-document" class="source-text">${e(a.text || "未能读取正文。请查看处理说明。")}</pre>${a.text ? `<details class="section-gap"><summary>从这份正文人工补录案例</summary><p class="form-note">在上方缓存正文中划选文字后，可一键填入对应字段；补录案例仍为待复核。</p><div class="actions manual-fill-bar"><span class="muted">将上方划选文字填入：</span><button type="button" data-fill-manual="source_text">原文</button><button type="button" data-fill-manual="translated_text">错译</button><button type="button" data-fill-manual="evidence_quote">错误证据</button><button type="button" data-fill-manual="attribution_quote">归属证据</button><button type="button" data-fill-manual="analysis_quote">分析引文</button></div><form id="manual-case" data-id="${a.id}">${caseFields()}<div class="form-footer"><button type="submit" class="primary">保存待复核案例</button></div></form></details>` : ""}`;
    $("#article-dialog").showModal();
    if (sourceCase.evidence_quote && a.text) locateSource(sourceCase.evidence_quote);
  }
  function locateSource(query) {
    const result = highlightText(state.activeArticle?.text,query);
    $("#source-search input[name=query]").value = query || "";
    $("#source-document").innerHTML = result.html;
    $("#source-search-result").textContent = !TE.normalized(query) ? "显示完整缓存正文。" : result.count ? `找到 ${result.count} 处匹配${result.count > result.shown ? `，已高亮前 ${result.shown} 处` : ""}。请结合上下文判断。` : "未能在此份正文中定位。请检查引文，或查看此案例的其他来源证据。";
    $("#source-match-1")?.scrollIntoView({block:"center",behavior:"smooth"});
  }
  function productionReviewSummary(item) {
    return `${badge(item.approval || "pending",productionApprovals)}<span class="muted">版本 ${e(item.version || 1)} · 人工清单条目 · 不进入训练导出</span>`;
  }
  function openProductionReview(identifier) {
    const item = (state.productionItems?.items || []).find(row => row.id === identifier);
    if (!item || !discardDraft("editor")) return;
    detailSerial++;
    if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails();
    state.activeCase = null; state.queue = null; state.editorDirty = false;
    const reviewer = item.reviewer || defaultReviewer();
    $("#editor-title").textContent = "核对生产脱敏实例";
    $("#editor-body").innerHTML = `<div id="production-review-summary" class="pill-line">${productionReviewSummary(item)}</div>
      <div class="evidence"><strong>脱敏后内容</strong><pre class="source-text">${e(item.text)}</pre></div>
      <form id="production-review-form" data-id="${e(item.id)}" data-version="${e(item.version || 1)}" class="section-gap">
        <div class="form-grid">${select("approval","清单状态",productionApprovals,item.approval || "pending",null)}${input("language_pair","语言对（可选，如 en>zh）",item.language_pair || "")}${input("reviewer","复核人",reviewer,"text","required")}<div class="full">${textarea("review_note","核对或归档说明（归档时必填）",item.review_note || "",2)}</div></div>
        <p class="form-note">已核对条目在导出清单中标为 approved，待复核标为 candidate，已归档不再导出；所有条目始终保持人工清单用途，不能据此自动判定。</p>
        <div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">保存核对</button></div>
      </form>`;
    $("#editor").showModal();
  }
  function jumpCommands() {
    return [
      {label:"跳转：01 概览", hint:"统计、错误分布与数据自检", view:"overview"},
      {label:"跳转：02 案例库", hint:"筛选、复核、生产脱敏与数据导出", view:"cases"},
      {label:"跳转：03 来源与线索", hint:"网页缓存正文定位与人工补录", view:"articles"},
      {label:"跳转：04 采集计划", hint:"免模型 / API 计划编辑、复制与定时", view:"plans"},
      {label:"跳转：05 运行记录", hint:"实时进度、错误明细与日志回跳", view:"runs"},
      {label:"跳转：06 提取模型", hint:"API 设置与单次连通性探针测试", view:"settings"},
      {label:"跳转：07 知识整理", hint:"研究活库、分类规则与核查清单导出", view:"knowledge"},
      {label:"操作：模型快速采集", hint:"免填复杂规则，按时长或数量自动终止", action:"quick-collect"},
      {label:"操作：开始连续复核待办案例", hint:"进入待复核队列", action:"start-review"},
      {label:"操作：新建 AI 错译采集计划", hint:"预填 AI / MT 中英检索词", action:"new-ai-plan"},
      {label:"操作：运行数据库与契约只读自检", hint:"SQLite 完整性与规则支持核验", action:"verify-health"},
    ];
  }
  function renderQuickJump(query="") {
    const needle = String(query || "").trim().toLocaleLowerCase();
    const list = jumpCommands().filter(item => !needle || item.label.toLocaleLowerCase().includes(needle) || item.hint.toLocaleLowerCase().includes(needle));
    const box = $("#quick-jump-list");
    if (box) box.innerHTML = list.length ? list.map(item => `<button type="button" class="jump-item"${item.view ? ` data-jump-view="${e(item.view)}"` : ` data-jump-action="${e(item.action)}"`}><span>${e(item.label)}</span><small>${e(item.hint)}</small></button>`).join("") : '<p class="muted">没有匹配的快捷指令。</p>';
  }
  function openQuickJump() {
    const dialog = $("#quick-jump");
    if (!dialog) return;
    $("#quick-jump-body").innerHTML = `<label>搜索视图或操作<input id="quick-jump-input" type="search" placeholder="输入关键词，如 知识、复核、模型、自检…"></label><div id="quick-jump-list" class="jump-list"></div>`;
    renderQuickJump("");
    if (!dialog.open) dialog.showModal();
    $("#quick-jump-input")?.focus?.();
  }
  async function loadProductionList() {
    const serial = ++productionListSerial;
    const data = await api("/api/production");
    if (serial !== productionListSerial) return;
    state.productionItems = data;
    const box = $("#production-list-box");
    if (box) box.innerHTML = renderProductionList();
  }
  async function download(kind, ids=null) {
    if (!ids && state.filtersDirty) throw new Error("筛选条件尚未应用，请先点击“筛选”，再导出当前范围。");
    if (state.exporting) return;
    const params = ids ? new URLSearchParams({case_ids: ids.join(",")}) : filterParams();
    state.exporting = true; updateSelection();
    notice(ids ? `正在准备 ${ids.length} 条勾选案例…` : "正在准备已应用筛选范围的全部页…");
    try {
      const filename = kind === "training" ? "translation-errors-training.zip" : kind === "eval-pairs" ? "translation-errors-eval-pairs.jsonl" : kind === "dpo" ? "translation-errors-dpo.jsonl" : `translation-errors.${kind}`;
      await downloadFile(`/api/export/${kind}?` + params, filename);
      notice(ids ? `已导出勾选的 ${ids.length} 条案例；CSV 使用公式转义，JSONL 保留完整来源证据。`
        : kind === "training" ? "已导出当前范围内符合条件的训练案例；分组、去重及排除数量见 ZIP 内 manifest.json。" : kind === "eval-pairs" ? "已导出已复核的错译 / 正译对比回归评测集 JSONL（排除生产脱敏实例）。" : kind === "dpo" ? "已导出防泄漏的 DPO / ORPO 对比偏好对 JSONL（仅包含已复核非生产案例）。" : "已导出已应用筛选范围的全部页。CSV 使用公式转义；JSONL 保留完整来源证据。");
    } finally { state.exporting = false; if (state.view === "cases") updateSelection(); }
  }
  document.addEventListener("click", async event => {
    const button = event.target.closest("button"); if (!button || button.disabled) return;
    try {
      if (button.id === "retry-load") { await refresh(); return; }
      if (!state.boot && button.id !== "refresh" && !button.dataset.close) {
        notice("尚未连接本地工作台，请点击刷新重试。",true); return;
      }
      if (button.id === "open-jump") { openQuickJump(); return; }
      if (button.dataset.jumpView) {
        $("#quick-jump")?.close();
        if (discardFilterDraft()) await navigate(button.dataset.jumpView);
        return;
      }
      if (button.dataset.jumpAction) {
        $("#quick-jump")?.close();
        if (button.dataset.jumpAction === "quick-collect") openQuickCollect();
        else if (button.dataset.jumpAction === "start-review") await startReview();
        else if (button.dataset.jumpAction === "new-ai-plan") openPlan(undefined, "ai");
        else if (button.dataset.jumpAction === "verify-health") {
          const checkResult = await api("/api/health/verify");
          const c = checkResult.counts || {};
          notice(checkResult.ok
            ? `数据库与契约自检通过（SQLite ${checkResult.sqlite_integrity}）：案例 ${c.case || 0} · 来源 ${c.article || 0} · 知识 ${c.knowledge_item || 0} · 规则 ${c.knowledge_rule || 0} · 生产实例 ${c.production_instance || 0}，无结构或契约异常。`
            : `自检发现异常：${(checkResult.anomalies || []).join("；")}`, !checkResult.ok);
        }
        return;
      }
      if (typeof TEKnowledge !== "undefined" && await TEKnowledge.handleClick(button, knowledgeContext)) return;
      if (button.dataset.close) {
        if (!discardDraft(button.dataset.close)) return;
        if (button.dataset.close !== "quick-jump") {
          detailSerial++;
          if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails();
        }
        $("#" + button.dataset.close).close();
        if (button.dataset.close === "editor") state.queue = null;
      }
      else if (button.dataset.view || button.dataset.go) { if (discardFilterDraft()) await navigate(button.dataset.view || button.dataset.go); }
      else if (button.id === "refresh") { if (discardFilterDraft()) { if (typeof TEKnowledge !== "undefined") TEKnowledge.invalidate(); await refresh(); } }
      else if (button.id === "quick-collect" || button.dataset.action === "quick-collect") openQuickCollect();
      else if (button.dataset.action === "quick-goto-settings") {
        $("#editor").close();
        await navigate("settings");
      }
      else if (button.dataset.quickCases) {
        const inp = $('#quick-collect-form [name="max_cases"]');
        if (inp) inp.value = button.dataset.quickCases;
      }
      else if (button.dataset.quickMinutes) {
        const inp = $('#quick-collect-form [name="max_duration_minutes"]');
        if (inp) inp.value = button.dataset.quickMinutes;
      }
      else if (button.id === "new-plan" || button.dataset.action === "new-plan") openPlan(undefined,button.dataset.mode);
      else if (button.dataset.plan) openPlan(button.dataset.plan);
      else if (button.dataset.clonePlan) {
        const sourcePlan = state.dashboard.plans.find(item => item.id === button.dataset.clonePlan);
        if (sourcePlan) openPlan(undefined, undefined, sourcePlan);
      }
      else if (button.dataset.case) await openCase(button.dataset.case);
      else if (button.dataset.caseStep) {
        const index = state.pageIds.indexOf(state.activeCase?.id) + Number(button.dataset.caseStep);
        if (state.pageIds[index]) await openCase(state.pageIds[index]);
      }
      else if (button.dataset.article) await openArticle(button.dataset.article,Boolean(button.dataset.caseEvidence));
      else if (button.dataset.locate) locateSource(state.activeArticle?.lookup[button.dataset.locate]);
      else if (button.dataset.fillManual) {
        const selectedText = typeof window !== "undefined" && window.getSelection ? String(window.getSelection() || "") : "";
        if (!TE.normalized(selectedText)) { notice("请先在上方缓存正文中划选要填入的文字。", true); return; }
        const fieldEl = $(`#manual-case [name="${button.dataset.fillManual}"]`);
        if (fieldEl) { fieldEl.value = selectedText; state.articleDirty = true; notice("已填入划选原文片段；保存前请核对语种与分类。"); }
      }
      else if (button.dataset.action === "adopt-suggestion") {
        const form = $("#case-form"), c = state.activeCase;
        if (!form || !c) return;
        const setField = (name, val) => { const el = form.querySelector(`[name="${name}"]`); if (el && val) el.value = val; };
        setField("translation_origin", c.suggested_origin);
        setField("tool_name", c.suggested_tool_name);
        setField("model_name", c.suggested_model_name);
        state.editorDirty = true;
        updateReadiness(form);
        notice("已将模型只读建议填入归属表单；请确认正文归属引文后点击保存。");
      }
      else if (button.dataset.action === "clear-source-search") { $("#source-search input[name=query]").value = ""; locateSource(""); }
      else if (button.dataset.action === "start-review") { button.disabled = true; await startReview(); }
      else if (button.dataset.action === "source-outcomes") await showSourceOutcomes();
      else if (button.dataset.action === "verify-health") {
        button.disabled = true;
        const checkResult = await api("/api/health/verify");
        const c = checkResult.counts || {};
        notice(checkResult.ok
          ? `数据库与契约自检通过（SQLite ${checkResult.sqlite_integrity}）：案例 ${c.case || 0} · 来源 ${c.article || 0} · 知识 ${c.knowledge_item || 0} · 规则 ${c.knowledge_rule || 0} · 生产实例 ${c.production_instance || 0}，无结构或契约异常。`
          : `自检发现异常：${(checkResult.anomalies || []).join("；")}`, !checkResult.ok);
      }
      else if (button.dataset.action === "connect-api") {
        await import("/assets/hs-connect.js");
        const body = d => {
          if (new URL(d.endpoint).search) throw Error("提取模型地址不支持查询参数。Azure 请使用资源的 /openai/v1 地址，模型填部署名。");
          return {base_url:d.savedUrl, model:d.model, api_key:d.key, clear_key:!d.key,
            json_mode:false, max_output_tokens:state.boot.settings.max_output_tokens || 4000};
        };
        HSConnect.open({
          request:async d => {
            if (d.action === "models") return api("/api/settings/models","POST", body(d));
            const probe = await api("/api/settings/test","POST",body(d));
            if (!probe.grounded) throw Error("模型已响应，但模拟错译未通过正文证据核验");
            return probe;
          },
          save:async d => {
            const saved = await api("/api/settings","PUT",body(d));
            state.boot.settings = saved;
            state.settingsDirty = false;
            ++settingsRevision;
            if (state.view === "settings") $("#content").innerHTML = renderedHtml = renderSettings();
            notice("已保存提取模型");
          }
        });
      }
      else if (button.dataset.action === "test-model") {
        const form = $("#model-settings");
        if (!form) return;
        button.disabled = true;
        const data = new FormData(form);
        const body = Object.fromEntries(data.entries());
        body.max_output_tokens = Number(body.max_output_tokens); body.json_mode = data.has("json_mode"); body.clear_key = data.has("clear_key");
        const box = $("#model-test-result");
        const revision = ++settingsRevision;
        const current = () => revision === settingsRevision && form.isConnected !== false;
        if (box) { box.hidden = false; box.textContent = "正在执行单次离线样本探针（不自动重试）…"; }
        try {
          const probe = await api("/api/settings/test", "POST", body);
          if (!current()) return;
          if (box) box.textContent = probe.message;
          notice(probe.message);
        } catch (error) {
          if (!current()) return;
          if (box) box.textContent = "探针未通过：" + error.message;
          throw error;
        }
      }
      else if (button.dataset.action === "skip-review") {
        if (!state.queue || !discardDraft("editor")) return;
        button.disabled = true;
        state.queue.seen.add(state.activeCase.id);
        $("#editor").close();
        await nextPending();
      }
      else if (button.dataset.statusFilter !== undefined) {
        if (!discardFilterDraft()) return;
        state.filters = {...state.filters,status:button.dataset.statusFilter}; state.casePage = 1; await refresh();
      }
      else if (button.dataset.run) { button.disabled = true; await api(`/api/plans/${button.dataset.run}/run`,"POST"); notice("采集任务已加入队列，可在运行记录查看进度。"); await refresh(); }
      else if (button.dataset.cancel) { button.disabled = true; await api(`/api/runs/${button.dataset.cancel}/cancel`,"POST"); notice("已请求取消；当前请求结束后停止。"); await refresh(); }
      else if (button.dataset.runCases) {
        if (!discardFilterDraft()) return;
        state.filters = {run_id: button.dataset.runCases}; state.casePage = 1; state.filtersDirty = false;
        await navigate("cases");
      }
      else if (button.dataset.runArticles) {
        state.articleRun = button.dataset.runArticles; state.articleStatus = ""; state.articlePlan = ""; state.articlePage = 1;
        await navigate("articles");
      }
      else if (button.dataset.action === "clear-run-filter") { if (discardFilterDraft()) { state.filters = {...state.filters, run_id: ""}; state.casePage = 1; await refresh(); } }
      else if (button.dataset.action === "clear-article-run") { state.articleRun = ""; state.articlePage = 1; await refresh(); }
      else if (button.dataset.action === "select-page") {
        const remaining = state.pageIds.filter(id => !state.selected.has(id));
        const capacity = 200 - state.selected.size;
        remaining.slice(0,capacity).forEach(id => state.selected.add(id));
        if (remaining.length > capacity) notice("已达到 200 条勾选上限；请先导出或清除部分选择，再继续勾选。");
        updateSelection();
      }
      else if (button.dataset.action === "clear-selection") { state.selected.clear(); updateSelection(); }
      else if (button.dataset.togglePlan) {
        const p = state.dashboard.plans.find(item => item.id === button.dataset.togglePlan);
        const body = Object.fromEntries(Object.keys(state.boot.default_plan).map(key => [key,p[key]])); body.enabled = !p.enabled;
        await api(`/api/plans/${p.id}`,"PUT",body); notice(body.enabled ? "定时已开启。" : "定时已暂停。"); await refresh();
      } else if (button.dataset.page) {
        if (!discardFilterDraft()) return;
        if (button.dataset.page === "cases") state.casePage += Number(button.dataset.step); else state.articlePage += Number(button.dataset.step);
        await refresh();
      } else if (button.dataset.action === "reset-filters") { if (discardFilterDraft()) { state.filters = {}; state.casePage = 1; await refresh(); } }
      else if (button.dataset.action === "reset-articles") { state.articleStatus = ""; state.articlePlan = ""; state.articleRun = ""; state.articlePage = 1; await refresh(); }
      else if (button.dataset.action === "production-preview") {
        const revision = invalidateProductionPreview();
        const names = ($("#production-names").value || "").split(/\r?\n/).map(item => item.trim()).filter(Boolean);
        const box = $("#production-preview");
        box.hidden = false; box.textContent = "正在生成脱敏预览…";
        let preview;
        try {
          preview = await api("/api/production/preview", "POST", {text: $("#production-text").value, names});
        } catch (error) {
          if (revision !== productionRevision || box.isConnected === false) return;
          box.textContent = error.message;
          throw error;
        }
        if (revision !== productionRevision || box.isConnected === false) return;
        state.productionNames = names;
        state.productionPreview = preview;
        const summary = redactionSummary(preview.redactions);
        box.textContent = preview.text + (preview.redactions.length ? `\n\n已遮住 ${preview.redactions.length} 处（${summary}）。` : "\n\n未检出需遮蔽的密钥、邮箱、路径或指定客户名；请人工复核确认不含敏感信息。");
        notice("这是脱敏预览，尚未写入。");
      }
      else if (button.dataset.action === "production-commit") {
        if (!state.productionPreview) throw new Error("请先预览脱敏（修改正文或客户名后需重新预览）。");
        const revision = productionRevision;
        button.disabled = true;
        const languagePair = ($("#production-pair")?.value || "").trim();
        await api("/api/production/commit", "POST", {preview: state.productionPreview, confirmed: true, languagePair, names: state.productionNames});
        if (revision !== productionRevision || languagePair !== ($("#production-pair")?.value || "").trim()) {
          notice("已写入上次确认的脱敏预览。当前编辑的内容已保留。"); return;
        }
        invalidateProductionPreview();
        if ($("#production-text")) $("#production-text").value = "";
        if ($("#production-names")) $("#production-names").value = "";
        const box = $("#production-preview"); if (box) { box.textContent = ""; box.hidden = true; }
        if (state.productionItems) await loadProductionList();
        notice("生产实例已写入，状态为待复核，不会进入训练导出。");
        if (state.view === "cases" && !state.filtersDirty) await refresh();
      }
      else if (button.dataset.action === "production-list") {
        await loadProductionList();
      }
      else if (button.dataset.productionReview) {
        openProductionReview(button.dataset.productionReview);
      }
      else if (button.dataset.action === "production-checklist" || button.dataset.action === "production-checklist-approved") {
        const onlyApproved = button.dataset.action === "production-checklist-approved";
        const pair = ($("#production-pair")?.value || "").trim();
        const params = new URLSearchParams();
        if (onlyApproved) params.set("only_approved", "true");
        if (pair) params.set("language_pair", pair);
        const suffix = params.toString() ? "?" + params.toString() : "";
        await downloadFile("/api/production/checklist" + suffix, "production-checklist.json", "清单导出失败。");
        notice(onlyApproved ? "已导出经核对的人工清单。不能据此自动判定。" : "已导出人工清单。不能据此自动判定。");
      }
      else if (button.dataset.export) {
        button.disabled = true;
        if (button.dataset.scope === "selected") {
          const ids = [...state.selected];
          if (!ids.length) throw new Error("请先勾选要导出的案例。");
          if (ids.length > 200) throw new Error("一次最多导出 200 条勾选案例。");
          await download(button.dataset.export, ids);
        } else await download(button.dataset.export);
      }
    } catch (error) { notice(error.message,true); }
    finally { button.disabled = false; if (state.view === "cases") updateSelection(); }
  });
  document.addEventListener("submit", async event => {
    const form = event.target; event.preventDefault();
    await submitting(form,async () => {
      if (typeof TEKnowledge !== "undefined" && await TEKnowledge.handleSubmit(form, knowledgeContext)) return;
      const data = new FormData(form);
      if (form.id === "quick-collect-form") {
        const stopMode = String(data.get("stop_mode") || "either");
        const maxCases = Math.max(1, Math.min(100, Math.round(Number(data.get("max_cases") || 5))));
        const maxDurationSeconds = Math.max(15, Math.min(1800, Math.round(Number(data.get("max_duration_minutes") || 2) * 60)));
        const topic = String(data.get("topic") || "").trim();
        await api("/api/quick-collect", "POST", {
          stop_mode: stopMode,
          max_cases: stopMode === "duration" ? 100 : maxCases,
          max_duration_seconds: stopMode === "cases" ? 600 : maxDurationSeconds,
          topic,
        });
        state.editorDirty = false;
        $("#editor").close();
        notice("模型快速采集已加入队列，可在运行记录中查看进度。");
        if (discardFilterDraft()) await navigate("runs");
      } else if (form.id === "plan-form") {
        const id = form.dataset.id, run = event.submitter?.name === "save-run";
        const tracked = knowledgeContext.trackEditor(form);
        const saved = await api(id ? `/api/plans/${id}` : "/api/plans",id ? "PUT" : "POST",planPayload(form));
        // If enqueue fails, retain the saved id and form so retry updates this
        // plan instead of accidentally creating a duplicate.
        form.dataset.id = saved.id || id || "";
        if (run) {
          try { await api(`/api/plans/${form.dataset.id}/run`,"POST"); }
          catch (error) { throw new Error(`计划已保存，但本次启动未成功：${error.message} 可修改后重试，或关闭窗口查看运行记录。`); }
        }
        if (!finishEditorSave(form,tracked,saved,run ? "计划已保存，采集任务已加入队列。" : "采集计划已保存。")) return;
        if (discardFilterDraft()) await navigate(run ? "runs" : "plans");
      } else if (form.id === "case-filters") {
        if (data.get("start_date") && data.get("end_date") && data.get("start_date") > data.get("end_date")) throw new Error("发布日期起始日期不能晚于结束日期。");
        state.filters = {...Object.fromEntries(data.entries()), run_id: state.filters.run_id || ""}; state.casePage = 1; await refresh();
      } else if (form.id === "source-search") {
        locateSource(data.get("query"));
      } else if (form.id === "article-filters") {
        state.articleStatus = data.get("status"); state.articlePlan = data.get("plan_id"); state.articlePage = 1; await refresh();
      } else if (form.id === "model-settings") {
        const serial = state.serial, revision = form.dataset.editRevision;
        const body = Object.fromEntries(data.entries());
        body.max_output_tokens = Number(body.max_output_tokens); body.json_mode = data.has("json_mode"); body.clear_key = data.has("clear_key");
        const saved = await api("/api/settings","PUT",body);
        if (serial !== state.serial || form.isConnected === false) return;
        state.boot.settings = saved;
        if (revision !== form.dataset.editRevision) {
          const key = form.elements?.api_key;
          if (key && key.value === body.api_key) key.value = "";
          notice("模型设置已保存。保存期间的新修改已保留，尚未保存。");
          return;
        }
        state.settingsDirty = false;
        ++settingsRevision;
        $("#content").innerHTML = renderedHtml = renderSettings();
        notice("模型设置已保存，密钥不会读回浏览器。");
      } else if (form.id === "production-review-form") {
        const tracked = knowledgeContext.trackEditor(form);
        const reviewer = String(data.get("reviewer") || "").trim();
        const payload = {
          version: Number(form.dataset.version || 1),
          approval: String(data.get("approval") || "pending"),
          reviewer,
          review_note: String(data.get("review_note") || "").trim(),
          language_pair: String(data.get("language_pair") || "").trim(),
        };
        const saved = await api(`/api/production/${encodeURIComponent(form.dataset.id)}`, "PUT", payload);
        rememberReviewer(reviewer);
        finishEditorSave(form,tracked,saved,"生产实例核对状态已保存。");
        try { await loadProductionList(); }
        catch (error) { notice("生产实例核对状态已保存，但列表刷新失败：" + error.message,true); }
      } else if (form.id === "case-form" || form.id === "manual-case") {
        const body = Object.fromEntries(caseKeys.map(key => [key,data.get(key) || ""]));
        body.error_spans = String(data.get("error_spans") || "").split(/[\r\n|;；]+/).map(s => s.trim()).filter(Boolean);
        const manual = form.id === "manual-case", owner = manual ? state.activeArticle : state.activeCase;
        const dialog = $(manual ? "#article-dialog" : "#editor"), submitted = JSON.stringify([...data]);
        const next = !manual && event.submitter?.name === "review-next";
        if (!manual) {
          Object.assign(body,{version:Number(form.dataset.version),status:data.get("status"),reviewer:data.get("reviewer"),review_note:data.get("review_note"),holdout:data.has("holdout")});
          if (body.status === "verified") {
            const missing = reviewMissing(body,state.activeCase?.status);
            if (missing.length) throw new Error("确认案例前请补齐：" + missing.join("、") + "。");
          } else if (body.status === "rejected" && !TE.normalized(body.review_note)) {
            throw new Error("否决案例请填写本次复核说明。");
          }
        }
        const result = await api(manual ? `/api/articles/${form.dataset.id}/cases` : `/api/cases/${form.dataset.id}`,manual ? "POST" : "PUT",body);
        if (!manual && body.reviewer) rememberReviewer(body.reviewer);
        if (typeof TEKnowledge !== "undefined") TEKnowledge.invalidate();
        const message = manual ? (result.inserted ? "已补录待复核案例。" : "重复案例已合并来源。") : "复核已保存，修订历史已记录。";
        // Saving does not lock fields or navigation: only finish the submitted
        // form, never a replacement dialog or edits made after the request began.
        const current = dialog.open && form.isConnected !== false && owner === (manual ? state.activeArticle : state.activeCase);
        if (!current) { notice(message); await refresh(); return; }
        if (JSON.stringify([...new FormData(form)]) !== submitted) {
          state[manual ? "articleDirty" : "editorDirty"] = true;
          if (!manual) {
            form.dataset.version = String(result.version);
            state.activeCase = result;
            $("#case-review-summary").innerHTML = caseReviewSummary(result);
            updateReadiness(form);
          }
          retainedDraft(form,message);
          await refresh(); return;
        }
        state[manual ? "articleDirty" : "editorDirty"] = false;
        const leavingQueue = !manual && !next && state.queue;
        dialog.close();
        const serial = ++detailSerial;
        notice(message);
        if (!manual) {
          if (next) {
            state.queue ||= {filters:{...state.filters,status:"pending"},seen:new Set()};
            state.queue.seen.add(form.dataset.id);
            await refresh();
            if (serial !== detailSerial) return;
            try { await nextPending(); } catch (error) { notice("本条复核已保存，但下一条读取失败：" + error.message,true); }
            return;
          }
          state.queue = null;
        }
        await refresh();
        if (leavingQueue && serial === detailSerial) focusReviewEntry();
      }
    });
  });
  function invalidateProductionPreview() {
    state.productionPreview = null;
    state.productionNames = [];
    return ++productionRevision;
  }
  function changed(event) {
    const target = event.target;
    if (target?.id === "quick-jump-input") {
      renderQuickJump(target.value);
      return;
    }
    if (target?.id === "production-text" || target?.id === "production-names") {
      invalidateProductionPreview();
      const box = $("#production-preview");
      if (box && !box.hidden) box.textContent = "输入已修改，请重新点击“预览脱敏”后再写入。";
      return;
    }
    if (target.dataset && target.dataset.selectCase) {
      if (target.checked && !state.selected.has(target.dataset.selectCase) && state.selected.size >= 200) {
        target.checked = false; notice("一次最多勾选 200 条案例，请先导出或清除部分选择。",true);
      } else if (target.checked) state.selected.add(target.dataset.selectCase); else state.selected.delete(target.dataset.selectCase);
      updateSelection();
      return;
    }
    const form = target.closest?.("form");
    if (!form) return;
    if (form.id === "quick-collect-form") {
      if (target.name === "stop_mode") updateQuickCollectFields(form);
      return;
    }
    if (form.id === "model-settings" && form.isConnected !== false) {
      state.settingsDirty = true;
      form.dataset.editRevision = String(++settingsRevision);
      const result = $("#model-test-result");
      if (result) { result.hidden = true; result.textContent = ""; }
      return;
    }
    if (typeof TEKnowledge !== "undefined" && TEKnowledge.updateFilterDraft?.(form)) {
      const draftNote = $("#knowledge-filter-draft");
      if (draftNote) draftNote.hidden = !TEKnowledge.hasFilterDraft();
      return;
    }
    if (form.id === "case-filters" && target.name === "sort" && !state.filtersDirty) {
      if (target.value === (state.filters.sort || "collected")) return;
      state.filters = {...state.filters, sort: target.value}; state.casePage = 1;
      state.filtersDirty = false; const note = $("#filter-draft-note"); if (note) note.hidden = true;
      refresh();
      return;
    }
    if (["case-form","plan-form","knowledge-review","knowledge-rule-review","knowledge-rule-spec","knowledge-observed",
         "knowledge-settings","knowledge-import","knowledge-gap-plan","production-review-form"].includes(form.id)) {
      // Closing a dialog can deliver the focused control's deferred change event.
      if (!$("#editor").open || form.isConnected === false) return;
      state.editorDirty = true;
      form.dataset.editRevision = String(++editorEditRevision);
      if (form.id === "case-form") updateReadiness(form);
      if (form.id === "knowledge-rule-spec") {
        const result = form.querySelector("#rule-dry-run-result");
        if (result) result.textContent = "";
      }
    }
    if (form.id === "manual-case") state.articleDirty = true;
    if (form.id === "case-filters") {
      const draft = Object.fromEntries(new FormData(form));
      // When other filters are being edited, keep sorting in the same draft.
      state.filtersDirty = [...new Set([...Object.keys(draft),...Object.keys(state.filters)])].some(key => key !== "run_id" && (key === "sort" ? (draft[key] || "collected") !== (state.filters[key] || "collected") : (draft[key] || "") !== (state.filters[key] || "")));
      $("#filter-draft-note").hidden = !state.filtersDirty;
    }
  }
  document.addEventListener("input",changed);
  document.addEventListener("change",changed);
  document.addEventListener("cancel",event => {
    if (["editor","article-dialog"].includes(event.target.id) && !discardDraft(event.target.id)) event.preventDefault();
    else if (["editor","article-dialog"].includes(event.target.id)) { detailSerial++; if (typeof TEKnowledge !== "undefined") TEKnowledge.cancelDetails(); if (event.target.id === "editor") state.queue = null; }
  },true);
  document.addEventListener("keydown", event => {
    if (event.repeat || event.isComposing || event.keyCode === 229) return;
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && String(event.key || "").toLowerCase() === "k") {
      if (!state.boot) return;
      event.preventDefault();
      openQuickJump();
      return;
    }
    if (event.altKey || event.metaKey || event.shiftKey) return;
    if (!event.ctrlKey || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
    const tag = event.target && event.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (event.target && event.target.isContentEditable)) return;
    const editor = $("#editor");
    if (!editor || !editor.open || state.queue || !state.activeCase || state.view !== "cases") return;
    const index = state.pageIds.indexOf(state.activeCase.id);
    const next = state.pageIds[index + (event.key === "ArrowLeft" ? -1 : 1)];
    if (!next) return;
    event.preventDefault();
    openCase(next);
  });
  if (typeof window !== "undefined") window.addEventListener("beforeunload",event => {
    if (state.editorDirty || state.articleDirty || state.settingsDirty) { event.preventDefault(); event.returnValue = ""; }
  });
  refresh();
  let lastPollAt = 0;
  setInterval(() => {
    // Live runs refresh on the model hub's 2.5s cadence; idle views keep the 7s tick.
    const active = (state.dashboard?.runs || []).some(r => ["queued","running"].includes(r.status));
    if (Date.now() - lastPollAt < (active ? 2500 : 7000)) return;
    lastPollAt = Date.now();
    if (state.boot && !refreshController && ["overview","plans","runs"].includes(state.view) && !document.querySelector("dialog[open]") && !document.hidden && !document.querySelector("details[open]")) refresh({poll:true});
  },2500);
}
