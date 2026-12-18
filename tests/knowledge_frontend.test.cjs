"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname,"../web/knowledge.js"),"utf8");
const commonSource = fs.readFileSync(path.join(__dirname,"../web/common.js"),"utf8");
const knowledgeDashboard = "/api/knowledge/dashboard?compact=true";
const knowledgeRules = "/api/knowledge/rules?compact=true";

class FormDataStub {
  constructor(form) { this.fields = form.fields || {}; }
  get(name) { return this.fields[name] ?? null; }
  getAll(name) { return [].concat(this.fields[name] ?? []); }
  has(name) { return Object.hasOwn(this.fields,name); }
}
const form = (id,fields={},dataset={}) => ({id,fields,dataset});
function start(override) {
  const window = {}, calls = [], editors = [], notices = [];
  let refreshes = 0, closes = 0;
  class Reader {
    readAsDataURL(file) { this.result = "data:application/octet-stream;base64," + file.base64; this.onload(); }
  }
  // Same context for both scripts: the shared TECommon binding is lexical, as in the browser.
  const sandbox = vm.createContext({window,URL,URLSearchParams,FormData:FormDataStub,FileReader:Reader,Date,AbortController});
  vm.runInContext(commonSource,sandbox);
  vm.runInContext(source,sandbox);
  const knowledge = window.TEKnowledge;
  const ctx = {api:async (url,method="GET",body,signal) => {
    calls.push({url,method,body,signal});
    const result = override?.(url,method,body,signal);
    if (result !== undefined) return result;
    return url === knowledgeDashboard ? {counts:{total:0},entry_types:{reported:0,reconstructed:0,statistical:0,pattern:0},entry_type_labels:{reported:"来源报告的实例",reconstructed:"教学重构",statistical:"研究统计结论",pattern:"语言错误模式"},status_labels:{pending:"待复核",reviewed:"知识已复核",deprecated:"已停用"},rule_status_labels:{draft:"草案",active:"已启用",retired:"已停用"},coverage:[],taxonomy:[],settings:{enabled:false,interval_minutes:60,pair_target:100,next_run:null},cycles:[],imports:[],unmapped:0,source_health:[]} : {items:[],total:0};
  },refresh:async () => { refreshes++; },openEditor:(title,html) => { editors.push({title,html}); return true; },closeEditor:() => { closes++; },notice:message => notices.push(message)};
  return {knowledge,ctx,calls,editors,notices,get refreshes(){return refreshes;},get closes(){return closes;}};
}

test("view reads do not start collection, activate rules, or write settings",async () => {
  const app = start();
  const signal = {test:true};
  const html = await app.knowledge.renderView(app.ctx.api,signal);
  assert.equal(app.calls.length,2);
  assert.ok(app.calls.every(call => call.method === "GET" && call.signal === signal));
  assert.match(html,/重建示例不代表模型实际输出/);
  assert.match(html,/data-knowledge-tab="overview"/);
  assert.match(html,/data-knowledge-tab="taxonomy"/);
  assert.doesNotMatch(html,/来源访问与自动退避|本地定时整理未开启/);
  assert.match(html,/导入研究工作簿/);
});

test("knowledge content and source links remain inert",() => {
  const app = start();
  const html = app.knowledge.itemDetail({id:'"><img src=x onerror=1>',version:1,entry_type:"reconstructed",status:"pending",source_text:"<script>alert(1)</script>",explanation:"&<img>",sources:[{source_url:"javascript:alert(1)",source_title:"<iframe>",file:"<script>"},{source_url:"https://user:secret@example.com/",source_title:"credentials"},{source_url:"https://example.com/source",source_title:"safe"}]});
  assert.doesNotMatch(html,/<script>|<img|<iframe|href="javascript:|href="https:\/\/user:secret/);
  assert.match(html,/&lt;script&gt;/);
  assert.match(html,/href="https:\/\/example.com\/source"/);
  assert.match(html,/教学重构，不代表某模型实际出错/);
});

test("item provenance, original classification and dual review remain visible",() => {
  const app = start();
  const html = app.knowledge.itemDetail({id:"a",version:3,entry_type:"pattern",status:"pending",error_l1:"术语",error_l2:"近形缩写",unmapped:true,require_second_review:true,sources:[{file:"study.xlsx",sheet:"Patterns",row:17,external_id:"PAT-2",citation_kind:"research-note",model_reported:"未披露",entry_type:"pattern"}],reviews:[{reviewer:"甲",review_note:"首审依据"}]});
  for (const text of ["这是语言错误模式","两位不同复核人","术语 / 近形缩写","原分类尚未映射","study.xlsx","Patterns","PAT-2","行 17","首审依据"]) assert.ok(html.includes(text));
});

test("only applied filters determine export scope and pagination is excluded",async () => {
  const app = start();
  await app.knowledge.handleSubmit(form("knowledge-filters",{q:"A & B",entry_type:"pattern",status:"pending",pair:"en>zh",domain:"医疗",taxonomy_code:"SEM-01"}),app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgePage:"1"}},app.ctx);
  const url = app.knowledge.exportUrl("csv");
  const params = new URL(url,"http://localhost").searchParams;
  assert.equal(params.get("q"),"A & B");
  assert.equal(params.get("pair"),"en>zh");
  assert.equal(params.get("domain"),"医疗");
  assert.equal(params.has("page"),false);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"reset"}},app.ctx);
  assert.equal(app.knowledge.exportUrl("jsonl"),"/api/knowledge/export.jsonl?");
  assert.throws(() => app.knowledge.exportUrl("training"),/导出格式无效/);
});

test("review requires signature and explanation, and unsupported rules cannot activate",async () => {
  const app = start();
  await assert.rejects(app.knowledge.handleSubmit(form("knowledge-review",{status:"reviewed",reviewer:"甲",review_note:""},{id:"a",version:"1"}),app.ctx),/复核人和复核说明/);
  await assert.rejects(app.knowledge.handleSubmit(form("knowledge-rule-review",{status:"active",reviewer:"甲",review_note:"已查证"},{id:"r",version:"1",reviewed:"0"}),app.ctx),/没有已复核支持记录/);
  assert.equal(app.calls.length,0);
  const html = app.knowledge.ruleDetail({id:"r",version:1,status:"draft",support_reviewed:0});
  assert.match(html,/<option value="active" disabled>/);
});

test("stale rule history is not presented as current evidence or an exportable checklist",() => {
  const app = start();
  const old = {id:"r",version:3,status:"draft",stale:true,support_total:0,support_reviewed:0,
    observed_total:7,examples:[{source_text:"Archived example"}],models_reported:{OldModel:7},
    sources:["https://archived.test/"],prevention_digest:["Old prevention"]};
  const html = app.knowledge.render({rules:[old]},"rules");
  assert.match(html,/依据失效/);
  assert.doesNotMatch(html,/实测 7/);
  for (const kind of ["prompt-pack-md","rule-spec","checklist"]) assert.ok(html.includes(`data-knowledge-rule-export="${kind}" disabled`));
  assert.match(html,/data-knowledge-rule-export="jsonl">/);
  const detail = app.knowledge.ruleDetail(old);
  assert.match(detail,/依据失效/);
  assert.match(detail,/<option value="active" disabled>/);
  assert.doesNotMatch(detail,/OldModel|archived.test|Archived example|Old prevention/);
});

test("review version conflict retains the open form and does not advance",async () => {
  const app = start(() => Promise.reject(new Error("版本冲突")));
  await assert.rejects(app.knowledge.handleSubmit(form("knowledge-review",{status:"reviewed",reviewer:"甲",review_note:"核对原资料"},{id:"a/b",version:"4"}),app.ctx),/版本冲突/);
  assert.equal(app.calls[0].url,"/api/knowledge/items/a%2Fb");
  assert.equal(app.calls[0].body.version,4);
  assert.equal(app.closes,0);
  assert.equal(app.refreshes,0);
});

test("first high risk review remains pending and explains the second reviewer",async () => {
  const app = start(() => ({id:"a",status:"pending",require_second_review:true}));
  await app.knowledge.handleSubmit(form("knowledge-review",{status:"reviewed",reviewer:"甲",review_note:"首审"},{id:"a",version:"1"}),app.ctx);
  assert.equal(app.closes,1);
  assert.equal(app.refreshes,1);
  assert.match(app.notices[0],/首审已记录.*另一位复核人/);
});

test("explicitly returning a high risk item to pending does not claim a first approval",async () => {
  const app = start(() => ({id:"a",status:"pending",require_second_review:true}));
  await app.knowledge.handleSubmit(form("knowledge-review",{status:"pending",reviewer:"甲",review_note:"证据不足，退回待复核"},{id:"a",version:"3"}),app.ctx);
  assert.equal(app.calls[0].body.status,"pending");
  assert.equal(app.closes,1);
  assert.equal(app.refreshes,1);
  assert.equal(app.notices[0],"复核已保存，历史记录已保留。");
  assert.doesNotMatch(app.notices[0],/首审|另一位复核人/);
});

test("coverage plan choice creates a disabled manual plan without executing it",async () => {
  const app = start(() => ({plan:{name:"en>zh 覆盖补充",enabled:false}}));
  await app.knowledge.handleClick({dataset:{knowledgePair:"en>zh"}},app.ctx);
  assert.equal(app.calls.length,0);
  assert.match(app.editors[0].html,/不会立即联网/);
  await app.knowledge.handleSubmit(form("knowledge-gap-plan",{pair:"en>zh",use_llm:"false"}),app.ctx);
  assert.equal(app.calls.length,1);
  assert.equal(app.calls[0].url,"/api/knowledge/coverage-plan");
  assert.equal(app.calls[0].body.use_llm,false);
  assert.match(app.notices[0],/检查来源、预算和范围后运行/);
});

test("import previews file bytes before any commit and failed commit is retryable",async () => {
  let fail = true;
  const app = start((url,method,body) => {
    if (url.endsWith("/preview")) return {preview_id:"p",summary:{file:"research.xlsx",rows:12,valid:12,invalid:0,duplicates:3,unmapped:1,entry_types:{reported:2,reconstructed:7,statistical:2,pattern:1},pairs:{"en>zh":12},sheets:["案例库"],ignored_sheets:["说明"]},errors:[],samples:[]};
    if (url.endsWith("/commit")) return fail ? Promise.reject(new Error("写入失败")) : {inserted:12,merged:3};
  });
  const upload = form("knowledge-import");
  upload.querySelector = () => ({files:[{name:"research.xlsx",size:50,base64:"UEs="}]});
  await app.knowledge.handleSubmit(upload,app.ctx);
  assert.equal(app.calls.length,1);
  assert.equal(app.calls[0].url,"/api/knowledge/import/preview");
  assert.equal(app.calls[0].body.filename,"research.xlsx");
  assert.equal(app.calls[0].body.content_base64,"UEs=");
  assert.match(app.editors[0].html,/确认导入/);
  assert.match(app.editors[0].html,/有效条目 12/);
  assert.match(app.editors[0].html,/教学重构 7/);
  assert.match(app.editors[0].html,/预计重复合并 3/);
  await assert.rejects(app.knowledge.handleClick({dataset:{knowledgeAction:"commit-import",previewId:"p"}},app.ctx),/写入失败/);
  assert.equal(app.closes,1);
  fail = false;
  await app.knowledge.handleClick({dataset:{knowledgeAction:"commit-import",previewId:"p"}},app.ctx);
  assert.equal(app.closes,2);
  assert.match(app.notices[0],/新增 12 条，合并 3 条/);
  await assert.rejects(app.knowledge.handleClick({dataset:{knowledgeAction:"commit-import",previewId:"p"}},app.ctx),/预览已失效/);
});

test("invalid files and out of range settings are rejected before backend writes",async () => {
  const app = start();
  const upload = form("knowledge-import");
  upload.querySelector = () => ({files:[{name:"research.exe",size:50}]});
  await assert.rejects(app.knowledge.handleSubmit(upload,app.ctx),/请选择 .xlsx/);
  upload.querySelector = () => ({files:[{name:"research.xlsx",size:21 * 1024 * 1024}]});
  await assert.rejects(app.knowledge.handleSubmit(upload,app.ctx),/最多 20 MB/);
  await assert.rejects(app.knowledge.handleSubmit(form("knowledge-settings",{interval_minutes:"1",pair_target:"100"}),app.ctx),/允许范围/);
  assert.equal(app.calls.length,0);
});

test("unrelated app actions and forms are left to the existing controller",async () => {
  const app = start();
  assert.equal(await app.knowledge.handleClick({dataset:{action:"new-plan"}},app.ctx),false);
  assert.equal(await app.knowledge.handleSubmit(form("case-form"),app.ctx),false);
  assert.equal(app.calls.length,0);
});

test("the live dashboard contract uses labels separately from entry counts",() => {
  const app = start();
  // Field names and enum values mirror Knowledge.dashboard(), not the old case contract.
  const dashboard = {counts:{total:2200,pending:2200,reviewed:0,deprecated:0,rules:410,active_rules:0},entry_types:{reported:37,reconstructed:912,statistical:51,pattern:1200},entry_type_labels:{reported:"来源报告的实例",reconstructed:"教学重构",statistical:"研究统计结论",pattern:"语言错误模式"},status_labels:{pending:"待复核",reviewed:"知识已复核",deprecated:"已停用"},rule_status_labels:{draft:"草案",active:"已启用",retired:"已停用"},coverage:[{pair:"en>zh",total:1300,reviewed:0,target:100,deficit:100,pattern_families:400}],settings:{enabled:false,interval_minutes:60,pair_target:100,next_run:null},taxonomy:[{code:"accuracy.mistranslation",dimension:"准确性",label:"误译",definition:"译文命题内容与原文不符。",check:"核对命题",limitations:"需语境"}],cycles:[],imports:[],rules:[],unmapped:0,source_health:[]};
  const html = app.knowledge.render({dashboard,items:{items:[{id:"example",entry_type:"reconstructed",status:"pending",pair:"en>zh",taxonomy_code:"accuracy.mistranslation",source_text:"study phrase",translated_text:"wrong phrase"}],total:1,page:1,page_size:30}});
  assert.match(html,/<option value="reported">来源报告的实例<\/option>/);
  assert.match(html,/<option value="reconstructed">教学重构<\/option>/);
  assert.match(html,/<option value="statistical">研究统计结论<\/option>/);
  assert.doesNotMatch(html,/<option value="reported">37<\/option>|value="reported_case"|value="reconstructed_example"/);
  assert.match(html,/accuracy.mistranslation · 误译/);
});

test("statistical records are explicitly distinct from actual sentence-pair evidence",() => {
  const app = start();
  const html = app.knowledge.itemDetail({id:"s",version:1,entry_type:"statistical",status:"pending",source_text:"研究统计占位",translated_text:"—"});
  assert.match(html,/研究统计结论，不是可核验的实际句对/);
  assert.match(html,/占位示例不能充当模型输出或错误事件/);
});

test("conflicting sources expose each original variant without claiming a shared nature",() => {
  const app = start();
  const html = app.knowledge.itemDetail({id:"a",version:2,entry_type:"reconstructed",status:"pending",conflicting_sources:true,source_text:"same",translated_text:"first wrong",sources:[{entry_type:"reconstructed",file:"first.xlsx",sheet:"案例库",row:2,source_text:"same",translated_text:"first wrong",corrected_text:"first reference",explanation:"teaching construction",error_l1:"准确性",error_l2:"误译"},{entry_type:"reported",file:"second.xlsx",sheet:"收集",row:9,source_text:"same",translated_text:"second wrong",corrected_text:"second reference",explanation:"reported alternative",error_l1:"准确性",error_l2:"幻觉"}]});
  for (const text of ["合并来源存在差异","主记录保留首份来源","不代表所有来源均认可","教学重构","来源报告的实例","first wrong","second wrong","first reference","second reference","teaching construction","reported alternative"]) assert.ok(html.includes(text),text);
  assert.match(html,/<details open><summary>此来源的原始句对与说明/);
});

test("a synced case opens its source case instead of offering an unsupported knowledge review",() => {
  const app = start();
  const html = app.knowledge.itemDetail({id:"k",version:1,entry_type:"reported",status:"reviewed",source_case_id:"original-case"});
  assert.match(html,/data-case="original-case"/);
  assert.match(html,/复核状态跟随原案例/);
  assert.doesNotMatch(html,/id="knowledge-review"/);
});

test("source health and local iteration history show persistent backoff evidence",async () => {
  const app = start();
  await app.knowledge.handleClick({dataset:{knowledgeTab:"overview"}},app.ctx);
  const html = app.knowledge.render({dashboard:{counts:{},entry_type_labels:{},coverage:[],settings:{enabled:true,interval_minutes:60,pair_target:100},taxonomy:[],source_health:[{host:"example.com",successes:2,failures:5,consecutive_failures:3,last_error:"来源限流 <429>",next_attempt:"2026-09-30T14:00:00+00:00"}],cycles:[{created:"2026-09-30T13:00:00+00:00",automatic:true,total:99,rules:12,changed_rules:2,unmapped:4}]},items:{items:[],total:0}});
  for (const text of ["来源访问与自动退避","example.com","2 / 5","来源限流 &lt;429&gt;","可再尝试时间","跨任务来源退避","最近整理记录","定时整理"]) assert.ok(html.includes(text),text);
});

test("manual taxonomy and prevention edits travel with the review version",async () => {
  const app = start(() => ({id:"k",status:"reviewed"}));
  await app.knowledge.handleSubmit(form("knowledge-review",{status:"reviewed",reviewer:"甲",review_note:"原标签已核对",taxonomy_code:"accuracy.negation",prevention:"逐项检查否定范围。"},{id:"k",version:"6"}),app.ctx);
  assert.equal(app.calls[0].body.version,6);
  assert.equal(app.calls[0].body.taxonomy_code,"accuracy.negation");
  assert.equal(app.calls[0].body.prevention,"逐项检查否定范围。");
});

test("reference source plans retain separate model choices and never start a run",async () => {
  const app = start(() => ({id:"p",name:"参考来源 · API",enabled:false}));
  await app.knowledge.handleClick({dataset:{knowledgeAction:"source-plan-llm"}},app.ctx);
  assert.equal(app.calls.length,1);
  assert.equal(app.calls[0].url,"/api/knowledge/source-plan");
  assert.equal(app.calls[0].body.use_llm,true);
  assert.match(app.notices[0],/参考来源 · API/);
});

test("source notes show their title and open the full article without inventing a sentence pair",() => {
  const app = start();
  const note = {id:"n",version:1,entry_type:"source_note",status:"pending",source_text:"",translated_text:"",source_title:"Historic translation problems",source_article_id:"article-7",explanation:"The source article discusses several historical translation problems."};
  const list = app.knowledge.render({dashboard:{counts:{total:1},entry_types:{source_note:1},entry_type_labels:{source_note:"正文研究线索"},coverage:[],settings:{},taxonomy:[]},items:{items:[note],total:1,page_size:30}});
  assert.match(list,/Historic translation problems/);
  assert.match(list,/正文研究线索/);
  const detail = app.knowledge.itemDetail(note);
  assert.match(detail,/尚未提取完整原文与错译句对/);
  assert.match(detail,/正文摘录不构成已确认案例/);
  assert.match(detail,/分类或复核不会将其变成实际实例/);
  assert.match(detail,/data-article="article-7"/);
  assert.match(detail,/查看缓存全文与人工补录/);
  assert.match(detail,/正文摘录（尚未提取完整句对）/);
});

test("the default knowledge list is not displaced by the full coverage and organization tables",() => {
  const app = start();
  const dashboard = {counts:{total:8284,pending:8284,rules:1686},entry_types:{pattern:6000,reconstructed:1800,reported:384,statistical:100},entry_type_labels:{reported:"来源报告的实例",reconstructed:"教学重构",statistical:"研究统计结论",pattern:"语言错误模式"},coverage:Array.from({length:80},(_,i) => ({pair:`pair-${i}`,total:100,reviewed:0,target:100,deficit:100,pattern_families:50})),settings:{enabled:false,interval_minutes:60,pair_target:100},taxonomy:[],source_health:[],cycles:[]};
  const html = app.knowledge.render({dashboard,items:{items:[{id:"item",entry_type:"pattern",status:"pending",source_text:"visible first row",translated_text:"wrong phrase"}],total:8284,page_size:30}});
  assert.match(html,/visible first row/);
  assert.doesNotMatch(html,/data-knowledge-pair=|来源访问与自动退避|最近整理记录/);
  for (const tab of ["items","rules","overview","taxonomy"]) assert.match(html,new RegExp(`data-knowledge-tab="${tab}"`));
});

test("overview and taxonomy read only the dashboard endpoint",async () => {
  for (const tab of ["overview","taxonomy"]) {
    const app = start();
    await app.knowledge.handleClick({dataset:{knowledgeTab:tab}},app.ctx);
    await app.knowledge.renderView(app.ctx.api);
    assert.equal(app.calls.length,1);
    assert.equal(app.calls[0].url,knowledgeDashboard);
  }
});

test("rule lists render fifty rows per page and reset pagination when filters change",async () => {
  const rows = Array.from({length:1686},(_,i) => ({id:`rule-${i}`,status:"draft",label:"误译",taxonomy_code:"accuracy.mistranslation",scope:{pair:"en>zh",domain:i < 3 ? "法律" : "通用"},check:"核对命题含义",limitations:"需完整语境",support_total:4,support_reviewed:0,reported_total:1,reconstructed_total:3}));
  const app = start(url => url === knowledgeRules ? {items:rows} : undefined);
  await app.knowledge.handleClick({dataset:{knowledgeTab:"rules"}},app.ctx);
  let html = await app.knowledge.renderView(app.ctx.api);
  assert.equal((html.match(/data-knowledge-rule="/g) || []).length,50);
  assert.match(html,/data-knowledge-rule="rule-0"/);
  assert.doesNotMatch(html,/data-knowledge-rule="rule-50"/);
  assert.match(html,/全部 1686 条/);
  await app.knowledge.handleClick({dataset:{knowledgeRulePage:"1"}},app.ctx);
  html = await app.knowledge.renderView(app.ctx.api);
  assert.match(html,/data-knowledge-rule="rule-50"/);
  assert.doesNotMatch(html,/data-knowledge-rule="rule-0"/);
  await app.knowledge.handleSubmit(form("knowledge-rule-filters",{q:"法律",status:"draft",pair:"en>zh",taxonomy_code:"accuracy.mistranslation"}),app.ctx);
  html = await app.knowledge.renderView(app.ctx.api);
  assert.equal((html.match(/data-knowledge-rule="/g) || []).length,3);
  assert.match(html,/第 1 \/ 1 页/);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"reset-rules"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeRulePage:"33"}},app.ctx);
  html = await app.knowledge.renderView(app.ctx.api);
  assert.equal((html.match(/data-knowledge-rule="/g) || []).length,36);
  assert.match(html,/第 34 \/ 34 页/);
});

test("the taxonomy view exposes definitions, checks and limitations and filters them locally",async () => {
  const actualShape = {code:"accuracy.mistranslation",dimension:"准确性",label:"误译",definition:"译文命题内容与原文不符。",check:"对照上下文核对人物、动作、条件和限定范围。",limitations:"需完整上下文；合理释义不能仅凭词面差异判错。"};
  const app = start();
  await app.knowledge.handleClick({dataset:{knowledgeTab:"taxonomy"}},app.ctx);
  const dashboard = {counts:{},taxonomy:[actualShape,{...actualShape,code:"accuracy.omission",label:"遗漏",definition:"原文信息未传达",check:"核对限定条件",limitations:"需确认摘要范围"}],coverage:[],settings:{}};
  let html = app.knowledge.render({dashboard});
  for (const text of ["维度","分类 / 代码","定义","检查建议","适用边界",actualShape.code,actualShape.definition,actualShape.check,actualShape.limitations]) assert.ok(html.includes(text),text);
  await app.knowledge.handleSubmit(form("knowledge-taxonomy-filters",{q:"摘要范围"}),app.ctx);
  html = app.knowledge.render({dashboard});
  assert.match(html,/accuracy.omission/);
  assert.doesNotMatch(html,/accuracy.mistranslation/);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"reset-taxonomy"}},app.ctx);
  html = app.knowledge.render({dashboard});
  assert.match(html,/accuracy.mistranslation/);
});

test("local rule paging and filtering reuse the full rules and dashboard snapshots",async () => {
  const rows = Array.from({length:2273},(_,i) => ({id:`r${i}`,label:"误译",status:"draft",scope:{pair:"en>zh",domain:"通用"},support_total:1,support_reviewed:0}));
  const app = start(url => url === knowledgeRules ? {items:rows} : undefined);
  app.ctx.refresh = () => app.knowledge.renderView(app.ctx.api);
  await app.knowledge.handleClick({dataset:{knowledgeTab:"rules"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeRulePage:"1"}},app.ctx);
  await app.knowledge.handleSubmit(form("knowledge-rule-filters",{q:"误译",status:"draft",pair:"en>zh"}),app.ctx);
  assert.equal(app.calls.filter(call => call.url === knowledgeRules).length,1);
  assert.equal(app.calls.filter(call => call.url === knowledgeDashboard).length,1);
  app.knowledge.invalidate();
  await app.knowledge.renderView(app.ctx.api);
  assert.equal(app.calls.filter(call => call.url === knowledgeRules).length,2);
  assert.equal(app.calls.filter(call => call.url === knowledgeDashboard).length,2);
});

test("successful review and organize invalidate cached knowledge and rule counts",async () => {
  const app = start((url,method) => method === "PUT" ? {status:"reviewed"} : url === "/api/knowledge/organize" ? {status:"completed"} : undefined);
  app.ctx.refresh = () => app.knowledge.renderView(app.ctx.api);
  await app.knowledge.handleClick({dataset:{knowledgeTab:"rules"}},app.ctx);
  await app.knowledge.handleSubmit(form("knowledge-review",{status:"reviewed",reviewer:"甲",review_note:"核对证据"},{id:"a",version:"1"}),app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"organize"}},app.ctx);
  assert.equal(app.calls.filter(call => call.url === knowledgeDashboard).length,3);
  assert.equal(app.calls.filter(call => call.url === knowledgeRules).length,3);
});

test("a committed import reloads the knowledge and rules snapshots",async () => {
  const app = start(url => url.endsWith("/preview") ? {preview_id:"p",summary:{valid:1},errors:[],samples:[]} : url.endsWith("/commit") ? {inserted:1,merged:0} : undefined);
  app.ctx.refresh = () => app.knowledge.renderView(app.ctx.api);
  await app.knowledge.handleClick({dataset:{knowledgeTab:"rules"}},app.ctx);
  const upload = form("knowledge-import");
  upload.querySelector = () => ({files:[{name:"rows.xlsx",size:50,base64:"UEs="}]});
  await app.knowledge.handleSubmit(upload,app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"commit-import",previewId:"p"}},app.ctx);
  assert.equal(app.calls.filter(call => call.url === knowledgeDashboard).length,2);
  assert.equal(app.calls.filter(call => call.url === knowledgeRules).length,2);
});

test("a failed full-rules read does not cache a partial view or its rejection",async () => {
  let failed = true;
  const app = start(url => url === knowledgeRules && failed ? Promise.reject(new Error("offline")) : undefined);
  await app.knowledge.handleClick({dataset:{knowledgeTab:"rules"}},app.ctx);
  await assert.rejects(app.knowledge.renderView(app.ctx.api),/offline/);
  failed = false;
  await app.knowledge.renderView(app.ctx.api);
  assert.equal(app.calls.filter(call => call.url === knowledgeDashboard).length,2);
  assert.equal(app.calls.filter(call => call.url === knowledgeRules).length,2);
});

test("aborted reads cannot replace a later dashboard snapshot",async () => {
  let finishOld, reads = 0;
  const app = start(url => {
    if (url !== knowledgeDashboard) return undefined;
    if (++reads === 1) return new Promise(resolve => { finishOld = resolve; });
    return {counts:{total:99},taxonomy:[],coverage:[],settings:{}};
  });
  const controller = new AbortController();
  const old = app.knowledge.renderView(app.ctx.api,controller.signal);
  const cancelled = assert.rejects(old,error => error.name === "AbortError");
  controller.abort(); app.knowledge.invalidate();
  let html = await app.knowledge.renderView(app.ctx.api);
  finishOld({counts:{total:1},taxonomy:[],coverage:[],settings:{}});
  await cancelled;
  html = await app.knowledge.renderView(app.ctx.api);
  assert.match(html,/<strong>99<\/strong>/);
  assert.equal(reads,2);
});

test("a slow old item request cannot replace the newer item or revive after cancellation",async () => {
  let finishA;
  const app = start(url => url.endsWith("/A") ? new Promise(resolve => { finishA = resolve; }) : {id:"B",version:1,entry_type:"pattern",status:"pending",source_title:"DETAIL_B"});
  const pending = app.knowledge.handleClick({dataset:{knowledgeItem:"A"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeItem:"B"}},app.ctx);
  assert.equal(app.calls[0].signal.aborted,true);
  finishA({id:"A",version:1,entry_type:"pattern",status:"pending",source_title:"DETAIL_A"});
  await pending;
  assert.equal(app.editors.length,1);
  assert.match(app.editors[0].html,/DETAIL_B/);
  const later = app.knowledge.handleClick({dataset:{knowledgeItem:"A"}},app.ctx);
  app.knowledge.cancelDetails();
  finishA({id:"A",version:1,entry_type:"pattern",status:"pending",source_title:"DETAIL_A"});
  await later;
  assert.equal(app.editors.length,1);
});

test("item and rule details share cancellation and stale failures stay silent",async () => {
  let failItem;
  const app = start(url => url.includes("/items/") ? new Promise((resolve,reject) => { failItem = reject; }) : {id:"rule",version:1,status:"draft",label:"CURRENT_RULE",support_reviewed:0});
  const old = app.knowledge.handleClick({dataset:{knowledgeItem:"old"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeRule:"rule"}},app.ctx);
  failItem(new Error("old connection failed"));
  await old;
  assert.equal(app.editors.length,1);
  assert.match(app.editors[0].html,/CURRENT_RULE/);
});

test("a local tab change cancels details before a delayed workbench refresh completes",async () => {
  let finishDetail, finishRefresh;
  const app = start(url => url.includes("/items/") ? new Promise(resolve => { finishDetail = resolve; }) : undefined);
  app.ctx.refresh = () => new Promise(resolve => { finishRefresh = resolve; });
  const pending = app.knowledge.handleClick({dataset:{knowledgeItem:"old"}},app.ctx);
  const tab = app.knowledge.handleClick({dataset:{knowledgeTab:"taxonomy"}},app.ctx);
  assert.equal(app.calls[0].signal.aborted,true);
  finishDetail({id:"old",version:1,status:"pending",entry_type:"pattern"});
  await pending;
  assert.equal(app.editors.length,0);
  finishRefresh(); await tab;
});

test("reviewing the last filtered item on a page returns to an existing page",async () => {
  const app = start(url => {
    if (!url.startsWith("/api/knowledge/items?")) return undefined;
    const page = Number(new URL(url,"http://localhost").searchParams.get("page"));
    return {items:page === 3 ? [] : [{id:"last-existing-page",entry_type:"pattern",status:"pending",source_text:"still pending"}],total:60,page,page_size:30};
  });
  await app.knowledge.handleClick({dataset:{knowledgePage:"1"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgePage:"1"}},app.ctx);
  const html = await app.knowledge.renderView(app.ctx.api);
  assert.match(html,/still pending/);
  assert.match(html,/第 2 页/);
  assert.deepEqual(app.calls.filter(call => call.url.startsWith("/api/knowledge/items?")).map(call => new URL(call.url,"http://localhost").searchParams.get("page")),["3","2"]);
});

test("rule export builds human checklist, csv and jsonl URLs and blocks unapplied rule filter drafts", async () => {
  const downloads = [];
  const rows = [{id:"r1",status:"active",label:"误译",taxonomy_code:"accuracy.mistranslation",scope:{pair:"en>zh",domain:"医疗"},check:"核对命题",limitations:"需语境",support_total:2,support_reviewed:2}];
  const app = start(url => url === knowledgeRules ? {items:rows} : undefined);
  app.ctx.downloadFile = async (url, filename) => { downloads.push({url, filename}); };
  await app.knowledge.handleClick({dataset:{knowledgeTab:"rules"}},app.ctx);
  await app.knowledge.handleSubmit(form("knowledge-rule-filters",{q:"医疗",status:"active",pair:"en>zh",taxonomy_code:"accuracy.mistranslation"}),app.ctx);
  assert.equal(app.knowledge.ruleExportUrl("checklist"), "/api/knowledge/rules/export.checklist?q=%E5%8C%BB%E7%96%97&status=active&pair=en%3Ezh&taxonomy_code=accuracy.mistranslation");
  await app.knowledge.handleClick({dataset:{knowledgeRuleExport:"checklist"}},app.ctx);
  assert.equal(downloads[0].filename, "translation-knowledge-checklist.json");
  assert.match(app.notices.at(-1), /人工核查清单/);

  // Editing rule filter without clicking Filter marks draft dirty and blocks export.
  assert.equal(app.knowledge.updateFilterDraft(form("knowledge-rule-filters",{q:"未应用修改",status:"active",pair:"en>zh",taxonomy_code:"accuracy.mistranslation"})), true);
  assert.equal(app.knowledge.hasFilterDraft(), true);
  await assert.rejects(app.knowledge.handleClick({dataset:{knowledgeRuleExport:"csv"}},app.ctx), /尚未应用/);
  app.knowledge.clearFilterDraft();
  assert.equal(app.knowledge.hasFilterDraft(), false);
});

test("analytics tab, rule engineering exports, and rule spec UI work cleanly", async () => {
  const downloads = [];
  const app = start(url => {
    if (url.startsWith("/api/analytics/matrix")) {
      return {
        summary: {items_total: 4, items_reviewed: 2, distinct_models: 1, rules_engineered: 1, rules_total: 2, rules_with_detector: 1},
        model_matrix: [{model: "gpt-5-test", total: 4, reviewed: 2, by_dimension: {"准确性": 4}, top_subtypes: [{code: "accuracy.instruction_leakage", label: "指令泄漏 / 对话腔", count: 4}]}],
        rule_gaps: [{pair: "en>zh", domain: "technical", taxonomy_code: "accuracy.instruction_leakage", label: "指令泄漏 / 对话腔", total: 4, reviewed: 2, rule_id: "r1", rule_status: "draft", has_prompt_guidance: false, has_detector: false}],
        dimension_breakdown: [{dimension: "准确性", total: 4, reviewed: 2}],
        layer_distribution: [{layer: "prompt", label: "Prompt 约束", count: 4}],
        honesty: "统计仅反映当前已收录/已复核样本数量。",
      };
    }
    return undefined;
  });
  app.ctx.downloadFile = async (url, filename) => { downloads.push({url, filename}); };

  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}}, app.ctx);
  const html = await app.knowledge.renderView(app.ctx.api);
  assert.match(html, /gpt-5-test/);
  assert.match(html, /高频规则缺口/);
  assert.match(html, /样本数量/);

  assert.equal(app.knowledge.ruleExportUrl("prompt-pack-md"), "/api/knowledge/rules/export.prompt-pack?format=md");
  assert.equal(app.knowledge.ruleExportUrl("rule-spec"), "/api/knowledge/rules/export.rule-spec?with_dry_run=true");
  await app.knowledge.handleClick({dataset:{knowledgeRuleExport:"prompt-pack-md"}}, app.ctx);
  assert.equal(downloads[0].filename, "translation-prompt-pack.md");

  const detail = app.knowledge.ruleDetail({
    id: "r1", version: 2, status: "draft", label: "指令泄漏 / 对话腔", taxonomy_code: "accuracy.instruction_leakage",
    scope: {pair: "en>zh", domain: "technical"}, check: "检查对话腔", limitations: "不自动判错",
    support_total: 2, support_reviewed: 1, mitigation_layers: ["prompt", "post_deterministic"],
    prompt_guidance: "只输出译文", prevention_digest: ["禁止寒暄前缀"], models_reported: {"gpt-5-test": 2},
  }, app.ctx);
  assert.match(detail, /knowledge-rule-spec/);
  assert.match(detail, /离线回测当前检测器/);
  assert.match(detail, /禁止寒暄前缀/);
});

test("saving and testing a detector preserve case sensitivity, script defaults and minimum length", async () => {
  const app = start((_url,method) => method === "PUT" ? {id:"rule",version:4} : {caught_errors:1,evaluated_bad:2});
  for (const [fields,expected] of [
    [{detector_mode:"regex_source_target",source_pattern:"Name",target_pattern:"NOM",invert:"on"},
      {mode:"regex_source_target",source_pattern:"Name",target_pattern:"NOM",ignore_case:false,invert:true}],
    [{detector_mode:"untranslated_ratio",script:"cjk_in_target",min_chars:"37"},
      {mode:"untranslated_ratio",script:"cjk_in_target",min_chars:37}],
  ]) {
    const spec = form("knowledge-rule-spec",{...fields,reviewer:"甲",review_note:"保存",mitigation_layers:["prompt"]},{id:"rule",version:"3"});
    const box = {};
    spec.querySelector = () => box;
    await app.knowledge.handleClick({dataset:{knowledgeAction:"dry-run-rule"},closest:() => spec},app.ctx);
    assert.match(box.innerHTML,/命中 1/);
    await app.knowledge.handleSubmit(spec,app.ctx);
    for (const call of app.calls.slice(-2)) assert.deepEqual(JSON.parse(JSON.stringify(call.body.detector)),expected);
  }
  const detail = app.knowledge.ruleDetail({id:"r",version:1,detector:{ignore_case:false,min_chars:37},mitigation_layers:["human_checklist","prompt"]});
  assert.doesNotMatch(detail,/name="ignore_case" checked/);
  assert.match(detail,/name="min_chars" value="37"/);
  assert.ok(detail.indexOf('value="human_checklist" checked') < detail.indexOf('value="prompt" checked'));
});

test("late dry-run results cannot appear after edits or after opening another rule", async () => {
  for (const replaced of [false,true]) {
    let done;
    const app = start(url => url.endsWith("/dry-run") ? new Promise(resolve => { done = resolve; }) : {id:"new",version:1});
    const spec = form("knowledge-rule-spec",{detector_mode:"number_mismatch"},{id:"old",editRevision:"1"});
    const box = {};
    spec.querySelector = () => box;
    const button = {dataset:{knowledgeAction:"dry-run-rule"},closest:() => spec};
    const pending = app.knowledge.handleClick(button,app.ctx);
    if (replaced) await app.knowledge.handleClick({dataset:{knowledgeRule:"new"}},app.ctx);
    else spec.dataset.editRevision = "2";
    done({caught_errors:7,evaluated_bad:7});
    await pending;
    assert.equal(box.innerHTML,undefined);
    assert.equal(button.disabled,false);
    assert.equal(app.notices.length,0);
  }
});

test("analytics filter drafts keep the applied scope until submitted", async () => {
  const app = start();
  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}},app.ctx);
  const filters = form("knowledge-analytics-filters",{scope:"all",origin:""});
  app.knowledge.updateFilterDraft(filters);
  assert.equal(app.knowledge.hasFilterDraft(),false);
  filters.fields.origin = "unknown";
  app.knowledge.updateFilterDraft(filters);
  assert.equal(app.knowledge.hasFilterDraft(),true);
  await app.knowledge.handleSubmit(filters,app.ctx);
  assert.equal(app.knowledge.hasFilterDraft(),false);
  await app.knowledge.renderView(app.ctx.api);
  assert.ok(app.calls.some(call => call.url === "/api/analytics/matrix?scope=all&origin=unknown"));
});

test("v1.3 new detectors, benchmark FN hotspots, blindspot plan, challenge seeds and TSV import", async () => {
  const app = start((url, method) => {
    if (url === "/api/knowledge/benchmark" && method === "POST") {
      return {
        summary:{detectors_count:2,evaluated_bad:5,caught_errors:3,missed_errors:2,recall_hint:0.6,weighted_recall_hint:0.5,critical_major_recall:0.5,evaluated_good:4,false_positives:0,global_fp_rate:0},
        fn_hotspots:[{pair:"en>zh",domain:"legal",taxonomy_code:"accuracy.omission",label:"遗漏",total:2,caught:0,missed:2,fn_rate:1.0,critical_major_missed:1}],
        honesty:"离线回归提示",
      };
    }
    if (url === "/api/knowledge/blindspot-plan" && method === "POST") return {id:"bp1",name:"盲区反驱 · accuracy.omission · en>zh"};
    if (url === "/api/knowledge/challenge-seeds" && method === "POST") return {count:2,items:[{mutation_type:"negation_flip",pair:"en>zh",taxonomy_code:"accuracy.omission",source_text:"Do not proceed",expected_trap:"极性翻转"}],honesty:"合成探针"};
    if (url === "/api/knowledge/import/preview" && method === "POST") return {preview_id:"p-tsv",summary:{valid:1,rows:1},errors:[],samples:[]};
    return {id:"r1",version:2};
  });
  const detail = app.knowledge.ruleDetail({id:"r1",version:1,detector:{mode:"terminology_violation",source_term:"token",required_terms:["令牌"],forbidden_terms:["代币"]}});
  for (const mode of ["instruction_leakage","refusal_pattern","repetition_loop","length_ratio_anomaly","terminology_violation"]) {
    assert.match(detail, new RegExp(`value="${mode}"`));
  }
  const spec = form("knowledge-rule-spec",{detector_mode:"terminology_violation",source_term:"token",required_terms:"令牌, 凭证",forbidden_terms:"代币",ignore_case:"on",reviewer:"甲",review_note:"术语检查",mitigation_layers:["post_deterministic"]},{id:"r1",version:"1"});
  await app.knowledge.handleSubmit(spec,app.ctx);
  const putCall = app.calls.find(c => c.method === "PUT" && c.url.endsWith("/spec"));
  assert.deepEqual(JSON.parse(JSON.stringify(putCall.body.detector)),{mode:"terminology_violation",source_term:"token",required_terms:["令牌","凭证"],forbidden_terms:["代币"],ignore_case:true});

  // Analytics benchmark -> FN hotspots -> blindspot plan -> challenge seeds
  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"run-benchmark"}},app.ctx);
  const htmlAfterBench = await app.knowledge.renderView(app.ctx.api);
  assert.match(htmlAfterBench,/漏检热点榜/);
  assert.match(htmlAfterBench,/accuracy\.omission/);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"blindspot-plan",pair:"en>zh",code:"accuracy.omission",domain:"legal"}},app.ctx);
  const bpCall = app.calls.find(c => c.url === "/api/knowledge/blindspot-plan");
  assert.equal(bpCall.body.search,"github_issues");
  assert.equal(bpCall.body.use_llm,false);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"generate-seeds"}},app.ctx);
  const htmlAfterSeeds = await app.knowledge.renderView(app.ctx.api);
  assert.match(htmlAfterSeeds,/本地对抗测试种子/);

  // TSV import accepted
  const tsvForm = form("knowledge-import",{});
  tsvForm.querySelector = () => ({files:[{name:"mqm.tsv",size:32,arrayBuffer:async () => new TextEncoder().encode("source\ttarget\na\tb\n").buffer}]});
  await app.knowledge.handleSubmit(tsvForm,app.ctx);
  assert.ok(app.calls.some(c => c.url === "/api/knowledge/import/preview" && c.body.filename === "mqm.tsv"));
});

test("semantic results include all 30 rows and flag the last ten without another request", async () => {
  const results = Array.from({length:30},(_,i) => ({source_text:`sample-${i+1}`,translated_text:"译文",flagged:i>=20,rationale:i>=20?"核对数字":"正常"}));
  const app = start(url => url.endsWith("semantic-eval") ? {evaluated:30,flagged:10,results} : undefined);
  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}},app.ctx);
  await app.knowledge.handleSubmit(form("knowledge-semantic-eval",{limit:"30"}),app.ctx);
  const html = await app.knowledge.renderView(app.ctx.api);
  assert.equal(html.match(/sample-\d+/g)?.length,30);
  assert.match(html,/sample-30/);
  assert.equal(html.match(/核对数字/g)?.length,10);
  assert.equal(html.match(/>检出<\/span>/g)?.length,10);
  assert.equal(app.calls.filter(c => c.method === "POST").length,1);
});

test("probe rejects an oversized model list before submission and accepts four in order", async () => {
  const app = start(() => ({results:[]}));
  const draft = form("knowledge-active-probe",{models:"a, b，c,d,e"});
  await assert.rejects(app.knowledge.handleSubmit(draft,app.ctx),/5 个模型.*最多.*4 个/);
  assert.equal(app.calls.length,0);
  assert.equal(app.closes,0);
  assert.equal(draft.fields.models,"a, b，c,d,e");
  draft.fields.models = "a, b，c,d,";
  await app.knowledge.handleSubmit(draft,app.ctx);
  assert.deepEqual(Array.from(app.calls[0].body.targets,t => t.model),["a","b","c","d"]);
});

test("semantic and probe failures never look like completed clean checks", async () => {
  const error = {id:"row-1",seed_id:"seed-1",model:"m1",message:"请求超时 <img>"};
  const app = start(url => {
    if (url.endsWith("semantic-eval")) return {evaluated:0,flagged:0,results:[],errors:[error]};
    if (url.endsWith("active-probe")) return {probed:1,flagged:0,results:[{outputs:[],disagreement:{disagreement_score:0}}],errors:[error]};
  });
  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}},app.ctx);
  for (const id of ["knowledge-semantic-eval","knowledge-active-probe"]) {
    await app.knowledge.handleSubmit(form(id,{models:"m1"}),app.ctx);
    assert.match(app.notices.at(-1),/全部失败/);
    const html = await app.knowledge.renderView(app.ctx.api);
    assert.match(html,/请求超时 &lt;img&gt;/);
    assert.doesNotMatch(html,/<img>|无显著分歧|0\.0%|检出 0 条|标疑 0 条/);
  }
});

test("partial failures show usable results and distinguish calls from seeds", async () => {
  const app = start(url => {
    if (url.endsWith("semantic-eval")) return {evaluated:2,flagged:1,results:[],errors:[{id:"row-3",message:"超时"}]};
    if (url.endsWith("active-probe")) return {probed:2,flagged:1,results:[{outputs:[{model:"m1",translation:"译文"}]},{outputs:[]}],
      errors:[{model:"m2",message:"连接失败"},{model:"m1",message:"超时"},{model:"m2",message:"超时"}]};
  });
  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}},app.ctx);
  await app.knowledge.handleSubmit(form("knowledge-semantic-eval"),app.ctx);
  assert.match(app.notices.at(-1),/成功 2 条.*失败 1 条.*检出 1 条/);
  await app.knowledge.handleSubmit(form("knowledge-active-probe",{models:"m1,m2"}),app.ctx);
  assert.match(app.notices.at(-1),/有效 1 条.*调用失败 3 次/);
  const html = await app.knowledge.renderView(app.ctx.api);
  assert.match(html,/连接失败/);
  assert.match(html,/无法比较/);
  assert.doesNotMatch(html,/无显著分歧/);
});

test("oversized media is rejected before reading or uploading", async () => {
  const app = start();
  for (const [name,limit] of [["a.pdf",12],["b.jpg",8]]) {
    const media = form("knowledge-media-extract");
    media.querySelector = () => ({files:[{name,size:limit*1024*1024+1,get base64(){throw new Error("unexpected read");}}]});
    await assert.rejects(app.knowledge.handleSubmit(media,app.ctx),new RegExp(`${limit} MiB`));
  }
  assert.equal(app.calls.length,0);
});

test("v1.4 semantic QA eval, active probe and PDF/OCR extraction workbench flows", async () => {
  const app = start((url, method) => {
    if (url === "/api/knowledge/semantic-eval" && method === "POST") {
      return {
        mode:"gemba_mqm", evaluated:2, flagged:1,
        dual_track:{evaluated:2, deterministic_caught:0, semantic_caught:1, semantic_only_catches:1},
        results:[{id:"1", pair:"en>zh", taxonomy_code:"accuracy.negation", source_text:"Do not stop", translated_text:"停止", severity:"critical", error_spans:["停止"], rationale:"遗漏否定词"}],
        honesty:"语义裁判提示",
      };
    }
    if (url === "/api/knowledge/active-probe" && method === "POST") {
      return {
        probed:1, flagged:1, saved_count:1,
        results:[{mutation_type:"negation_flip", source_text:"Do not stop", disagreement:{disagreement_score:0.8, signals:["否定极性分歧"]}, outputs:[{model:"m1", translation:"不要停止", deterministic_hits:[]}, {model:"m2", translation:"停止", deterministic_hits:[]}]}],
        honesty:"主动探针提示",
      };
    }
    if (url === "/api/media/extract-pdf" && method === "POST") {
      return {extractor:"pymupdf", page_count:3, tables_found:1, candidate_count:2, text:"| 原文 | 错译 |\n| --- | --- |", honesty:"PDF 预览提示"};
    }
    if (url === "/api/media/ocr" && method === "POST") {
      return {extractor:"windows-winrt-ocr", candidate_count:1, text:"原文：Keep dry\n错译：保持湿润", honesty:"OCR 预览提示"};
    }
    return {};
  });

  await app.knowledge.handleClick({dataset:{knowledgeTab:"analytics"}},app.ctx);
  await app.knowledge.handleClick({dataset:{knowledgeAction:"open-semantic-eval"}},app.ctx);
  assert.match(app.editors.at(-1).html,/id="knowledge-semantic-eval"/);
  await app.knowledge.handleSubmit(form("knowledge-semantic-eval",{mode:"gemba_mqm",limit:"5",include_deterministic:"on"}),app.ctx);
  const htmlSem = await app.knowledge.renderView(app.ctx.api);
  assert.match(htmlSem,/语义独有检出 \+1/);

  await app.knowledge.handleClick({dataset:{knowledgeAction:"open-active-probe"}},app.ctx);
  assert.match(app.editors.at(-1).html,/id="knowledge-active-probe"/);
  await app.knowledge.handleSubmit(form("knowledge-active-probe",{models:"m1, m2",limit:"3",disagreement_threshold:"0.45",save_observed:"on"}),app.ctx);
  const probeCall = app.calls.find(c => c.url === "/api/knowledge/active-probe");
  assert.deepEqual(JSON.parse(JSON.stringify(probeCall.body.targets)),[{model:"m1"},{model:"m2"}]);
  const htmlProbe = await app.knowledge.renderView(app.ctx.api);
  assert.match(htmlProbe,/否定极性分歧/);

  await app.knowledge.handleClick({dataset:{knowledgeAction:"open-media-extract"}},app.ctx);
  assert.match(app.editors.at(-1).html,/id="knowledge-media-extract"/);
  const pdfBox = {};
  const pdfForm = form("knowledge-media-extract",{ocr_mode:"auto"});
  pdfForm.querySelector = sel => sel === "#media-extract-result" ? pdfBox : {files:[{name:"paper.pdf",size:100,base64:"JVBERi0xLjQ="}]};
  await app.knowledge.handleSubmit(pdfForm,app.ctx);
  assert.match(pdfBox.innerHTML,/pymupdf/);

  const imgBox = {};
  const imgForm = form("knowledge-media-extract",{ocr_mode:"local_ocr"});
  imgForm.querySelector = sel => sel === "#media-extract-result" ? imgBox : {files:[{name:"shot.png",size:50,base64:"iVBORw0KGgo="}]};
  await app.knowledge.handleSubmit(imgForm,app.ctx);
  assert.match(imgBox.innerHTML,/windows-winrt-ocr/);
});
