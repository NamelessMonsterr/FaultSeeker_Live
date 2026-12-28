// Exercise the actual view helpers without loading a remote service or a browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const js = fs.readFileSync(require('node:path').join(__dirname, '../web/assets/console.js'), 'utf8');
const helpers = js.slice(js.indexOf('  const limitStop ='), js.indexOf('  function applyRun('))
  + js.slice(js.indexOf('  function emptyRankingText('), js.indexOf('  function renderReport('));
const view = vm.runInNewContext(helpers + '\n({reportBadge, emptyRankingText})', {isCount: Number.isInteger});
const badge = summary => view.reportBadge({state: 'completed', summary});
assert.equal(badge({report_status: 'limited', stop_reason: 'candidate_token_budget'}), 'LIMITED');
assert.equal(badge({report_status: 'complete'}), 'COMPLETE');
assert.equal(badge({paused: true}), 'PAUSED');
assert.equal(badge({report_status: 'no_candidates'}), 'NO CANDIDATES');
assert.equal(badge({stop_reason: 'run_token_budget', stopped_at: 'rank'}), 'STOPPED');
assert.match(view.emptyRankingText({candidates: 53, analyzed: 3, limited: true, omitted_count: 0}), /50 candidates/);
console.log('6 reporting UI checks passed');
