"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const knowledgeSource = fs.readFileSync(path.join(__dirname, "../web/knowledge.js"), "utf8");
const commonSource = fs.readFileSync(path.join(__dirname, "../web/common.js"), "utf8");
const tick = () => new Promise(resolve => setImmediate(resolve));
const response = data => ({ok:true, json:async () => data});
const dashboard = {stats:{cases:0, articles:0, statuses:{}, categories:{}}, plans:[], runs:[]};
const knowledgeDashboard = "/api/knowledge/dashboard?compact=true";
const knowledgeRules = "/api/knowledge/rules?compact=true";
const boot = {version:"test", token:"session", default_plan:{search:"google_news_rss", keywords:[], language_pairs:[], regions:[], feed_urls:[], page_urls:[], include_domains:[], exclude_domains:[], exclude_keywords:[], content_types:[], origins:[]}, content_types:{}, origins:{}, settings:{}, error_types:{}, statuses:{}};

// Run the actual browser entrypoint with a minimal DOM, retaining async handlers.
function form(id, fields={}, dataset={}) {
  const result = {id, fields, dataset, errors:[], attrs:{},
    setAttribute(k,v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
    querySelectorAll:() => [], querySelector:() => null, prepend(node) { this.errors.push(node); }};
  return result;
}
class FormDataStub {
  constructor(form) { this.values = Object.entries(form.fields || {}); }
  get(key) { return this.values.find(([name]) => name === key)?.[1] ?? null; }
  getAll(key) { return this.values.filter(([name]) => name === key).map(([,value]) => value); }
  has(key) { return this.values.some(([name]) => name === key); }
  entries() { return this.values[Symbol.iterator](); }
  [Symbol.iterator]() { return this.entries(); }
}
function start(fetchOverride, confirmResult=true, includeKnowledge=false) {
  const nodes = new Map(), handlers = {}, intervals = [], requests = [];
  const document = {hidden:false, querySelector(selector) {
    if (selector === "dialog[open]" || selector === "details[open]") return null;
    if (!nodes.has(selector)) nodes.set(selector, {innerHTML:"", textContent:"", attrs:{}, classList:{toggle() {}},
      setAttribute(k,v) { this.attrs[k] = v; }, insertAdjacentHTML(_where, html) { this.innerHTML = html + this.innerHTML; }, scrollIntoView() {}, showModal() { this.open = true; }, close() { this.open = false; }});
    return nodes.get(selector);
  }, querySelectorAll:selector => [...nodes.values()].filter(node => node.matches?.(selector)), createElement:() => ({setAttribute() {},scrollIntoView() {}}), addEventListener:(type, handler) => { handlers[type] = handler; }};
  const fetch = async (url, options) => {
    requests.push({url, options});
    const result = fetchOverride?.(url, options, requests);
    if (result !== undefined) return result;
    return response(url === "/api/bootstrap" ? structuredClone(boot) : url.startsWith("/api/dashboard") ? structuredClone(dashboard) : {});
  };
  const context = vm.createContext({document, fetch, FormData:FormDataStub, confirm:() => confirmResult, AbortController, URL, URLSearchParams, setTimeout, setInterval:fn => intervals.push(fn)});
  vm.runInContext(commonSource,context);
  if (includeKnowledge) vm.runInContext(knowledgeSource,context);
  vm.runInContext(source,context);
  return {nodes, requests, intervals, click:async (dataset={}, id="") => {
    const button = {dataset, id, disabled:false};
    await handlers.click({target:{closest:() => button}});
  }, submit:async (form, name="") => handlers.submit({target:form,submitter:{name},preventDefault() {}}),
  input:form => handlers.input({target:{closest:() => form}}),
  change:target => handlers.change({target}),
  keydown:event => handlers.keydown(event),
  cancel:id => { let prevented = false; handlers.cancel({target:{id},preventDefault() { prevented = true; }}); return prevented; }};
}

test("a temporary demo cannot claim durability even after changing views", async () => {
  const app = start(url => url === "/api/bootstrap" ? response({...boot,storage:"memory"}) : undefined);
  await tick();
  assert.match(app.nodes.get("#version").textContent, /重启清空/);
  assert.equal(app.nodes.get("#demo-warning").hidden, false);
  await app.click({view:"plans"});
  assert.equal(app.nodes.get("#demo-warning").hidden, false);
});

test("source conversion runs on request only and escapes the displayed domain", async () => {
  const app = start(url => url === "/api/bootstrap" ? response({...boot,storage:"sqlite"})
    : url === "/api/analytics/sources" ? response({total:1,items:[{host:"<bad>",pages:3,with_cases:2,verified:1}]}) : undefined);
  await tick();
  assert.equal(app.requests.some(r => r.url === "/api/analytics/sources"),false);
  await app.click({action:"source-outcomes"});
  const html = app.nodes.get("#source-outcomes").innerHTML;
  assert.match(html,/33\.3%/);
  assert.match(html,/&lt;bad&gt;/);
});

test("quick collection ignores hidden inputs and keeps the session token", async () => {
  for (const [mode, cases, seconds] of [["duration",100,90],["cases",7,600],["either",7,90]]) {
    const app = start(url => url === "/api/bootstrap" ? response({...boot,storage:"sqlite",settings:{model:"local-test"}}) : undefined);
    await tick();
    assert.equal(app.nodes.get("#demo-warning").hidden,true);
    await app.submit(form("quick-collect-form",{stop_mode:mode,max_cases:"7",max_duration_minutes:"1.5",topic:" 软件 "}));
    const {options} = app.requests.find(r => r.url === "/api/quick-collect");
    assert.deepEqual(JSON.parse(options.body),{stop_mode:mode,max_cases:cases,max_duration_seconds:seconds,topic:"软件"});
    assert.equal(options.headers["X-TE-Token"],"session");
  }
});

test("failed bootstrap can recover through the refresh button", async () => {
  let failed = true;
  const app = start(url => {
    if (url === "/api/bootstrap" && failed) { failed = false; return Promise.reject(new Error("offline")); }
  });
  await tick();
  assert.match(app.nodes.get("#content").innerHTML, /无法读取工作台.*重试/);
  assert.doesNotMatch(app.nodes.get("#content").innerHTML, /offline/);
  await app.click({}, "refresh");
  assert.equal(app.requests.filter(r => r.url === "/api/bootstrap").length, 2);
  assert.match(app.nodes.get("#content").innerHTML, /累计案例/);
  assert.equal(app.nodes.get("#content").attrs["aria-busy"], "false");
  assert.equal(app.nodes.get("#notice").hidden, true);
});

test("a second submit is ignored until the plan request settles", async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const app = start(url => url === "/api/plans" ? pending : undefined);
  await tick();
  await app.click({action:"new-plan",mode:"rules"});
  const draft = form("plan-form",{name:"One save"});
  const save = {disabled:false}, locked = {disabled:true};
  draft.querySelectorAll = () => [save, locked];
  const first = app.submit(draft);
  await app.submit(draft);
  assert.equal(app.requests.filter(r => r.url === "/api/plans").length, 1);
  assert.equal(draft.attrs["aria-busy"], "true");
  assert.equal(save.disabled, true);
  release(response({id:"saved"}));
  await first;
  assert.equal(draft.attrs["aria-busy"], undefined);
  assert.equal(save.disabled, false);
  assert.equal(locked.disabled, true);
});

test("a non-JSON success response cannot report a saved plan or discard its draft", async () => {
  let malformed = true;
  const app = start(url => {
    if (url === "/api/plans") return malformed
      ? {ok:true,json:async () => { throw new SyntaxError("HTML response"); }}
      : response({id:"saved"});
  },false);
  await tick();
  await app.click({action:"new-plan",mode:"rules"});
  const draft = form("plan-form",{name:"Keep this draft"});
  app.input(draft);
  await app.submit(draft);
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(app.cancel("editor"),true);
  assert.match(draft.errors[0].textContent,/无法识别/);
  assert.doesNotMatch(app.nodes.get("#notice").textContent,/已保存/);
  malformed = false;
  await app.submit(draft);
  assert.equal(app.nodes.get("#editor").open,false);
});

test("malformed bootstrap remains retryable instead of caching an invalid session", async () => {
  let malformed = true;
  const app = start(url => url === "/api/bootstrap" && malformed
    ? {ok:true,json:async () => { throw new SyntaxError("HTML response"); }} : undefined);
  await tick();
  assert.match(app.nodes.get("#content").innerHTML,/无法识别.*重试/);
  malformed = false;
  await app.click({},"retry-load");
  assert.equal(app.requests.filter(r => r.url === "/api/bootstrap").length,2);
  assert.match(app.nodes.get("#content").innerHTML,/累计案例/);
});

test("article refresh falls back from an emptied last page and retains the applied scope", async () => {
  let total = 31;
  const article = {id:"a",url:"https://example.test/a",title:"Visible source",status:"lead"};
  const app = start(url => {
    if (!url.startsWith("/api/articles?")) return;
    const number = Number(new URL(url,"http://localhost").searchParams.get("page"));
    return response({items:number === 1 || total > 30 ? [article] : [],total,page:number,page_size:30});
  });
  await tick();
  await app.click({runArticles:"run-scope"});
  await app.submit(form("article-filters",{status:"lead",plan_id:"plan-scope"}));
  await app.click({page:"articles",step:"1"});
  assert.match(app.nodes.get("#content").innerHTML,/第 2 \/ 2 页/);
  total = 30;
  await app.click({},"refresh");
  assert.match(app.nodes.get("#content").innerHTML,/第 1 \/ 1 页/);
  const params = new URL(app.requests.at(-1).url,"http://localhost").searchParams;
  assert.equal(params.get("page"),"1");
  assert.equal(params.get("status"),"lead");
  assert.equal(params.get("plan_id"),"plan-scope");
  assert.equal(params.get("run_id"),"run-scope");
});

test("auto refresh does not overlap a slow request", async () => {
  let finish;
  const app = start(url => url.startsWith("/api/dashboard") ? new Promise(resolve => { finish = resolve; }) : undefined);
  await tick();
  app.intervals[0](); app.intervals[0]();
  assert.equal(app.requests.filter(r => r.url.startsWith("/api/dashboard")).length, 1);
  finish(response(dashboard));
  await tick();
  assert.match(app.nodes.get("#content").innerHTML, /累计案例/);
});

test("navigation aborts the previous read and stale results cannot overwrite the view", async () => {
  let finish, oldSignal;
  const app = start((url, options) => {
    if (url.startsWith("/api/dashboard") && !finish) {
      oldSignal = options.signal;
      return new Promise(resolve => { finish = resolve; });
    }
  });
  await tick();
  await app.click({view:"plans"});
  assert.equal(oldSignal.aborted, true);
  const html = app.nodes.get("#content").innerHTML;
  assert.match(html, /创建第一份采集计划/);
  finish(response(dashboard));
  await tick();
  assert.equal(app.nodes.get("#content").innerHTML, html);
});

test("plan editor preserves every backend search provider", async () => {
  const providers = ["google_news_rss", "bing_news", "bing_web", "gdelt", "none"];
  for (const provider of providers) {
    const app = start(url => url === "/api/bootstrap" ? response({...structuredClone(boot), default_plan:{...structuredClone(boot.default_plan), search:provider}}) : undefined);
    await tick();
    await app.click({}, "new-plan");
    const html = app.nodes.get("#editor-body").innerHTML;
    const select = html.match(/<select name="search">([\s\S]*?)<\/select>/)[1];
    assert.match(select, new RegExp(`value="${provider}" selected`));
    assert.equal((select.match(/ selected/g) || []).length, 1);
    for (const value of providers) assert.ok(select.includes(`value="${value}"`));
  }
});

test("collection mode entries save the existing boolean contract and preserve edited modes", async () => {
  for (const mode of ["rules", "llm"]) {
    const app = start();
    await tick();
    await app.click({view:"plans"});
    assert.match(app.nodes.get("#content").innerHTML,/新建免模型采集/);
    assert.match(app.nodes.get("#content").innerHTML,/新建 API 辅助采集/);
    await app.click({action:"new-plan",mode});
    const html = app.nodes.get("#editor-body").innerHTML;
    const enabled = mode === "llm";
    assert.match(html,new RegExp(`value="${enabled}" selected`));
    const provider = html.match(/<select name="search">([\s\S]*?)<\/select>/)[1];
    assert.match(provider,/value="bing_news" selected/);
    await app.submit(form("plan-form",{name:"test",search:"none",page_urls:"https://example.com/",use_llm:String(enabled)}));
    const body = JSON.parse(app.requests.find(r => r.url === "/api/plans" && r.options.method === "POST").options.body);
    assert.equal(body.use_llm,enabled);
    assert.equal("mode" in body,false);

    const plan = {...structuredClone(boot.default_plan), id:"existing",use_llm:enabled};
    const editor = start(url => url.startsWith("/api/dashboard") ? response({...dashboard,plans:[plan]}) : undefined);
    await tick();
    await editor.click({plan:"existing"});
    assert.match(editor.nodes.get("#editor-body").innerHTML,new RegExp(`value="${enabled}" selected`));
    assert.match(editor.nodes.get("#editor-body").innerHTML,/value="google_news_rss" selected/);
  }
});

test("failed discovery offers source repair without requiring a model", async () => {
  const plan = {...structuredClone(boot.default_plan),id:"plan"};
  const run = {id:"run",plan_id:"plan",plan_name:"test",status:"failed",counts:{errors:2,fetched:0},events:[],plan_snapshot:{use_llm:false}};
  const app = start(url => url.startsWith("/api/dashboard") ? response({...dashboard,plans:[plan],runs:[run]}) : undefined);
  await tick();
  await app.click({view:"runs"});
  assert.ok(app.requests.some(request => request.url === "/api/dashboard?logs=0"));
  assert.ok(app.requests.some(request => request.url === "/api/dashboard"));
  const html = app.nodes.get("#content").innerHTML;
  assert.match(html,/本轮没有读到正文/);
  assert.match(html,/修改来源与采集方式/);
  assert.match(html,/开启模型 API 不能解除来源限制/);
  await app.click({plan:"plan"});
  assert.equal(app.nodes.get("#editor").open,true);
});

test("AI collection preset is an editable bounded manual plan with unknown attribution retained", async () => {
  const original = structuredClone(boot.default_plan);
  const app = start();
  await tick();
  assert.match(app.nodes.get("#content").innerHTML, /新建 AI 错译采集/);
  await app.click({action:"new-plan",mode:"ai"});
  const html = app.nodes.get("#editor-body").innerHTML;
  assert.match(html, /ChatGPT mistranslation/);
  assert.match(html, /AI 翻译 错误/);
  assert.match(html, /name="max_llm_calls"[^>]*value="3"/);
  assert.match(html, /name="max_pages"[^>]*value="10"/);
  assert.match(html, /name="include_unknown_scope" checked/);
  assert.doesNotMatch(html, /name="enabled" checked/);
  assert.match(html, /value="false" selected/);
  assert.match(html, /保存并立即采集/);
  assert.equal(app.requests.filter(r => r.options?.method === "POST").length, 0);
  assert.deepEqual(boot.default_plan, original);
});

test("save and run queues the saved plan and opens its execution feedback", async () => {
  const app = start(url => url === "/api/plans" ? response({id:"saved-plan"}) : undefined);
  await tick();
  await app.click({action:"new-plan",mode:"ai"});
  await app.submit(form("plan-form",{name:"AI errors",search:"none",page_urls:"https://example.com/"}),"save-run");
  const mutations = app.requests.filter(r => r.options?.method === "POST");
  assert.deepEqual(mutations.map(r => r.url), ["/api/plans", "/api/plans/saved-plan/run"]);
  assert.equal(app.nodes.get("#editor").open, false);
  assert.equal(app.nodes.get("#page-title").textContent, "运行记录");
});

test("failed enqueue keeps the saved plan id so a retry does not duplicate the plan", async () => {
  let failed = true;
  const app = start(url => {
    if (url === "/api/plans" || url === "/api/plans/saved-plan") return response({id:"saved-plan"});
    if (url === "/api/plans/saved-plan/run" && failed) return {ok:false,json:async () => ({detail:"请先填写提取模型"})};
  });
  await tick();
  await app.click({action:"new-plan",mode:"ai"});
  const editor = form("plan-form",{name:"AI errors",use_llm:"true"});
  await app.submit(editor,"save-run");
  assert.equal(editor.dataset.id,"saved-plan");
  assert.equal(app.nodes.get("#editor").open,true);
  assert.match(editor.errors[0].textContent,/计划已保存，但本次启动未成功/);
  failed = false;
  await app.submit(editor,"save-run");
  assert.equal(app.requests.filter(r => r.url === "/api/plans" && r.options?.method === "POST").length,1);
  assert.equal(app.requests.filter(r => r.url === "/api/plans/saved-plan" && r.options?.method === "PUT").length,1);
  assert.equal(app.nodes.get("#editor").open,false);
});

test("edits made during enqueue stay on the saved plan and retry updates it", async () => {
  let finish;
  const app = start(url => {
    if (url === "/api/plans" || url === "/api/plans/saved") return response({id:"saved"});
    if (url === "/api/plans/saved/run") return new Promise(resolve => { finish = resolve; });
  },false);
  await tick(); await app.click({action:"new-plan"});
  const draft = form("plan-form",{name:"Original"});
  app.input(draft);
  const saving = app.submit(draft,"save-run"); await tick();
  draft.fields.name = "New name"; app.input(draft);
  finish(response({id:"run"})); await saving;
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(app.cancel("editor"),true);
  assert.match(app.nodes.get("#notice").textContent,/加入队列.*新修改已保留/);
  await app.submit(draft);
  const retry = app.requests.find(r => r.options.method === "PUT");
  assert.equal(retry.url,"/api/plans/saved");
  assert.equal(JSON.parse(retry.options.body).name,"New name");
  assert.equal(app.nodes.get("#editor").open,false);
  assert.equal(app.requests.filter(r => r.url.endsWith("/run")).length,1);
});

test("late plan save does not navigate away from a replacement editor",async () => {
  let finish;
  const app = start(url => url === "/api/plans" ? new Promise(resolve => { finish = resolve; }) : undefined,false);
  await tick(); await app.click({action:"new-plan"});
  const saving = app.submit(form("plan-form",{name:"Original"})); await tick();
  await app.click({close:"editor"}); await app.click({action:"new-plan",mode:"ai"});
  app.input(form("plan-form",{name:"Unsaved"}));
  finish(response({id:"first"})); await saving;
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(app.cancel("editor"),true);
  assert.match(app.nodes.get("#editor-body").innerHTML,/AI 翻译 错误/);
  assert.doesNotMatch(app.nodes.get("#content").innerHTML,/创建第一份采集计划/);
});

test("a completed lead-only run explains the missing evidence and links to its sources", async () => {
  const run = {id:"lead-run",plan_id:"plan",plan_name:"AI errors",status:"completed",counts:{fetched:1,leads:1},events:[]};
  const app = start(url => url.startsWith("/api/dashboard") ? response({...dashboard,runs:[run]}) : undefined);
  await tick();
  await app.click({view:"runs"});
  const html = app.nodes.get("#content").innerHTML;
  assert.match(html,/尚未形成证据完整的错误案例/);
  assert.match(html,/整理本轮线索/);
  assert.match(html,/data-run-articles="lead-run"/);
});

test("source example opens an unsaved free plan without search or automatic execution", async () => {
  const app = start();
  await tick();
  await app.click({action:"new-plan",mode:"source"});
  const html = app.nodes.get("#editor-body").innerHTML;
  assert.match(html,/value="false" selected/);
  assert.match(html,/value="none" selected/);
  assert.match(html,/our-languages\.canada\.ca/);
  assert.doesNotMatch(html,/name="enabled" checked/);
  assert.equal(app.requests.some(r => r.options.method === "POST"),false);
});

test("active rate limited runs show progress and relevant advice instead of a final failure", async () => {
  const run = {id:"run",plan_id:"plan",plan_name:"test",status:"running",counts:{errors:3,fetched:0},events:[{message:"来源返回 HTTP 429。"}],plan_snapshot:{use_llm:false}};
  const app = start(url => url.startsWith("/api/dashboard") ? response({...dashboard,runs:[run]}) : undefined);
  await tick();
  await app.click({view:"runs"});
  const html = app.nodes.get("#content").innerHTML;
  assert.match(html,/任务仍在进行/);
  assert.match(html,/来源正在限流/);
  assert.doesNotMatch(html,/本轮没有读到正文/);
  assert.match(html,/用公开正文创建免模型计划/);
});

test("an obsolete settings response cannot replace the latest settings", async () => {
  let finish;
  const app = start(url => {
    if (url === "/api/settings") {
      if (!finish) return new Promise(resolve => { finish = resolve; });
      return response({model:"current-model"});
    }
  });
  await tick();
  const first = app.click({view:"settings"});
  await tick();
  await app.click({view:"settings"});
  const html = app.nodes.get("#content").innerHTML;
  assert.match(html, /current-model/);
  finish(response({model:"obsolete-model"}));
  await first;
  assert.equal(app.nodes.get("#content").innerHTML, html);
});

test("model edits invalidate old probes and survive saving and navigation until saved", async () => {
  let probe, save;
  const app = start((url,options) => {
    if (url === "/api/settings/test") return new Promise(resolve => { probe = resolve; });
    if (url === "/api/settings") return options.method === "PUT"
      ? new Promise(resolve => { save = resolve; }) : response({model:"one"});
  },false);
  await tick(); await app.click({view:"settings"});
  const draft = form("model-settings",{model:"two",api_key:"temporary",max_output_tokens:"1200"});
  draft.elements = {api_key:{value:"temporary"}};
  app.nodes.set("#model-settings",draft); app.input(draft);
  const testing = app.click({action:"test-model"}); await tick();
  const saving = app.submit(draft); await tick();
  draft.fields.model = "three"; app.input(draft);
  probe(response({message:"Old probe"})); await testing;
  assert.equal(app.nodes.get("#model-test-result").hidden,true);
  assert.doesNotMatch(app.nodes.get("#notice").textContent,/Old probe/);
  save(response({model:"two",has_key:true})); await saving;
  assert.equal(draft.elements.api_key.value,"");
  assert.match(app.nodes.get("#notice").textContent,/新修改已保留/);
  await app.click({view:"overview"}); await app.click({},"refresh");
  assert.equal(app.nodes.get("#page-title").textContent,"提取模型");
  assert.equal(app.requests.filter(r => r.url === "/api/settings" && r.options.method === "GET").length,1);
  draft.fields.api_key = "";
  const retry = app.submit(draft); await tick();
  assert.equal(JSON.parse(app.requests.at(-1).options.body).model,"three");
  save(response({model:"three",has_key:true})); await retry;
  assert.match(app.nodes.get("#content").innerHTML,/value="three"/);
  assert.doesNotMatch(app.nodes.get("#content").innerHTML,/temporary/);
  await app.click({view:"overview"});
  assert.equal(app.nodes.get("#page-title").textContent,"概览");
});

test("a model save that finishes after leaving settings cannot repaint the new page",async () => {
  let finish;
  const app = start((url,options) => url === "/api/settings" && options.method === "PUT"
    ? new Promise(resolve => { finish = resolve; }) : undefined);
  await tick(); await app.click({view:"settings"});
  const saving = app.submit(form("model-settings",{model:"first"})); await tick();
  await app.click({view:"plans"});
  const content = app.nodes.get("#content").innerHTML;
  finish(response({model:"first"})); await saving;
  assert.equal(app.nodes.get("#content").innerHTML,content);
});

test("controls explain an unavailable bootstrap without opening a broken editor", async () => {
  const app = start(url => url === "/api/bootstrap" ? Promise.reject(new Error("offline")) : undefined);
  await tick();
  await app.click({}, "new-plan");
  assert.match(app.nodes.get("#notice").textContent, /点击刷新重试/);
  assert.equal(app.nodes.has("#editor"), false);
});

test("text and source links remain inert", () => {
  const {escape, safeUrl, lines} = require("../web/app.js");
  assert.equal(escape('<script>"&'), "&lt;script&gt;&quot;&amp;");
  assert.equal(safeUrl("javascript:alert(1)"), "");
  assert.equal(safeUrl("https://user:pass@example.com/"), "");
  assert.deepEqual(lines(" a\r\na\n b \n"), ["a", "b"]);
});

const candidate = (id, extra={}) => ({id,version:1,status:"pending",source_lang:"en",target_lang:"zh",region:"unknown",content_type:"other",translation_origin:"unknown",
  source_text:"source " + id,translated_text:"wrong " + id,corrected_text:"right " + id,error_type:"mistranslation",error_analysis:"Meaning changed",prevention:"Check context",
  evidence_quote:"evidence " + id,reviewer:"Reviewer",review_note:"",evidence:[],warnings:[],extraction_method:"structured",analysis_basis:"suggestion",...extra});
const page = (items, number=1, size=40, total=items.length) => ({items,total,page:number,page_size:size});

test("training readiness matches the actual eligibility rules", () => {
  const {trainingBlockers,reviewMissing,normalized} = require("../web/app.js");
  const c = candidate("one",{status:"verified"});
  assert.deepEqual(trainingBlockers(c),[]);
  assert.deepEqual(trainingBlockers({...c,status:"pending"}),["尚未人工复核"]);
  assert.deepEqual(trainingBlockers({...c,corrected_text:" \u0085\u3000"}),["未填写正确译文"]);
  assert.deepEqual(trainingBlockers({...c,corrected_text:"wrong\n\t one"}),["正确译文与错误译文相同"]);
  assert.deepEqual(trainingBlockers({...c,source_lang:"unknown"}),["语言对未知"]);
  assert.equal(normalized("a\u0085\u001c b"),"a b");
  assert.ok(reviewMissing({...c,reviewer:" "},"verified").includes("复核人"));
  assert.ok(reviewMissing(c,"verified").includes("本次复核说明"));
});

test("evidence lookup preserves literal text and escapes every highlighted character", () => {
  const {highlightText} = require("../web/app.js");
  const text = '<script>\n\t  A & B</script>\nNext';
  const result = highlightText(text,"<script> A & B</script>");
  assert.equal(result.count,1);
  assert.match(result.html,/<mark id="source-match-1">&lt;script&gt;\n\t  A &amp; B&lt;\/script&gt;<\/mark>/);
  assert.ok(!result.html.includes("<script>"));
  assert.equal(highlightText("A B","a b").count,0);
  assert.equal(highlightText("before","   ").html,"before");
  assert.equal(highlightText("x ".repeat(120),"x").count,120);
  assert.equal(highlightText("x ".repeat(120),"x").shown,100);
});

test("unapplied filters block export and invalid date ranges retain the applied scope", async () => {
  const app = start(url => url.startsWith("/api/cases?") ? response(page([])) : undefined);
  await tick(); await app.click({view:"cases"});
  const draft = form("case-filters",{status:"pending"});
  app.input(draft);
  await app.click({export:"csv"});
  assert.equal(app.requests.some(r => r.url.startsWith("/api/export/")),false);
  assert.match(app.nodes.get("#notice").textContent,/尚未应用/);
  await app.submit(form("case-filters",{start_date:"2026-09-28",end_date:"2026-09-01"}));
  assert.equal(app.requests.filter(r => r.url.startsWith("/api/cases?")).length,1);
  await app.submit(draft);
  assert.match(app.nodes.get("#content").innerHTML,/已应用范围/);
  assert.ok(app.requests.at(-1).url.includes("status=pending"));
});

test("continuous review retains applied filters and queries again after removing the current case", async () => {
  const cases = [candidate("one"),candidate("two")];
  const app = start((url,options) => {
    if (url.startsWith("/api/cases?")) {
      const params = new URL(url,"http://localhost").searchParams;
      const items = params.get("status") === "pending" ? cases.filter(c => c.status === "pending") : cases;
      return response(page(items,1,Number(params.get("page_size")) || 40));
    }
    if (url.startsWith("/api/cases/")) {
      const c = cases.find(c => url.endsWith("/" + c.id));
      if (options.method === "PUT") { Object.assign(c,JSON.parse(options.body)); return response(c); }
      return response({case:c,history:[]});
    }
  });
  await tick(); await app.click({view:"cases"});
  await app.submit(form("case-filters",{plan_id:"scope-plan",q:"needle",status:"pending"}));
  await app.click({action:"start-review"});
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="one"/);
  const current = form("case-form",{...cases[0],status:"verified"},{id:"one",version:"1"});
  app.input(current);
  await app.submit(current,"review-next");
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="two"/);
  const nextRead = app.requests.filter(r => r.url.startsWith("/api/cases?")).at(-1).url;
  assert.ok(nextRead.includes("plan_id=scope-plan") && nextRead.includes("q=needle") && nextRead.includes("status=pending"));
  await app.submit(form("case-form",{...cases[1],status:"verified"},{id:"two",version:"1"}),"review-next");
  assert.match(app.nodes.get("#notice").textContent,/队列已浏览完毕/);
  assert.equal(app.nodes.get("#editor").open,false);
});

test("case summaries show evidence counts and review scans only ids before fetching detail",async () => {
  const c = candidate("one",{status:"pending"});
  const app = start(url => {
    if (url.startsWith("/api/cases?")) {
      const view = new URL(url,"http://localhost").searchParams.get("view");
      if (view === "ids") return response(page([{id:"one"}],1,100));
      if (view === "summary") return response(page([{...c,evidence:undefined,evidence_count:7}]));
    }
    if (url === "/api/cases/one") return response({case:c,history:[]});
  });
  await tick(); await app.click({action:"start-review"});
  assert.match(app.nodes.get("#content").innerHTML,/7 份证据/);
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="one"/);
  assert.equal(app.requests.at(-1).url,"/api/cases/one");
});

test("a failed review stays open and never advances or discards edits", async () => {
  const c = candidate("one");
  const app = start((url,options) => url === "/api/cases/one" ? options.method === "PUT" ? {ok:false,json:async () => ({detail:"案例已有新修订"})} : response({case:c,history:[]}) : undefined,false);
  await tick(); await app.click({case:"one"});
  const draft = form("case-form",c,{id:"one",version:"1"}); app.input(draft);
  await app.submit(draft,"review-next");
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(draft.errors[0].textContent,"案例已有新修订");
  assert.equal(app.requests.some(r => r.url.startsWith("/api/cases?")),false);
  await app.click({close:"editor"});
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(app.cancel("editor"),true);
});

test("removing the only case on the last filtered page falls back to an existing page", async () => {
  let removed = false;
  const c = candidate("last");
  const app = start((url,options) => {
    if (url.startsWith("/api/cases?")) {
      const p = Number(new URL(url,"http://localhost").searchParams.get("page"));
      return response(page(p === 2 && removed ? [] : [c],p,40,removed ? 40 : 41));
    }
    if (url === "/api/cases/last") {
      if (options.method === "PUT") { removed = true; return response(c); }
      return response({case:c,history:[]});
    }
  });
  await tick(); await app.click({view:"cases"}); await app.click({page:"cases",step:"1"}); await app.click({case:"last"});
  await app.submit(form("case-form",{...c,status:"verified"},{id:"last",version:"1"}));
  assert.match(app.nodes.get("#content").innerHTML,/第 1 \/ 1 页/);
  assert.ok(app.requests.at(-1).url.includes("page=1"));
});

test("a slow article open protects manual edits made while it is loading", async () => {
  let finish;
  const article = id => ({id,text:"Body " + id,status:"lead",url:"https://example.test/" + id});
  const app = start(url => url === "/api/articles/one" ? response(article("one")) : url === "/api/articles/two" ? new Promise(resolve => { finish = resolve; }) : undefined,false);
  await tick(); await app.click({article:"one"});
  const html = app.nodes.get("#article-body").innerHTML;
  const opening = app.click({article:"two"}); await tick();
  app.input(form("manual-case",{source_text:"unsaved"},{id:"one"}));
  finish(response(article("two"))); await opening;
  assert.equal(app.nodes.get("#article-body").innerHTML,html);
  assert.equal(app.cancel("article-dialog"),true);
});

for (const manual of [false,true]) {
  const kind = manual ? "manual entry" : "case review";
  const dialog = manual ? "article-dialog" : "editor";
  const endpoint = id => manual ? `/api/articles/${id}/cases` : `/api/cases/${id}`;
  const detail = id => manual ? {id,text:"Body " + id,status:"lead",url:"https://example.test/" + id} : {case:candidate(id),history:[]};
  const open = id => manual ? {article:id} : {case:id};
  test(`saving a ${kind} retains edits made in flight`, async () => {
    let finish;
    const app = start((url,options) => {
      if (url === endpoint("one") && options.method !== "GET") return new Promise(resolve => { finish = resolve; });
      if (url === (manual ? "/api/articles/one" : "/api/cases/one")) return response(detail("one"));
    },false);
    await tick(); await app.click(open("one"));
    const draft = form(manual ? "manual-case" : "case-form",candidate("one"),{id:"one",version:"1"});
    app.input(draft);
    const saving = app.submit(draft,manual ? "" : "review-next"); await tick();
    draft.fields.prevention = "New unsaved prevention"; app.input(draft);
    finish(response(manual ? {inserted:true} : candidate("one",{version:2}))); await saving;
    assert.equal(app.nodes.get("#" + dialog).open,true);
    assert.equal(app.cancel(dialog),true);
    assert.match(app.nodes.get("#notice").textContent,/保存期间.*修改.*保留/);
    assert.equal(app.requests.some(r => r.url.startsWith("/api/cases?")),false);
    if (!manual) {
      assert.equal(draft.dataset.version,"2");
      assert.match(app.nodes.get("#case-review-summary").innerHTML,/版本 2/);
    }
    const retry = app.submit(draft); await tick();
    const sent = JSON.parse(app.requests.filter(r => r.url === endpoint("one") && r.options.method !== "GET").at(-1).options.body);
    assert.equal(sent.prevention,"New unsaved prevention");
    if (!manual) assert.equal(sent.version,2);
    finish(response(manual ? {inserted:false} : candidate("one",{version:3}))); await retry;
    assert.equal(app.nodes.get("#" + dialog).open,false);
  });
  test(`an old ${kind} save cannot close a newly opened draft`, async () => {
    let finish;
    const app = start((url,options) => {
      if (url === endpoint("one") && options.method !== "GET") return new Promise(resolve => { finish = resolve; });
      for (const id of ["one","two"]) if (url === (manual ? `/api/articles/${id}` : `/api/cases/${id}`)) return response(detail(id));
    },false);
    await tick(); await app.click(open("one"));
    const saving = app.submit(form(manual ? "manual-case" : "case-form",candidate("one"),{id:"one",version:"1"}),manual ? "" : "review-next"); await tick();
    await app.click(open("two"));
    app.input(form(manual ? "manual-case" : "case-form",{prevention:"Keep second draft"},{id:"two",version:"1"}));
    finish(response(manual ? {inserted:true} : candidate("one",{version:2}))); await saving;
    assert.equal(app.nodes.get("#" + dialog).open,true);
    assert.equal(app.cancel(dialog),true);
    assert.match(app.nodes.get(manual ? "#article-body" : "#editor-body").innerHTML,/data-id="two"/);
    assert.equal(app.requests.some(r => r.url.startsWith("/api/cases?")),false);
  });
}

test("save and next cannot resume an old queue after another detail opens during refresh", async () => {
  let finishRefresh, delayRefresh = false;
  const app = start((url,options) => {
    if (url.startsWith("/api/dashboard") && delayRefresh) return new Promise(resolve => { finishRefresh = resolve; });
    if (url === "/api/cases/one" && options.method === "PUT") { delayRefresh = true; return response(candidate("one",{version:2})); }
    if (url.startsWith("/api/cases/")) return response({case:candidate(url.split("/").at(-1)),history:[]});
    if (url.startsWith("/api/cases?")) return response(page([candidate("one")]));
  });
  await tick(); await app.click({case:"one"});
  const saving = app.submit(form("case-form",candidate("one"),{id:"one",version:"1"}),"review-next"); await tick();
  await app.click({case:"two"});
  app.input(form("case-form",{prevention:"Keep second draft"},{id:"two",version:"1"}));
  finishRefresh(response(dashboard)); await saving;
  assert.equal(app.nodes.get("#editor").open,true);
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="two"/);
  assert.equal(app.requests.some(r => r.url.startsWith("/api/cases?")),false);
});

test("a slow article open can replace the source after the new draft is explicitly discarded", async () => {
  let finish;
  const article = id => ({id,text:"Body " + id,status:"lead",url:"https://example.test/" + id});
  const app = start(url => url === "/api/articles/one" ? response(article("one")) : url === "/api/articles/two" ? new Promise(resolve => { finish = resolve; }) : undefined);
  await tick(); await app.click({article:"one"});
  const opening = app.click({article:"two"}); await tick();
  app.input(form("manual-case",{source_text:"discarded"},{id:"one"}));
  finish(response(article("two"))); await opening;
  assert.match(app.nodes.get("#article-body").innerHTML,/data-id="two"/);
  assert.equal(app.nodes.get("#article-dialog").open,true);
});

test("source lookup uses the current edited quotation without saving the review", async () => {
  const c = candidate("one");
  const app = start(url => url === "/api/cases/one" ? response({case:c,history:[]}) : url === "/api/articles/article" ? response({id:"article",text:"<tag>\n  edited quote",status:"lead",url:"https://example.test/article"}) : undefined);
  await tick(); await app.click({case:"one"});
  app.nodes.set("#case-form",form("case-form",{...c,evidence_quote:"<tag> edited quote"}));
  await app.click({article:"article",caseEvidence:"true"});
  assert.match(app.nodes.get("#source-document").innerHTML,/<mark id="source-match-1">&lt;tag&gt;/);
  assert.match(app.nodes.get("#source-search-result").textContent,/找到 1 处匹配/);
  assert.equal(app.requests.some(r => r.options.method === "PUT"),false);
});

test("incomplete verification explains missing fields without advancing the queue", async () => {
  const c = candidate("one",{reviewer:""});
  const app = start(url => url === "/api/cases/one" ? response({case:c,history:[]}) : undefined);
  await tick(); await app.click({case:"one"});
  const draft = form("case-form",{...c,status:"verified"},{id:"one",version:"1"});
  await app.submit(draft,"review-next");
  assert.match(draft.errors[0].textContent,/确认案例前请补齐：复核人/);
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(app.requests.some(r => r.options.method === "PUT"),false);
});

test("rejection needs a note but a pending draft may retain missing review fields", async () => {
  const c = candidate("one",{reviewer:"",error_analysis:"",prevention:""});
  const app = start((url,options) => url === "/api/cases/one" ? response(options.method === "PUT" ? c : {case:c,history:[]}) : undefined);
  await tick(); await app.click({case:"one"});
  const rejected = form("case-form",{...c,status:"rejected"},{id:"one",version:"1"});
  await app.submit(rejected);
  assert.match(rejected.errors[0].textContent,/否决案例请填写/);
  assert.equal(app.requests.some(r => r.options.method === "PUT"),false);
  await app.submit(form("case-form",c,{id:"one",version:"1"}));
  assert.equal(app.requests.filter(r => r.options.method === "PUT").length,1);
});

test("overview review entry starts the whole pending queue without hidden old filters", async () => {
  const app = start(url => url.startsWith("/api/cases?") ? response(page([])) : undefined);
  await tick(); await app.click({view:"cases"});
  await app.submit(form("case-filters",{plan_id:"old-plan",q:"hidden-query"}));
  await app.click({view:"overview"});
  await app.click({action:"start-review"});
  const query = new URL(app.requests.at(-1).url,"http://localhost").searchParams;
  assert.equal(query.get("status"),"pending");
  assert.equal(query.has("q"),false);
  assert.equal(query.has("plan_id"),false);
});

test("an already saved verified case is ready without requesting another review", async () => {
  const c = candidate("one",{status:"verified"});
  const app = start(url => url === "/api/cases/one" ? response({case:c,history:[]}) : undefined);
  await tick(); await app.click({case:"one"});
  const html = app.nodes.get("#editor-body").innerHTML;
  assert.match(html,/已满足训练数据导出条件/);
  assert.doesNotMatch(html,/本次确认保存前还需/);
});

function knowledgeResponse(url) {
  if (url === knowledgeDashboard) return response({counts:{total:8287,rules:2273},taxonomy:[],coverage:[],settings:{}});
  if (url === knowledgeRules) return response({items:Array.from({length:60},(_,i) => ({id:`r${i}`,status:"draft",label:"误译",scope:{pair:"en>zh",domain:"通用"}}))});
  if (url.startsWith("/api/knowledge/items?")) return response({items:[],total:0,page_size:30});
}

test("the integrated knowledge workbench reuses rules until explicit refresh or re-entry",async () => {
  const app = start(url => knowledgeResponse(url),true,true);
  await tick(); await app.click({view:"knowledge"});
  await app.click({knowledgeTab:"rules"});
  await app.click({knowledgeRulePage:"1"});
  await app.submit(form("knowledge-rule-filters",{q:"误译"}));
  assert.equal(app.requests.filter(r => r.url === knowledgeRules).length,1);
  assert.equal(app.requests.filter(r => r.url === knowledgeDashboard).length,1);
  await app.click({},"refresh");
  assert.equal(app.requests.filter(r => r.url === knowledgeRules).length,2);
  assert.equal(app.requests.filter(r => r.url === knowledgeDashboard).length,2);
  await app.click({view:"plans"}); await app.click({view:"knowledge"});
  assert.equal(app.requests.filter(r => r.url === knowledgeRules).length,3);
  assert.equal(app.requests.filter(r => r.url === knowledgeDashboard).length,3);
});

test("closing or navigating away cancels knowledge details before they can open",async () => {
  for (const action of ["close","navigate","escape"]) {
    let finish;
    const app = start(url => url === "/api/knowledge/items/late" ? new Promise(resolve => { finish = resolve; }) : knowledgeResponse(url),true,true);
    await tick(); await app.click({view:"knowledge"});
    const pending = app.click({knowledgeItem:"late"});
    const request = app.requests.find(r => r.url === "/api/knowledge/items/late");
    if (action === "close") await app.click({close:"editor"});
    else if (action === "navigate") await app.click({view:"plans"});
    else app.cancel("editor");
    assert.equal(request.options.signal.aborted,true,action);
    finish(response({id:"late",version:1,status:"pending",entry_type:"pattern",source_title:"OLD_DETAIL"}));
    await pending;
    assert.notEqual(app.nodes.get("#editor")?.open,true,action);
    assert.doesNotMatch(app.nodes.get("#editor-body")?.innerHTML || "",/OLD_DETAIL/,action);
  }
});

test("knowledge snapshot refresh does not bypass protection for an edited review",async () => {
  const app = start(url => url.startsWith("/api/knowledge/items/") ? response({id:url.endsWith("/A") ? "A" : "B",version:1,status:"pending",entry_type:"pattern",source_title:url.endsWith("/A") ? "KEEP_A" : "NEW_B"}) : knowledgeResponse(url),false,true);
  await tick(); await app.click({view:"knowledge"}); await app.click({knowledgeItem:"A"});
  const original = app.nodes.get("#editor-body").innerHTML;
  app.input(form("knowledge-review"));
  await app.click({knowledgeItem:"B"});
  assert.equal(app.nodes.get("#editor-body").innerHTML,original);
  assert.match(original,/KEEP_A/);
  assert.equal(app.cancel("editor"),true);
});

test("reviewing a projected original case refreshes knowledge statistics and rules",async () => {
  const c = candidate("original");
  let updated = false;
  const app = start((url,options) => {
    if (url === knowledgeDashboard) return response({counts:{total:8287,reviewed:updated ? 1 : 0,rules:1},taxonomy:[],coverage:[],settings:{}});
    if (url === knowledgeRules) return response({items:[{id:"rule",status:"draft",label:updated ? "AFTER_CASE_REVIEW" : "BEFORE_CASE_REVIEW",scope:{pair:"en>zh"}}]});
    if (url === "/api/knowledge/items/projected") return response({id:"projected",version:1,status:"pending",entry_type:"reported",source_case_id:c.id});
    if (url === "/api/cases/original") {
      if (options.method === "PUT") { updated = true; return response({...c,status:"verified"}); }
      return response({case:c,history:[]});
    }
    return knowledgeResponse(url);
  },true,true);
  await tick(); await app.click({view:"knowledge"}); await app.click({knowledgeTab:"rules"});
  await app.click({knowledgeItem:"projected"}); await app.click({case:c.id});
  await app.submit(form("case-form",{...c,status:"verified"},{id:c.id,version:"1"}));
  assert.equal(app.requests.filter(r => r.url === knowledgeDashboard).length,2);
  assert.equal(app.requests.filter(r => r.url === knowledgeRules).length,2);
  assert.match(app.nodes.get("#content").innerHTML,/<span>已复核<\/span><strong>1<\/strong>/);
  assert.match(app.nodes.get("#content").innerHTML,/AFTER_CASE_REVIEW/);
});

test("manual entry from a knowledge body note refreshes statistics and rules",async () => {
  let inserted = false;
  const article = {id:"article",title:"Cached evidence",url:"https://example.com/source",text:"source original wrong original evidence original",status:"lead",note:"cached",collected_at:"2026-10-12T00:00:00+00:00"};
  const app = start((url,options) => {
    if (url === knowledgeDashboard) return response({counts:{total:inserted ? 8288 : 8287,rules:1},taxonomy:[],coverage:[],settings:{}});
    if (url === knowledgeRules) return response({items:[{id:"rule",status:"draft",label:inserted ? "AFTER_MANUAL_ENTRY" : "BEFORE_MANUAL_ENTRY",scope:{pair:"en>zh"}}]});
    if (url === "/api/knowledge/items/note") return response({id:"note",version:1,status:"pending",entry_type:"source_note",source_article_id:article.id,source_title:article.title});
    if (url === "/api/articles/article") return response(article);
    if (url === "/api/articles/article/cases" && options.method === "POST") { inserted = true; return response({inserted:true,case:candidate("manual")}); }
    return knowledgeResponse(url);
  },true,true);
  await tick(); await app.click({view:"knowledge"}); await app.click({knowledgeTab:"rules"});
  await app.click({knowledgeItem:"note"}); await app.click({article:article.id});
  await app.submit(form("manual-case",candidate("manual"),{id:article.id}));
  assert.equal(app.requests.filter(r => r.url === knowledgeDashboard).length,2);
  assert.equal(app.requests.filter(r => r.url === knowledgeRules).length,2);
  assert.match(app.nodes.get("#content").innerHTML,/<strong>8288<\/strong>/);
  assert.match(app.nodes.get("#content").innerHTML,/AFTER_MANUAL_ENTRY/);
  assert.equal(app.nodes.get("#article-dialog").open,false);
});

test("failed original-case reviews and manual entries retain knowledge snapshots and drafts",async () => {
  for (const manual of [false,true]) {
    const c = candidate("original"), article = {id:"article",title:"Cached evidence",url:"https://example.com/source",text:"cached body",status:"lead",note:"cached"};
    const app = start((url,options) => {
      if (url === "/api/cases/original") return options.method === "PUT" ? Promise.reject(new Error("save failed")) : response({case:c,history:[]});
      if (url === "/api/articles/article") return response(article);
      if (url === "/api/articles/article/cases") return Promise.reject(new Error("save failed"));
      return knowledgeResponse(url);
    },false,true);
    await tick(); await app.click({view:"knowledge"}); await app.click({knowledgeTab:"rules"});
    await app.click(manual ? {article:article.id} : {case:c.id});
    const draft = form(manual ? "manual-case" : "case-form",c,{id:manual ? article.id : c.id,version:"1"});
    app.input(draft); await app.submit(draft);
    assert.match(draft.errors[0].textContent,/save failed/);
    assert.equal(app.nodes.get(manual ? "#article-dialog" : "#editor").open,true);
    assert.equal(app.cancel(manual ? "article-dialog" : "editor"),true);
    await app.click({knowledgeTab:"rules"});
    assert.equal(app.requests.filter(r => r.url === knowledgeDashboard).length,1);
    assert.equal(app.requests.filter(r => r.url === knowledgeRules).length,1);
  }
});

test("a slow case response cannot replace a newer article view", async () => {
  let releaseCase;
  const article = {id:"a1", url:"https://example.test/a", title:"Newer article", text:"", status:"lead", note:"", collected_at:"", published_date:""};
  const caseDetail = {id:"c1", status:"pending", version:1, source_text:"STALE-CASE-MARKER", translated_text:"", evidence:[], warnings:[], extraction_method:"llm", analysis_basis:"suggestion", extractor_model:"", holdout:false, reviewer:"", review_note:"", source_lang:"en", target_lang:"zh", content_type:"other", translation_origin:"unknown", error_type:"other"};
  const app = start(url => {
    if (url === "/api/cases/c1") return new Promise(resolve => { releaseCase = () => resolve(response({case:caseDetail, history:[]})); });
    if (url === "/api/articles/a1") return response(article);
  });
  await tick();
  const slowCase = app.click({case:"c1"});
  await app.click({article:"a1"});
  releaseCase();
  await slowCase;
  await tick();
  // A node that was never created means the stale case rendered nothing into it.
  assert.equal(app.nodes.get("#editor-body")?.innerHTML ?? "", "");
  assert.match(app.nodes.get("#article-body").innerHTML, /Newer article/);
});

test("an active run shows live progress and links its cases and articles", async () => {
  const plan = {...structuredClone(boot.default_plan), id:"plan"};
  const run = {id:"r1",plan_id:"plan",plan_name:"test",status:"running",automatic:false,created:"",
    counts:{discovered:4,fetched:2,new_cases:1,duplicates:0,leads:1,skipped:0,errors:1,llm_calls:0},
    events:[],plan_snapshot:{use_llm:false},errors:[{message:"来源返回 HTTP 500。",url:"https://example.com/x"}]};
  const app = start(url => {
    if (url.startsWith("/api/dashboard")) return response({...dashboard,plans:[plan],runs:[run]});
    if (url.startsWith("/api/cases")) return response({items:[],total:0,page:1,page_size:40});
    if (url.startsWith("/api/articles")) return response({items:[],total:0,page:1,page_size:30});
  });
  await tick();
  await app.click({view:"runs"});
  const html = app.nodes.get("#content").innerHTML;
  assert.match(html,/进行中（任务 #r1）：发现 4 · 读取 2 · 新案例 1 · 线索 1 · 失败 1/);
  assert.match(html,/任务错误详情（1）/);
  assert.match(html,/来源返回 HTTP 500/);
  await app.click({view:"plans"});
  assert.match(app.nodes.get("#content").innerHTML,/采集中…/);
  assert.match(app.nodes.get("#content").innerHTML,/取消任务/);
  await app.click({runCases:"r1"});
  assert.ok(app.requests.some(r => r.url.startsWith("/api/cases?") && decodeURIComponent(r.url).includes("run_id=r1")));
  await app.click({runArticles:"r1"});
  assert.ok(app.requests.some(r => r.url.startsWith("/api/articles?") && decodeURIComponent(r.url).includes("run_id=r1")));
});

test("batch selection exports only the checked case ids", async () => {
  const item = overrides => ({id:"x",status:"pending",source_lang:"en",target_lang:"zh",region:"unknown",
    content_type:"unknown",translation_origin:"unknown",tool_name:"",model_name:"",source_text:"s",
    translated_text:"t",corrected_text:"",error_type:"other",published_date:"",evidence:[],
    analysis_basis:"manual",extraction_method:"structured",...overrides});
  const items = [item({id:"a1"}), item({id:"b2"})];
  const app = start(url => url.startsWith("/api/cases") ? response({items,total:2,page:1,page_size:40}) : undefined);
  await tick();
  await app.click({view:"cases"});
  await app.click({action:"select-page"});
  assert.match(app.nodes.get("#selection-count").textContent,/已选 2 条/);
  await app.click({export:"csv",scope:"selected"});
  const exported = app.requests.find(r => r.url.startsWith("/api/export/csv?"));
  assert.ok(exported);
  const params = new URLSearchParams(exported.url.split("?")[1]);
  assert.equal(params.get("case_ids"),"a1,b2");
});

test("a watched run announces its summary once when it finishes", async () => {
  const base = {id:"r9",plan_id:"plan",plan_name:"测试计划",status:"running",automatic:false,created:"",
    counts:{discovered:3,fetched:2,new_cases:2,duplicates:0,leads:1,skipped:0,errors:0,llm_calls:0},
    events:[],plan_snapshot:{use_llm:false}};
  let phase = 0;
  const app = start(url => {
    if (url.startsWith("/api/dashboard")) {
      phase += 1;
      return response({...dashboard,runs:[phase === 1 ? base : {...base,status:"completed"}]});
    }
  });
  await tick();
  assert.equal(app.nodes.get("#notice").textContent, "");
  app.intervals[0]();
  await tick();
  assert.match(app.nodes.get("#notice").textContent,/采集任务「测试计划」已完成：新案例 2 · 线索 1 · 失败 0/);
  // The summary is announced once per run: a later refresh of the same finished run stays quiet.
  app.nodes.get("#notice").textContent = "";
  await app.click({}, "refresh");
  assert.equal(app.nodes.get("#notice").textContent, "");
  assert.equal(app.requests.filter(r => r.url.startsWith("/api/dashboard")).length, 3);
});

function selectionControls(app, items) {
  const selected = {disabled:true,matches:selector => selector === '[data-action="clear-selection"], [data-scope="selected"]'};
  const all = {disabled:false,matches:selector => selector === '[data-export]:not([data-scope="selected"])'};
  const boxes = items.map(c => ({dataset:{selectCase:c.id},checked:false,closest:() => null,matches:selector => selector === '[data-select-case]'}));
  app.nodes.set("selection-export",selected); app.nodes.set("all-export",all);
  boxes.forEach((box,i) => app.nodes.set(`checkbox-${i}`,box));
  return {selected,all,boxes};
}

test("single selection enables export immediately and clear selection preserves filter drafts", async () => {
  const items = [candidate("one"),candidate("two")];
  const app = start(url => url.startsWith("/api/cases?") ? response(page(items)) : undefined);
  await tick(); await app.click({view:"cases"});
  const controls = selectionControls(app,items);
  const before = app.requests.length;
  app.input(form("case-filters",{q:"unsaved search"}));
  controls.boxes[0].checked = true; app.change(controls.boxes[0]);
  assert.equal(controls.selected.disabled,false);
  assert.match(app.nodes.get("#selection-count").textContent,/已选 1 条 · 本页 1 条/);
  await app.click({action:"select-page"});
  assert.equal(controls.boxes[1].checked,true);
  await app.click({action:"clear-selection"});
  assert.equal(controls.selected.disabled,true);
  assert.equal(controls.boxes[0].checked,false);
  assert.equal(app.requests.length,before);
  assert.equal(app.nodes.get("#filter-draft-note").hidden,false);
  await app.click({export:"csv"});
  assert.equal(app.requests.length,before);
  assert.match(app.nodes.get("#notice").textContent,/尚未应用/);
});

test("selection remains bounded and reports selected cases outside the current page", async () => {
  const app = start(url => {
    if (url.startsWith("/api/cases?")) {
      const p = Number(new URL(url,"http://localhost").searchParams.get("page"));
      return response(page(Array.from({length:40},(_,i) => candidate(String((p-1)*40+i))),p,40,240));
    }
  });
  await tick(); await app.click({view:"cases"});
  for (let i=0; i<5; i++) { await app.click({action:"select-page"}); await app.click({page:"cases",step:"1"}); }
  assert.match(app.nodes.get("#selection-count").textContent,/已选 200 条 · 本页 0 条 · 其他页或筛选范围 200 条/);
  const box = {dataset:{selectCase:"201"},checked:true}; app.change(box);
  assert.equal(box.checked,false);
  assert.match(app.nodes.get("#notice").textContent,/最多勾选 200 条/);
  await app.click({export:"jsonl",scope:"selected"});
  const request = app.requests.find(r => r.url.startsWith("/api/export/jsonl?"));
  assert.equal(new URL(request.url,"http://localhost").searchParams.get("case_ids").split(",").length,200);
});

test("sorting keeps an unapplied filter draft and clean sorting sends only one read", async () => {
  const app = start(url => url.startsWith("/api/cases?") ? response(page([])) : undefined);
  await tick(); await app.click({view:"cases"});
  const draft = form("case-filters",{q:"keep this",sort:"collected"}); app.input(draft);
  draft.fields.sort = "published_asc";
  const target = {name:"sort",value:"published_asc",closest:() => draft};
  const before = app.requests.length;
  app.change(target);
  assert.equal(app.requests.length,before);
  assert.equal(app.nodes.get("#filter-draft-note").hidden,false);
  await app.submit(draft);
  assert.match(app.requests.at(-1).url,/q=keep\+this/);
  assert.match(app.requests.at(-1).url,/sort=published_asc/);
  draft.fields.sort = target.value = "published_desc";
  app.change(target); app.change(target); await tick();
  assert.equal(app.requests.filter(r => r.url.startsWith("/api/cases?") && r.url.includes("sort=published_desc")).length,1);
});

test("detail paging is read only and refuses to discard an unsaved review", async () => {
  const items = [candidate("one"),candidate("two")];
  const app = start(url => url.startsWith("/api/cases?") ? response(page(items)) : url.startsWith("/api/cases/") ? response({case:items.find(c => url.endsWith(c.id)),history:[]}) : undefined,false);
  await tick(); await app.click({view:"cases"}); await app.click({case:"one"});
  assert.match(app.nodes.get("#editor-body").innerHTML,/本页第 1 \/ 2 条/);
  await app.click({caseStep:"1"});
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="two"/);
  app.input(form("case-form",{...items[1],prevention:"unsaved"}));
  const before = app.requests.length;
  await app.click({caseStep:"-1"});
  assert.equal(app.requests.length,before);
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="two"/);
  assert.equal(app.requests.some(r => r.options?.method === "PUT"),false);
});

test("a list refresh updates open detail navigation without replacing its form", async () => {
  let resolve, reads = 0;
  const items = [candidate("one"),candidate("two")];
  const app = start(url => url.startsWith("/api/cases?") ? ++reads === 1 ? response(page([items[0]])) : new Promise(done => { resolve = done; }) : url === "/api/cases/one" ? response({case:items[0],history:[]}) : undefined);
  await tick(); await app.click({view:"cases"});
  const refreshing = app.click({},"refresh"); await tick();
  await app.click({case:"one"}); app.input(form("case-form",{prevention:"keep draft"}));
  const html = app.nodes.get("#editor-body").innerHTML;
  resolve(response(page(items))); await refreshing;
  assert.equal(app.nodes.get("#editor-body").innerHTML,html);
  assert.match(app.nodes.get("#case-navigation").innerHTML,/本页第 1 \/ 2 条/);
});

test("workbench dialogs use their visible heading as the accessible name", () => {
  const html = fs.readFileSync(path.join(__dirname,"../web/index.html"),"utf8");
  for (const id of ["editor","article-dialog","quick-jump"]) {
    const dialog = html.match(new RegExp(`<dialog id="${id}"[^>]*>[\\s\\S]*?</dialog>`))[0];
    const title = dialog.match(/aria-labelledby="([^"]+)"/)?.[1];
    assert.ok(title && dialog.includes(`<h2 id="${title}">`),id);
  }
});

test("continuous review reanchors keyboard focus to the rendered queue button", async () => {
  const items = [candidate("one"),candidate("two")];
  const app = start(url => url.startsWith("/api/cases?") ? response(page(items)) : url.startsWith("/api/cases/") ? response({case:items.find(c => url.endsWith(c.id)),history:[]}) : undefined);
  await tick();
  let focused = false;
  app.nodes.set('[data-action="start-review"]',{focus() { focused = true; }});
  await app.click({action:"start-review"});
  assert.equal(focused,true);
  focused = false;
  await app.click({action:"skip-review"});
  assert.equal(focused,true);
});

test("skipping a review advances within its scope without writing or changing case status", async () => {
  const items = [candidate("one"),candidate("two")];
  const app = start(url => url.startsWith("/api/cases?") ? response(page(items)) : url.startsWith("/api/cases/") ? response({case:items.find(c => url.endsWith(c.id)),history:[]}) : undefined);
  await tick(); await app.click({action:"start-review"});
  await app.click({action:"skip-review"});
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-id="two"/);
  assert.match(app.nodes.get("#editor-body").innerHTML,/已处理 \/ 暂跳过 1 条/);
  await app.click({action:"skip-review"});
  assert.equal(app.nodes.get("#editor").open,false);
  assert.match(app.nodes.get("#notice").textContent,/队列已浏览完毕/);
  assert.equal(app.requests.some(r => r.options?.method === "PUT"),false);
  assert.deepEqual(items.map(c => c.status),["pending","pending"]);
});

test("leaving the case view cancels a slow continuous-review lookup", async () => {
  let resolve;
  const app = start(url => url.startsWith("/api/cases?") ? url.includes("page_size=100") ? new Promise(done => { resolve = done; }) : response(page([candidate("one")])) : undefined);
  await tick(); const review = app.click({action:"start-review"}); await tick();
  await app.click({view:"overview"});
  resolve(response(page([candidate("one")]))); await review;
  assert.equal(app.requests.some(r => r.url === "/api/cases/one"),false);
  assert.notEqual(app.nodes.get("#editor")?.open,true);
});

test("closing a case before another detail arrives does not reopen the editor", async () => {
  let resolve;
  const items = [candidate("one"),candidate("two")];
  const app = start(url => url === "/api/cases/one" ? response({case:items[0],history:[]}) : url === "/api/cases/two" ? new Promise(done => { resolve = done; }) : undefined);
  await tick(); await app.click({case:"one"});
  const pending = app.click({case:"two"}); await tick(); await app.click({close:"editor"});
  resolve(response({case:items[1],history:[]})); await pending;
  assert.equal(app.nodes.get("#editor").open,false);
});

test("failed exports show readable errors and restore the export controls", async () => {
  const items = [candidate("one")];
  const app = start(url => url.startsWith("/api/cases?") ? response(page(items)) : url.startsWith("/api/export/") ? {ok:false,json:async () => {throw new Error("html");}} : undefined);
  await tick(); await app.click({view:"cases"});
  const controls = selectionControls(app,items);
  await app.click({action:"select-page"}); await app.click({export:"csv",scope:"selected"});
  assert.match(app.nodes.get("#notice").textContent,/导出失败，请稍后重试/);
  assert.equal(controls.selected.disabled,false); assert.equal(controls.all.disabled,false);
});

test("resetting article filters also clears a linked run", async () => {
  const app = start(url => url.startsWith("/api/articles?") ? response(page([])) : undefined);
  await tick(); await app.click({runArticles:"linked-run"}); await app.click({action:"reset-articles"});
  const params = new URL(app.requests.at(-1).url,"http://localhost").searchParams;
  assert.equal(params.get("run_id"),"");
});

test("ctrl arrow moves between cases on the current page and ignores text fields", async () => {
  const cases = [candidate("one"), candidate("two")];
  const app = start(url => {
    if (url.startsWith("/api/cases/")) return response({case:cases.find(item => url.endsWith("/" + item.id)), history:[]});
    if (url.startsWith("/api/cases?")) return response(page(cases));
  });
  await tick();
  await app.click({view:"cases"});
  await app.click({case:"one"});
  const before = app.requests.length;
  await app.keydown({key:"ArrowRight", ctrlKey:true, target:{tagName:"TEXTAREA"}, preventDefault() {}});
  assert.equal(app.requests.length, before);
  let prevented = false;
  await app.keydown({key:"ArrowRight", ctrlKey:true, target:{tagName:"BUTTON"}, preventDefault() { prevented = true; }});
  await tick();
  assert.equal(prevented, true);
  assert.ok(app.requests.some(request => request.url === "/api/cases/two"));
  assert.match(app.nodes.get("#editor-body").innerHTML, /本页第 2 \/ 2 条/);
});

function startIntegrated(fetchOverride, confirmResult=true) {
  const nodes = new Map(), handlers = {}, downloads = [], requests = [];
  const document = {
    hidden:false,
    body:{append(el) { downloads.push(el); }},
    querySelector(selector) {
      if (selector === "dialog[open]" || selector === "details[open]") return null;
      if (!nodes.has(selector)) nodes.set(selector, {innerHTML:"", textContent:"", value:"", hidden:false, attrs:{}, classList:{contains(name) { return Boolean(this._classes?.[name]); }, toggle(name, force) { this._classes ||= {}; this._classes[name] = Boolean(force); }},
        setAttribute(k,v) { this.attrs[k] = v; }, insertAdjacentHTML(_where, html) { this.innerHTML = html + this.innerHTML; }, scrollIntoView() {}, focus() {}, showModal() { this.open = true; }, close() { this.open = false; }});
      return nodes.get(selector);
    },
    querySelectorAll:selector => [...nodes.values()].filter(node => node.matches?.(selector)),
    createElement:() => ({href:"", download:"", click() { this.clicked = true; }, remove() {}, setAttribute() {}, scrollIntoView() {}}),
    addEventListener:(type, handler) => { handlers[type] = handler; },
  };
  const URLWithBlob = Object.assign(function(...args) { return new URL(...args); }, {
    createObjectURL: () => "blob:local-export",
    revokeObjectURL: () => {},
  });
  const storage = new Map();
  const sessionStorage = {getItem:k => storage.get(k) ?? null, setItem:(k,v) => storage.set(k, String(v))};
  const windowObj = {addEventListener() {}, getSelection: () => windowObj._selection || ""};
  const fetch = async (url, options) => {
    requests.push({url, options});
    const custom = fetchOverride?.(url, options, requests);
    if (custom !== undefined) return custom;
    const payload = url === "/api/bootstrap" ? structuredClone(boot) : url.startsWith("/api/dashboard") ? structuredClone(dashboard) : {};
    return {ok:true, json:async () => payload, blob:async () => "blob-bytes"};
  };
  const context = vm.createContext({window:windowObj, sessionStorage, document, fetch, FormData:FormDataStub, confirm:() => confirmResult, AbortController, URL:URLWithBlob, URLSearchParams, setTimeout, setInterval:() => {}});
  vm.runInContext(commonSource, context);
  vm.runInContext(knowledgeSource, context);
  vm.runInContext(source, context);
  windowObj.TEKnowledge = context.TEKnowledge;
  return {
    nodes, requests, downloads, windowObj, sessionStorage,
    el:selector => document.querySelector(selector),
    click:async (dataset={}, id="") => handlers.click({target:{closest:() => ({dataset, id, disabled:false})}}),
    submit:async (formNode, name="") => handlers.submit({target:formNode, submitter:{name}, preventDefault() {}}),
    input:targetOrForm => handlers.input({target:targetOrForm.fields ? {closest:() => targetOrForm} : targetOrForm}),
    keydown:event => handlers.keydown(event),
  };
}

test("integrated knowledge export downloads CSV and checklist through knowledgeContext without TypeError", async () => {
  const kDash = {counts:{total:1,pending:1,reviewed:0,rules:1,active_rules:0},entry_types:{reported:1},entry_type_labels:{reported:"来源报告的实例"},coverage:[],settings:{enabled:false,interval_minutes:60,pair_target:100},taxonomy:[],cycles:[],imports:[],source_health:[]};
  const kItems = {items:[{id:"k1",entry_type:"reported",status:"pending",pair:"en>zh",source_text:"Keep dry",translated_text:"保持湿润"}],total:1,page:1,page_size:30};
  const kRules = {items:[{id:"r1",status:"draft",label:"误译",taxonomy_code:"accuracy.mistranslation",scope:{pair:"en>zh",domain:"通用"},check:"核对反义",limitations:"需语境",support_total:1,support_reviewed:0}]};
  const app = startIntegrated(url => {
    if (url === knowledgeDashboard) return {ok:true, json:async () => kDash, blob:async () => ""};
    if (url.startsWith("/api/knowledge/items")) return {ok:true, json:async () => kItems, blob:async () => ""};
    if (url === knowledgeRules) return {ok:true, json:async () => kRules, blob:async () => ""};
    if (url.startsWith("/api/knowledge/export.csv") || url.startsWith("/api/knowledge/rules/export.checklist")) {
      return {ok:true, json:async () => ({}), blob:async () => "exported-data"};
    }
  });
  await tick();
  await app.click({view:"knowledge"});
  await app.click({knowledgeExport:"csv"});
  assert.equal(app.downloads.length, 1);
  assert.equal(app.downloads[0].download, "translation-knowledge.csv");
  assert.equal(app.el("#notice").classList.contains("error"), false);

  await app.click({knowledgeTab:"rules"});
  await app.click({knowledgeRuleExport:"checklist"});
  assert.equal(app.downloads.length, 2);
  assert.equal(app.downloads[1].download, "translation-knowledge-checklist.json");

  // Unapplied knowledge filter draft prompts before navigating away when confirm() is false.
  const locked = startIntegrated(url => {
    if (url === knowledgeDashboard) return {ok:true, json:async () => kDash, blob:async () => ""};
    if (url.startsWith("/api/knowledge/items")) return {ok:true, json:async () => kItems, blob:async () => ""};
  }, false);
  await tick();
  await locked.click({view:"knowledge"});
  locked.input(form("knowledge-filters",{q:"dirty draft"}));
  assert.equal(locked.el("#knowledge-filter-draft").hidden, false);
  await locked.click({view:"overview"});
  assert.equal(locked.el("#page-title").textContent, "知识整理");
});

test("production preview invalidates on edit and supports pair tagging, review and approved checklist export", async () => {
  const prodItem = {id:"p1",version:1,approval:"pending",status:"待复核",language_pair:"en>zh",text:"客户 [客户名] 剂量误译",reviewer:"",review_note:""};
  const app = startIntegrated(url => {
    if (url === "/api/production/preview") return {ok:true, json:async () => ({text:"客户 [客户名] 剂量误译",redactions:[{kind:"客户名",value:"Acme"}],committed:false}), blob:async () => ""};
    if (url === "/api/production/commit") return {ok:true, json:async () => prodItem, blob:async () => ""};
    if (url.startsWith("/api/production/checklist")) return {ok:true, json:async () => ({}), blob:async () => "{}"};
    if (url.startsWith("/api/production")) return {ok:true, json:async () => ({items:[prodItem],counts:{total:1,pending:1,approved:0,archived:0}}), blob:async () => ""};
  });
  await tick();
  app.el("#production-text").value = "客户 Acme 剂量误译";
  app.el("#production-names").value = "Acme";
  app.el("#production-pair").value = "en>zh";
  await app.click({action:"production-preview"});
  assert.match(app.el("#production-preview").textContent, /客户名 ×1/);

  // Editing text after preview must invalidate the stale preview and refuse commit until re-previewed.
  app.input({id:"production-text", value:"修改后含新邮箱 a@b.co"});
  await app.click({action:"production-commit"});
  assert.equal(app.requests.some(r => r.url === "/api/production/commit"), false);
  assert.match(app.el("#notice").textContent, /重新预览/);

  // Re-preview and commit with language pair.
  await app.click({action:"production-preview"});
  await app.click({action:"production-commit"});
  const commitReq = app.requests.find(r => r.url === "/api/production/commit");
  assert.equal(JSON.parse(commitReq.options.body).languagePair, "en>zh");

  // Load production list, open review dialog, submit approval, and export approved-only checklist.
  await app.click({action:"production-list"});
  await app.click({productionReview:"p1"});
  assert.equal(app.el("#editor").open, true);
  await app.submit(form("production-review-form",{approval:"approved",language_pair:"en>zh",reviewer:"Harold",review_note:"已核实"},{id:"p1",version:"1"}));
  assert.equal(app.sessionStorage.getItem("te_last_reviewer"), "Harold");
  await app.click({action:"production-checklist-approved"});
  assert.ok(app.requests.some(r => r.url === "/api/production/checklist?only_approved=true&language_pair=en%3Ezh"));
});

test("production review preserves later edits, advances the version and ignores stale lists",async () => {
  let save, list, reads = 0;
  const original = {id:"p",version:1,approval:"pending",text:"脱敏正文"};
  const app = startIntegrated((url,options) => {
    if (url === "/api/production/p" && options.method === "PUT") return new Promise(resolve => { save = resolve; });
    if (url === "/api/production") {
      if (++reads === 2) return new Promise(resolve => { list = resolve; });
      return response({items:[reads === 1 ? original : {...original,version:2,approval:"approved"}]});
    }
  },false);
  await tick(); await app.click({action:"production-list"});
  const old = app.click({action:"production-list"}); await tick();
  await app.click({productionReview:"p"});
  const draft = form("production-review-form",{approval:"approved",reviewer:"甲"},{id:"p",version:"1"});
  app.input(draft);
  const saving = app.submit(draft); await tick();
  draft.fields.review_note = "新说明"; app.input(draft);
  save(response({...original,version:2,approval:"approved"})); await saving;
  list(response({items:[original]})); await old;
  assert.match(app.el("#production-list-box").innerHTML,/已核对/);
  assert.match(app.el("#production-review-summary").innerHTML,/已核对.*版本 2/);
  assert.equal(draft.dataset.version,"2");
  assert.equal(app.el("#editor").open,true);
  assert.match(app.el("#notice").textContent,/新修改已保留/);
  const retry = app.submit(draft); await tick();
  const body = JSON.parse(app.requests.at(-1).options.body);
  assert.equal(body.version,2); assert.equal(body.review_note,"新说明");
  save(response({...original,version:3,approval:"approved"})); await retry;
  assert.equal(app.el("#editor").open,false);
});

test("quick jump, plan clone, health self-check, model probe and selection fill work end-to-end", async () => {
  const existingPlan = {...structuredClone(boot.default_plan), id:"pl-1", name:"原计划", enabled:true, keywords:["mistranslation"]};
  const article = {id:"art-1", url:"https://example.com/post", title:"Post", text:"Keep dry 保持湿润", status:"lead", note:"", collected_at:"", published_date:""};
  const app = startIntegrated(url => {
    if (url.startsWith("/api/dashboard")) return {ok:true, json:async () => ({...dashboard, plans:[existingPlan]}), blob:async () => ""};
    if (url === "/api/health/verify") return {ok:true, json:async () => ({ok:true, sqlite_integrity:"ok", counts:{case:3,article:5,knowledge_item:2,knowledge_rule:1,production_instance:1}, anomalies:[]}), blob:async () => ""};
    if (url === "/api/settings/test") return {ok:true, json:async () => ({ok:true, message:"连接与协议校验通过（42 ms）：返回 1 条候选，通过正文证据核验 1 条。"}), blob:async () => ""};
    if (url === "/api/articles/art-1") return {ok:true, json:async () => article, blob:async () => ""};
  });
  await tick();

  // Ctrl+K opens quick jump palette and verify-health runs read-only integrity check.
  let prevented = false;
  app.keydown({key:"k", ctrlKey:true, preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal(app.el("#quick-jump").open, true);
  await app.click({jumpAction:"verify-health"});
  assert.equal(app.el("#quick-jump").open, false);
  assert.match(app.el("#notice").textContent, /自检通过/);

  // Plan clone opens unsaved copy with enabled=false and "（副本）" suffix.
  await app.click({clonePlan:"pl-1"});
  assert.equal(app.el("#editor").open, true);
  assert.match(app.el("#editor-body").innerHTML, /原计划（副本）/);
  app.el("#editor").close();

  // Settings model probe sends form values to /api/settings/test without saving.
  app.nodes.set("#model-settings", form("model-settings", {base_url:"https://api.openai.com/v1", model:"gpt-4.1-mini", max_output_tokens:"1200", token_parameter:"max_completion_tokens", json_mode:"on"}));
  await app.click({action:"test-model"});
  assert.ok(app.requests.some(r => r.url === "/api/settings/test" && r.options.method === "POST"));
  assert.match(app.el("#model-test-result").textContent, /校验通过/);

  // Article selection fill populates manual case field and marks article draft dirty.
  await app.click({article:"art-1"});
  const srcField = app.el('#manual-case [name="source_text"]');
  app.windowObj._selection = "Keep dry";
  await app.click({fillManual:"source_text"});
  assert.equal(srcField.value, "Keep dry");
});

test("saving engineering specs keeps a sibling review draft and advances both form versions", async () => {
  let save;
  const app = start((url,options) => {
    if (url === "/api/knowledge/rules/r/spec") return new Promise(resolve => { save = resolve; });
    if (url === "/api/knowledge/rules/r") return response({id:"r",version:options.method === "PUT" ? 3 : 1,status:"draft",support_reviewed:1});
    return knowledgeResponse(url);
  },false,true);
  await tick();
  await app.click({view:"knowledge"});
  await app.click({knowledgeRule:"r"});
  const spec = form("knowledge-rule-spec",{reviewer:"甲",review_note:"规格"},{id:"r",version:"1"});
  const review = form("knowledge-rule-review",{reviewer:"乙",review_note:"核对",status:"active"},{id:"r",version:"1",reviewed:"1",savedStatus:"draft"});
  review.elements = {status:{value:"active"}};
  for (const f of [spec,review]) {
    f.matches = selector => selector === "#editor form[data-version]" || (selector === "#editor form[data-edit-revision]" && !!f.dataset.editRevision);
    app.nodes.set("#" + f.id,f);
  }
  app.input(spec);
  assert.equal(app.cancel("editor"),true);
  const pending = app.submit(spec);
  await tick();
  app.input(review);
  save(response({id:"r",version:2,status:"draft"}));
  await pending;
  assert.equal(app.nodes.get("#editor").open,true);
  assert.equal(spec.dataset.version,"2");
  assert.equal(review.dataset.version,"2");
  assert.equal(review.elements.status.value,"active");
  assert.match(app.nodes.get("#knowledge-review-summary").innerHTML,/规则草案.*版本 2/);
  assert.match(app.nodes.get("#notice").textContent,/其他修改已保留/);
  assert.equal(app.cancel("editor"),true);
  await app.submit(review);
  assert.equal(JSON.parse(app.requests.find(r => r.url === "/api/knowledge/rules/r" && r.options.method === "PUT").options.body).version,2);
  assert.equal(app.nodes.get("#editor").open,false);
  app.input(review); // A change/blur event may arrive as the saved dialog closes.
  await app.click({knowledgeRule:"r"});
  assert.equal(app.nodes.get("#editor").open,true);
});

test("editing only a review note cannot carry an old activation into a changed spec", async () => {
  const app = start(url => {
    if (url === "/api/knowledge/rules/r") return response({id:"r",version:3,status:"active",support_reviewed:1});
    if (url === "/api/knowledge/rules/r/spec") return response({id:"r",version:4,status:"draft"});
    return knowledgeResponse(url);
  },false,true);
  await tick(); await app.click({view:"knowledge"}); await app.click({knowledgeRule:"r"});
  assert.match(app.nodes.get("#editor-body").innerHTML,/data-saved-status="active"/);
  const review = form("knowledge-rule-review",{reviewer:"乙",review_note:"核对新规格"},{id:"r",version:"3",savedStatus:"active"});
  review.elements = {status:{value:"active"}};
  review.matches = selector => selector === "#editor form[data-version]" || selector === "#editor form[data-edit-revision]";
  app.nodes.set("#knowledge-rule-review",review);
  app.input(review);
  await app.submit(form("knowledge-rule-spec",{reviewer:"甲",review_note:"新规格",prompt_guidance:"核对数值"},{id:"r",version:"3"}));
  assert.equal(review.elements.status.value,"draft");
  assert.equal(review.dataset.version,"4");
  assert.equal(review.fields.review_note,"核对新规格");
  assert.equal(app.nodes.get("#editor").open,true);
});

test("a delayed observation save leaves a newly opened editor intact", async () => {
  let save;
  const app = start(url => url === "/api/knowledge/observed" ? new Promise(resolve => { save = resolve; }) : knowledgeResponse(url),true,true);
  await tick();
  await app.click({view:"knowledge"});
  await app.click({knowledgeAction:"add-observed"});
  const observation = form("knowledge-observed",{pair:"en>zh",source_text:"abc",translated_text:"def",context:"上下文"});
  app.input(observation);
  const pending = app.submit(observation);
  await tick();
  await app.click({close:"editor"});
  await app.click({action:"new-plan"});
  save(response({inserted:true}));
  await pending;
  assert.equal(app.nodes.get("#editor").open,true);
  assert.match(app.nodes.get("#editor-body").innerHTML,/id="plan-form"/);
});

test("a late production preview cannot overwrite a newer preview or be committed after editing", async () => {
  let finish, n = 0;
  const app = startIntegrated(url => {
    if (url === "/api/production/preview") {
      if (++n === 1) return new Promise(resolve => { finish = resolve; });
      return response({text:"新预览",redactions:[]});
    }
    if (url === "/api/production/commit") return response({id:"p"});
  });
  await tick();
  app.el("#production-text").value = "旧输入";
  const old = app.click({action:"production-preview"});
  await tick();
  app.el("#production-text").value = "新输入";
  app.input({id:"production-text"});
  await app.click({action:"production-commit"});
  assert.equal(app.requests.some(r => r.url.endsWith("/commit")),false);
  await app.click({action:"production-preview"});
  finish(response({text:"旧预览",redactions:[]}));
  await old;
  assert.match(app.el("#production-preview").textContent,/新预览/);
  await app.click({action:"production-commit"});
  assert.equal(JSON.parse(app.requests.find(r => r.url.endsWith("/commit")).options.body).preview.text,"新预览");
});

test("v1.3 plan providers, suggested attribution adoption, MQM fields and DPO export", async () => {
  const c = {
    ...candidate("c-sug"),
    suggested_origin:"ai", suggested_tool_name:"ChatGPT", suggested_model_name:"GPT-4o",
    severity:"critical", error_spans:["坏译片段"], prev_context:"上文", next_context:"下文",
    evidence:[{article_id:"a1",url:"https://example.com/1",title:"T",published_date:"2026-12-01",date_basis:"page",collected_at:"",content_hash:"0123456789abcdef",evidence_quote:"eq"}],
    warnings:["LLM 提取的翻译归属需人工复核确认，已设为未知（线索已保留为只读建议）。"],
  };
  const app = start(url => {
    if (url.startsWith("/api/cases?")) return response({items:[c],total:1,page:1,page_size:40});
    if (url === "/api/cases/c-sug") return response({case:c,history:[]});
    if (url.startsWith("/api/export/dpo")) return response({}, 200);
  });
  await tick();
  await app.click({action:"new-plan"});
  const planHtml = app.nodes.get("#editor-body").innerHTML;
  for (const p of ["github_issues","hn_algolia","stackexchange","arxiv_api"]) {
    assert.match(planHtml, new RegExp(`value="${p}"`));
  }
  await app.click({close:"editor"});
  await app.click({view:"cases"});
  assert.match(app.nodes.get("#content").innerHTML,/data-export="dpo"/);
  await app.click({export:"dpo"});
  assert.ok(app.requests.some(r => r.url.startsWith("/api/export/dpo?")));
  await app.click({case:"c-sug"});
  const html = app.nodes.get("#editor-body").innerHTML;
  assert.match(html,/模型识别的只读归属建议/);
  assert.match(html,/data-action="adopt-suggestion"/);
  assert.match(html,/name="severity"/);
  assert.match(html,/name="error_spans"/);
  const fields = {translation_origin:{value:"unknown"},tool_name:{value:""},model_name:{value:""}};
  const cf = form("case-form",{translation_origin:"unknown",tool_name:"",model_name:"",source_lang:"en",target_lang:"zh",status:"pending"},{id:"c-sug",version:"1"});
  cf.querySelector = sel => {
    const m = sel.match(/\[name="([^"]+)"\]/);
    return m ? fields[m[1]] : null;
  };
  app.nodes.set("#case-form",cf);
  await app.click({action:"adopt-suggestion"});
  assert.equal(fields.translation_origin.value,"ai");
  assert.equal(fields.tool_name.value,"ChatGPT");
  assert.equal(fields.model_name.value,"GPT-4o");
});
