// Exercise console renderers in a small, offline DOM. Pass an optional JSON array
// [pausedReport, rankedReport, pausedRun] for verification against exported fixtures.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
class Element {
  constructor(tag) { this.tag=tag; this.nodeType=1; this.dataset={}; this.children=[]; this.attrs={}; }
  setAttribute(k,v) { this.attrs[k]=v; }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener() {}
  focus() {}
  querySelector(tag) { return this.all.find(n=>n.tag===tag); }
  get firstChild() { return this.children[0]; }
  removeChild(n) { this.children.splice(this.children.indexOf(n),1); }
  get all() { return [this,...this.children.flatMap(n=>n.all || [])]; }
  get text() { return this.all.map(n=>n.textContent||'').join(' '); }
}
const report=new Element('section'), history=new Element('section');
const document={getElementById:id=>id==='results'?report:history, createElement:t=>new Element(t),
  createTextNode:text=>Object.assign(new Element('#text'),{textContent:text})};
const js=fs.readFileSync(require('node:path').join(__dirname,'../web/assets/console.js'),'utf8');
const ctx={document};
vm.runInNewContext(js.slice(0,js.indexOf("  if (document.readyState"))+
  '  globalThis.views={renderReport,renderHistory};})();',ctx);
const sample={transaction_hash:'0x'+'1'.repeat(64),chain:'eth',ranking:[{function:'example',rank:null,unranked:true}],
  coverage:{resume_at:'next',analyzed:1,candidates:53,pending_count:48,evidence_limited:false},
  pause_reason:'Provider usage limit reached',provider_issue:{resets_at:1798489237},ranking_status:'skipped'};
const [paused,prior,meta]=process.argv[2]?JSON.parse(fs.readFileSync(process.argv[2],'utf8')):[sample,
  {...sample,coverage:{limited:true},ranking:[{function:'test',rank:1}],report_status:'limited',ranking_status:'ranked'},
  {txn_hash:sample.transaction_hash,state:'completed',summary:{paused:true,pause_reason:sample.pause_reason}}];
ctx.views.renderReport(paused,{runId:'one'});
assert.match(report.text,/Provider usage limit reached/);
assert.match(report.text,/Unranked observations/);
assert.match(report.text,/Reported quota reset/);
assert.match(report.text,/Complete for 1 completed analysis/);
assert.ok(!report.all.some(n=>/^Rank /.test(n.attrs['aria-label'])));
assert.ok(!report.text.includes('TOP SUSPECT'));
if(process.argv[2]) assert.equal(report.all.filter(n=>n.className==='function-row').length,53);
ctx.views.renderHistory([meta]);
assert.match(history.text,/PAUSED/);
assert.match(history.text,/Provider usage limit reached/);
ctx.views.renderReport(prior);
assert.ok(!report.all.some(n=>n.attrs['aria-label']==='Rank 1'));
assert.ok(!report.text.includes('TOP SUSPECT'));
assert.match(report.text,/Single reported observation/);
assert.match(report.text,/Report ready with limitations/);
console.log('Paused report, history and ranked report rendering passed');
const scoped = {transaction_hash:sample.transaction_hash,chain:'eth',report_status:'limited',ranking_status:'ranked',
  coverage:{analyzed:1,candidates:28,limited:true,omitted_count:27,request_scope:{completed:1,requested:1}},
  ranking:[{function:'sample',rank:1,evidence:['one','one','two']}]};
ctx.views.renderReport(scoped);
assert.match(report.text,/Requested completion\s+1 of 1 \(100%\)/);
assert.match(report.text,/Overall coverage\s+1 of 28 \(3.57%\)/);
assert.match(report.text,/Identical notes collapsed: 1/);
assert.match(report.text,/Evidence notes \(2\)/);
assert.ok(!report.text.includes('TOP SUSPECT'));
ctx.views.renderHistory([{...meta,summary:{report_status:'limited',request_scope:scoped.coverage.request_scope,
  analyzed:1,candidate_count:28}}]);
assert.match(history.text,/Requested 1 of 1 \(100%\) · overall 1 of 28 \(3.57%\)/);
ctx.views.renderReport({...scoped,coverage:{analyzed:2,candidates:2},ranking:[...scoped.ranking,{function:'second',rank:2}]});
assert.ok(report.all.some(n=>n.attrs['aria-label']==='Rank 2'));
console.log('Scoped completion, noncomparative labels, evidence and history passed');
